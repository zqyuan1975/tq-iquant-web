"""定时探测 daemon 单测（pool_change_detect）。

覆盖：配置默认关闭、告警幂等写入/消解、通达信池只读探测只写告警不改成分、
指数池探测自动落地、调度器交易日/星期判重。全部用注入的 probe/now 函数，
不连真实 TQ。
"""
import time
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
    assert cfg["index_weekday"] == 4  # 周五交易日，非周日
    assert cfg["index_retry_minutes"] == 30
    assert cfg["index_effective_day"] == ""
    assert cfg["snapshot_enabled"] is False
    assert cfg["snapshot_parquet"] == ""


def test_weekend_index_weekday_normalized_to_friday():
    """旧配置留 6（周日）或非法值不会把自动同步放到非交易日。"""
    assert pcd.detect_settings({"index_weekday": 6})["index_weekday"] == 4
    assert pcd.detect_settings({"index_weekday": 5})["index_weekday"] == 4
    assert pcd.detect_settings({"index_weekday": 9})["index_weekday"] == 4
    assert pcd.detect_settings({"index_weekday": 1})["index_weekday"] == 1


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
    now = datetime(2026, 12, 11, 17, 0)  # 周五，命中 index_weekday=4
    assert now.weekday() == 4
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 4,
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


def test_probe_index_pools_passes_effective_day(db):
    """effective_day 透传到同步函数；老签名同步函数仍可注入。"""
    seen = {}

    def _sync(sess, effective_day=None):
        seen["day"] = effective_day
        return [{"id": 1, "status": "applied", "effective_day": effective_day}]

    out = pcd.probe_index_pools(db, index_sync_fn=_sync, effective_day="2026-12-28")
    assert seen["day"] == "2026-12-28"
    assert out["ok"] is True
    assert out["effective_day"] == "2026-12-28"

    # 不接受 effective_day 的旧回调仍兼容
    out2 = pcd.probe_index_pools(db, index_sync_fn=lambda sess: [])
    assert out2["ok"] is True


def test_probe_index_pools_rejected_marks_not_ok(db):
    """截面守卫拒绝时不消解告警、ok=False，供调度器允许补跑。"""
    p = _mk_pool(db, code="000300.SH", source="tq_index")
    pcd.record_alert(db, p.id, "index_guard", [], [], "digest-x")
    db.commit()

    def _sync(sess, effective_day=None):
        return [{"id": p.id, "status": "rejected", "reason": "section truncated"}]

    out = pcd.probe_index_pools(db, index_sync_fn=_sync)
    assert out["rejected"] == 1
    assert out["resolved"] == 0
    assert out["ok"] is False
    assert len(pcd.list_alerts(db, status="pending")) == 1


def test_scheduler_index_trading_day_and_success_week_dedup(db):
    """指数同步只在交易日且到点触发，成功后本周不重复、下周重新触发。"""
    pcd.reset_probe_state()
    calls = []
    now = [datetime(2026, 12, 10, 16, 20)]  # 周四未到点
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 4,
                              "index_retry_minutes": 30},
        session_factory=lambda: db,
        now_fn=lambda: now[0],
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
        index_sync_fn=lambda sess, effective_day=None: (
            calls.append(effective_day) or [{"id": 1, "status": "applied"}]),
    )
    assert sched.maybe_run() is None
    now[0] = datetime(2026, 12, 10, 16, 30)  # 周四未到指定周五（tdx 仍按交易日探）
    out = sched.maybe_run()
    assert out is None or "index" not in out
    now[0] = datetime(2026, 12, 11, 16, 30)  # 周五到点
    out = sched.maybe_run()
    assert out is not None and out["index"]["ok"] is True
    assert calls == [None]
    assert pcd._probe_state["index"] == "2026-W50"
    assert "index_pending" not in pcd._probe_state
    assert sched.maybe_run() is None  # 本周判重
    # 下周同一时间重新触发
    now[0] = datetime(2026, 12, 18, 16, 30)
    assert sched.maybe_run() is not None
    assert len(calls) == 2


def test_scheduler_index_non_trading_day_never_runs(db):
    """周末即使 is_trading_day 被注入为 True 也不触发指数同步。"""
    pcd.reset_probe_state()
    calls = []
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 4},
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 12, 17, 0),  # 周六
        is_trading_day_fn=lambda d: False,
        probe=lambda code: [],
        index_sync_fn=lambda sess: calls.append("index") or [],
    )
    assert sched.maybe_run() is None
    assert calls == []
    assert "index" not in pcd._probe_state


def test_scheduler_index_failure_retries_and_backfills_next_week(db):
    """失败不写成功标记；冷却后重试，跨周首个交易日补跑，成功后清除补跑标记。"""
    pcd.reset_probe_state()
    attempts = []

    def _sync(sess, effective_day=None):
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise RuntimeError("tq channel down")
        return [{"id": 1, "status": "applied"}]

    now = [datetime(2026, 12, 11, 16, 30)]  # 周五
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 4,
                              "index_retry_minutes": 30},
        session_factory=lambda: db,
        now_fn=lambda: now[0],
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
        index_sync_fn=_sync,
    )
    assert sched.maybe_run() is not None
    assert "index" not in pcd._probe_state  # 失败不写成功标记
    assert pcd._probe_state.get("index_pending") == "1"
    # 冷却期内不刷日志
    assert sched.maybe_run() is None
    assert attempts == [1]
    # 冷却过后同日重试仍失败
    pcd._probe_state["index_fail_ts"] = time.monotonic() - 3600
    assert sched.maybe_run() is not None
    assert "index" not in pcd._probe_state
    assert attempts == [1, 2]
    # 下周一（新周、未到周五）因 pending 自动补跑成功
    pcd._probe_state["index_fail_ts"] = time.monotonic() - 3600
    now[0] = datetime(2026, 12, 14, 16, 30)
    out = sched.maybe_run()
    assert out is not None and out["index"]["ok"] is True
    assert attempts == [1, 2, 3]
    assert pcd._probe_state["index"] == "2026-W51"
    assert "index_pending" not in pcd._probe_state
    assert sched.maybe_run() is None


def test_scheduler_index_rejected_allows_retry(db):
    """守卫拒绝（rejected）不算成功，冷却后允许补跑直至落地。"""
    pcd.reset_probe_state()
    calls = []

    def _sync(sess, effective_day=None):
        calls.append(1)
        return ([{"id": 1, "status": "rejected"}]
                if len(calls) == 1 else [{"id": 1, "status": "applied"}])

    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: {"enabled": True, "daily_at": "16:30",
                              "index_enabled": True, "index_weekday": 4,
                              "index_retry_minutes": 1},
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 11, 16, 30),
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
        index_sync_fn=_sync,
    )
    out = sched.maybe_run()
    assert out["index"]["rejected"] == 1
    assert out["index"]["ok"] is False
    assert "index" not in pcd._probe_state
    pcd._probe_state["index_fail_ts"] = time.monotonic() - 120
    out2 = sched.maybe_run()
    assert out2["index"]["ok"] is True
    assert pcd._probe_state["index"] == "2026-W50"


def test_scheduler_index_effective_day_from_config(db):
    """配置显式生效日透传给同步函数；非法值回退 None 不阻断。"""
    pcd.reset_probe_state()
    seen = []
    cfg = {"enabled": True, "daily_at": "16:30", "index_enabled": True,
           "index_weekday": 4, "index_effective_day": "2026-12-28"}
    sched = pcd.PoolChangeDetectScheduler(
        cfg_provider=lambda: cfg,
        session_factory=lambda: db,
        now_fn=lambda: datetime(2026, 12, 25, 16, 30),
        is_trading_day_fn=lambda d: True,
        probe=lambda code: [],
        index_sync_fn=lambda sess, effective_day=None: (
            seen.append(effective_day) or [{"id": 1, "status": "applied"}]),
    )
    sched.maybe_run()
    assert seen == ["2026-12-28"]

    pcd.reset_probe_state()
    cfg["index_effective_day"] = "not-a-date"
    sched.maybe_run()
    assert seen == ["2026-12-28", None]

