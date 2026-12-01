"""持仓对账（缠论台账 ⇄ 柜台）测试：差异口径、去重刷屏、两日门槛与修正留痕。

柜台一律用桩（monkeypatch ``probe.position_snapshot``），绝不触真实账户。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'reconcile.db'}")
    from core.models import Base  # noqa: F401 — 建表（含 ChanAuditLog）
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    """对账状态落盘到 tmp，避免污染仓库 data/chan。"""
    from core.chan import chan_reconcile_service as rc
    path = tmp_path / "reconcile_state.json"
    monkeypatch.setattr(rc, "_state_path", lambda: path)
    monkeypatch.setattr(rc, "_running", False)
    return path


def _fill(db, code="000333", qty=1000, price=10.0, name="美的集团",
          sig="CHAN_B2", stype="OPEN", day=date(2026, 11, 30)):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(trade_date=day, code=code, name=name, signal_name=sig,
                       signal_type=stype, status="filled",
                       filled_qty=qty, filled_price=price,
                       snapshot=json.dumps({"quantity": qty}))
    db.add(r)
    db.commit()
    return r


def _broker(monkeypatch, rows):
    from core.chan import chan_engine_probe as probe
    monkeypatch.setattr(probe, "position_snapshot",
                        lambda engine=None, mode="live", dispatcher=None: {
                            "ok": True, "rows": rows, "count": len(rows),
                            "at": "2026-11-30T15:10:00", "last_ok_at": "2026-11-30T15:10:00",
                            "age_seconds": 0, "error": None})


def _broker_down(monkeypatch, msg="桥离线"):
    from core.chan import chan_engine_probe as probe
    monkeypatch.setattr(probe, "position_snapshot",
                        lambda engine=None, mode="live", dispatcher=None: {
                            "ok": False, "rows": [], "count": None,
                            "at": "2026-11-30T15:10:00", "last_ok_at": None,
                            "age_seconds": None, "error": msg})


def _audits(db, action=None):
    from core.chan import chan_audit
    return chan_audit.list_recent(db, limit=100, action=action)


# ---------------- 差异口径 ----------------

def test_consistent_positions_no_alert(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 1000,
                           "available": 1000, "cost": 10.0}])
    out = rc.run(db, asof="2026-11-30")
    assert out["ok"] is True and out["n_diff"] == 0
    assert _audits(db, rc.ACTION_RECONCILE) == []
    st = rc.status()
    assert st["n_open"] == 0 and st["last_result"]["ok"] is True


def test_qty_diff_hits_and_writes_audit_and_note(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 600,
                           "available": 600, "cost": 10.0}])
    out = rc.run(db, asof="2026-11-30")
    assert out["n_diff"] == 1
    item = out["open"][0]
    assert item["kind"] == "qty_diff" and item["diff"] == 400
    assert item["allow_fix"] is False and item["days"] == 1
    rows = _audits(db, rc.ACTION_RECONCILE)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert (detail["chan_qty"], detail["broker_qty"], detail["diff"]) == (1000, 600, 400)
    assert detail["broker_available"] == 600 and detail["auto_fix"] is False
    # 命令单处给可读 note
    from core.models import ChanOrderSheet
    sheet = db.query(ChanOrderSheet).filter(ChanOrderSheet.code == "000333").first()
    assert "【对账 2026-11-30】" in sheet.note and "只告警不改账" in sheet.note


def test_one_sided_missing_hits(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, code="000333", qty=500)
    _broker(monkeypatch, [{"code": "600011", "volume": 800,
                           "available": 800, "cost": 5.0}])
    out = rc.run(db, asof="2026-11-30")
    kinds = {x["code"]: x["kind"] for x in out["open"]}
    assert kinds == {"000333": "chan_only", "600011": "broker_only"}
    assert out["n_diff"] == 2


def test_threshold_boundary_100_shares(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    # 差 99 股 → 不算差异
    _broker(monkeypatch, [{"code": "000333", "volume": 1099,
                           "available": 1099, "cost": 10.0}])
    assert rc.run(db, asof="2026-11-30")["n_diff"] == 0
    # 差 100 股 → 命中
    _broker(monkeypatch, [{"code": "000333", "volume": 1100,
                           "available": 1100, "cost": 10.0}])
    out = rc.run(db, asof="2026-11-30")
    assert out["n_diff"] == 1 and out["open"][0]["diff"] == -100


def test_broker_read_failure_keeps_open_list(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 500,
                           "available": 500, "cost": 10.0}])
    rc.run(db, asof="2026-11-30")
    _broker_down(monkeypatch, "TQ 通道闸拒绝")
    out = rc.run(db, asof="2026-11-30")
    assert out["ok"] is False and "TQ" in out["error"]
    assert rc.status()["n_open"] == 1          # 读失败不抹掉未处理清单
    assert len(_audits(db, rc.ACTION_RECONCILE)) == 1


# ---------------- 去重 / 两日门槛 / 修正留痕 ----------------

def test_same_day_duplicate_does_not_repeat_alert(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 600,
                           "available": 600, "cost": 10.0}])
    rc.run(db, asof="2026-11-30")
    rc.run(db, asof="2026-11-30")
    rc.run(db, asof="2026-11-30")
    assert len(_audits(db, rc.ACTION_RECONCILE)) == 1
    assert rc.status()["n_open"] == 1


def test_fix_requires_two_days_then_applies_with_audit(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    from core.chan.chan_holdings_service import _positions_from_filled
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 600,
                           "available": 600, "cost": 10.0}])

    rc.run(db, asof="2026-11-30")
    bad = rc.apply_broker_truth(db, "000333", "tester", "柜台为准")
    assert bad["ok"] is False and "连续 2 日" in bad["error"]

    # 第二个交易日再出现同一差异 → 开放人工修正
    out2 = rc.run(db, asof="2026-12-01")
    assert out2["open"][0]["allow_fix"] is True and out2["open"][0]["days"] == 2

    fixed = rc.apply_broker_truth(db, "000333", "tester", "柜台已成交柜台有 600")
    assert fixed["ok"] is True and fixed["applied"] is True
    assert fixed["chan_before"] == 1000 and fixed["broker_after"] == 600
    assert fixed["delta"] == -400

    # 台账已按柜台对齐
    pos = {p["code"]: p for p in _positions_from_filled(db, date.today())}
    assert pos["000333"]["quantity"] == 600

    # 留痕：谁 / 何时 / 改前改后 / 原因
    rows = _audits(db, rc.ACTION_RECONCILE_FIX)
    assert len(rows) == 1
    assert rows[0]["operator"] == "tester" and "柜台" in rows[0]["reason"]
    d = rows[0]["detail"]
    assert (d["chan_before"], d["broker_qty"], d["chan_after"]) == (1000, 600, 600)
    assert d["sheet_id"] == fixed["sheet_id"] and d["at"]

    # 修正后再次对账 → 无差异，未处理清单清空
    # 修正单按当日入账，因此要用「今天」对账；写死 2026-12-01 会在跨日后仍看到旧差异
    assert rc.run(db, asof=date.today().isoformat())["n_diff"] == 0
    assert rc.status()["n_open"] == 0


def test_fix_rejects_without_operator_or_reason(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 600,
                           "available": 600, "cost": 10.0}])
    rc.run(db, asof="2026-11-30")
    rc.run(db, asof="2026-12-01")
    assert rc.apply_broker_truth(db, "000333", "", "原因")["ok"] is False
    assert rc.apply_broker_truth(db, "000333", "tester", "")["ok"] is False
    assert rc.apply_broker_truth(db, "999999", "tester", "原因")["ok"] is False


def test_resolved_after_position_closed(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    _fill(db, qty=1000)
    _broker(monkeypatch, [{"code": "000333", "volume": 500,
                           "available": 500, "cost": 10.0}])
    rc.run(db, asof="2026-11-30")
    # 次日两边都清空 → 差异消除（写 resolved 审计，清单清空）
    _broker(monkeypatch, [])
    _fill(db, code="000333", qty=1000, stype="CLOSE", sig="SL",
          day=date(2026, 12, 1))
    out = rc.run(db, asof="2026-12-01")
    assert out["n_diff"] == 0 and rc.status()["n_open"] == 0
    assert len(_audits(db, rc.ACTION_RECONCILE_RESOLVED)) == 1


# ---------------- 时点调度 ----------------

def test_maybe_run_only_inside_slots(db, monkeypatch):
    from core.chan import chan_reconcile_service as rc
    calls = []
    monkeypatch.setattr(rc, "_spawn", lambda slot: calls.append(slot))
    monkeypatch.setattr(rc, "_load_state", lambda: {"slots": {}})

    assert rc.maybe_run(datetime(2026, 11, 30, 9, 19)) is None
    out = rc.maybe_run(datetime(2026, 11, 30, 9, 20))
    assert out == {"slot": "premarket", "dispatched": True}
    rc._running = False          # 桩未真正跑，手动放开防串测
    assert rc.maybe_run(datetime(2026, 11, 30, 15, 9)) is None
    out = rc.maybe_run(datetime(2026, 11, 30, 15, 10))
    assert out == {"slot": "postmarket", "dispatched": True}
    rc._running = False
    # 周日不跑
    assert rc.maybe_run(datetime(2026, 11, 29, 15, 10)) is None
    assert calls == ["premarket", "postmarket"]
