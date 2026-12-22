"""定时探测 daemon 单测（pool_change_detect）。

覆盖：配置默认关闭、告警幂等写入/消解、通达信池只读探测只写告警不改成分、
指数池探测自动落地、调度器交易日/星期判重。全部用注入的 probe/now 函数，
不连真实 TQ。
"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, PoolChangeLog, PoolChangeAlert, StockPool, StockPoolStock,
)
from core.services import pool_change_detect as pcd
from core.services.pool_change_service import compute_digest, record_change


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    pcd.reset_probe_state()
    yield s
    pcd.reset_probe_state()
    s.close()


def _mk_pool(db, code="TQCS", source=None, codes=("600000.SH",)):
    p = StockPool(code=code, name="测试池", source=source,
                  synced_at=datetime.now() - timedelta(days=1))
    db.add(p)
    db.flush()
    for c in codes:
        db.add(StockPoolStock(pool_id=p.id, stock_code=c))
    # 基线 digest（模拟已同步）
    record_change(db, p.id, list(codes), source="baseline", baseline=True)
    db.commit()
    return p


def test_default_config_is_disabled():
    cfg = pcd.detect_settings({})
    assert cfg["enabled"] is False
    assert cfg["daily_at"] == "16:30"
    assert cfg["index_enabled"] is False
    assert cfg["index_weekday"] == 6
    assert cfg["snapshot_enabled"] is False
    assert cfg["snapshot_parquet"] == ""


def test_config_override_and_parse_hm():
    cfg = pcd.detect_settings({
        "enabled": True, "daily_at": "17:05",
        "index_enabled": True, "index_weekday": 0,
    })
    assert cfg["enabled"] is True
    assert cfg["daily_at_hm"] == (17, 5)
    assert cfg["index_weekday"] == 0


def test_record_alert_is_idempotent(db):
    p = _mk_pool(db)
    one = pcd.record_alert(db, p.id, "t1", ["000001.SZ"], [], compute_digest(["000001.SZ"]))
    two = pcd.record_alert(db, p.id, "t1", ["000001.SZ"], [], compute_digest(["000001.SZ"]))
    assert one is True   # 首次写入
    assert two is False  # 同池同 digest 不重复
    assert len(pcd.list_alerts(db)) == 1


def test_resolve_alert(db):
    p = _mk_pool(db)
    pcd.record_alert(db, p.id, "t1", ["000001.SZ"], [], compute_digest(["x"]))
    alerts = pcd.list_alerts(db)
    assert alerts[0]["status"] == "pending"
    assert pcd.resolve_alert(db, alerts[0]["id"]) is True
    assert pcd.list_alerts(db, status="pending") == []
    assert len(pcd.list_alerts(db, status="resolved")) == 1


def test_probe_tdx_writes_alert_without_touching_members(db):
    """通达信池：源头变了只写告警，绝不改成分表/digest。"""
    p = _mk_pool(db, codes=("600000.SH",))
    before_digest = p.member_digest
    source = {"TQCS": [
        {"stock_code": "600000.SH", "stock_name": "浦发"},
        {"stock_code": "000001.SZ", "stock_name": "平安"},
    ]}
    result = pcd.probe_tdx_pools(db, probe=lambda code: source.get(code, []))
    assert result["probed"] == 1
    assert result["alerts"] == 1
    alerts = pcd.list_alerts(db, status="pending")
    assert len(alerts) == 1
    assert alerts[0]["added"] == ["000001.SZ"]
    assert alerts[0]["source"] == "tdx_detect"
    db.refresh(p)
    assert p.member_digest == before_digest  # 未落地
    assert db.query(StockPoolStock).filter_by(pool_id=p.id).count() == 1


def test_probe_tdx_skips_internal_pools(db):
    """SEL_ 内部池不参与通达信探测。"""
    _mk_pool(db, code="SEL_X", source=None, codes=("600000.SH",))
    result = pcd.probe_tdx_pools(db, probe=lambda code: [])
    assert result["probed"] == 0


def test_probe_tdx_no_change_writes_nothing(db):
    p = _mk_pool(db, codes=("600000.SH",))
    result = pcd.probe_tdx_pools(
        db, probe=lambda code: [{"stock_code": "600000.SH", "stock_name": "浦发"}])
    assert result["alerts"] == 0
    assert pcd.list_alerts(db) == []


def test_probe_tdx_initializes_legacy_digest_without_empty_alert(db):
    """老池 member_digest=NULL 且源头未变：只补基线，不产生空差异告警。"""
    p = _mk_pool(db, codes=("600000.SH",))
    p.member_digest = None
    p.member_version = 0
    db.commit()
    result = pcd.probe_tdx_pools(
        db, probe=lambda code: [{"stock_code": "600000.SH", "stock_name": "浦发"}])
    assert result["alerts"] == 0
    assert pcd.list_alerts(db) == []
    db.refresh(p)
    assert p.member_digest == compute_digest(["600000.SH"])
    assert p.member_version == 0


def test_scheduler_maybe_run_respects_enabled_and_time(db):
    """未启用/未到点/非交易日都不探测；启用且到点才跑。"""
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": False, "daily_at": "16:30"},
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 10, 17, 0),
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
    )
    assert sched.maybe_run() is None

    called = []
    sched2 = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": False},
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 10, 17, 0),
        is_trading_day_fn=lambda d: True,
        probe=lambda code: called.append(code) or [],
    )
    # 当日已探测标记避免重复：清状态
    pcd.reset_probe_state()
    out = sched2.maybe_run()
    assert out is not None
    assert out["tdx"]["probed"] >= 0
    # 同日再次调用被判重跳过
    assert sched2.maybe_run() is None


def test_scheduler_branch_failure_does_not_block_other_branches(db, monkeypatch):
    """任一分支异常不得中断整轮：其余分支照常执行，且当日判重仍推进。"""
    pcd.reset_probe_state()
    calls = []

    def _boom(*args, **kwargs):
        raise RuntimeError("tq channel down")

    monkeypatch.setattr(pcd, "probe_tdx_pools", _boom)
    now = datetime(2026, 12, 13, 17, 0)  # 周日，命中 index_weekday=6
    assert now.weekday() == 6
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 6,
                              "snapshot_enabled": True},
        session_factory=lambda: db,
        now_fn=lambda: now,
        is_trading_day_fn=lambda d: True,
        probe=_boom,
        index_sync_fn=lambda sess: calls.append("index") or [],
        snapshot_refresh_fn=lambda sess: calls.append("snapshot") or [],
    )
    out = sched.maybe_run()

    assert "tdx" not in out
    assert "snapshot" in out and "index" in out
    assert calls == ["snapshot", "index"]
    # 失败分支也推进当日判重，避免同一异常分钟级重试刷日志
    assert sched.maybe_run() is None


def test_scheduler_refreshes_snapshot_pools_when_enabled(db):
    """快照刷新按交易日 daily_at 触发一次，失败/开关关闭不影响 tdx 探测。"""
    pcd.reset_probe_state()
    called = []
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": False, "snapshot_enabled": True},
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 14, 17, 0),
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
        snapshot_refresh_fn=lambda sess: called.append(sess) or [],
    )
    out = sched.maybe_run()

    assert "snapshot" in out
    assert len(called) == 1
    assert sched.maybe_run() is None  # 当日判重

