"""运行监控聚合：字段完整性与降级（无数据→null）、漏斗计数、闸门计数、持仓守护。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mon.db'}")
    from core.models import Base  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """隔离落盘与外部数据：缓存健康、止损线台账、调度状态都可用桩。"""
    from core.chan import chan_data_service as data
    from core.chan import chan_holdings_service as hs
    from core.chan import chan_scheduler as sched

    monkeypatch.setattr(hs, "_state_path", lambda: tmp_path / "holdings_state.json")
    monkeypatch.setattr(data, "health", lambda: {
        "ok": True, "reason_code": None, "message": None,
        "target_date": "2026-11-30", "expected_date": "2026-11-30",
        "stale_days": 0, "n_files": 220, "guard_ok": True})
    monkeypatch.setattr(sched, "status", lambda: {
        "running": True, "auto_trade_enabled": False, "next_bar_close": "14:30",
        "pending_buy_retry": None,
        "today": {"candidates": [], "boundaries_done": ["14:30"],
                  "triggers": [], "sheets_created": [], "errors": [],
                  "last_run": "2026-11-30T14:30:05", "auto_errors": [],
                  "tp_created": [], "forming_alerts": [], "auto_executed": []}})
    return tmp_path


def _sheet(db, status="submitted", sig="CHAN_B2", stype="OPEN", qty=1000,
           price=10.0, day=date(2026, 11, 30), snap=None, submitted_at=None,
           requote=0, note=None, code="000333", stop_price=None):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(
        trade_date=day, code=code, name="美的集团", signal_name=sig,
        signal_type=stype, status=status, filled_qty=qty, filled_price=price,
        requote_attempts=requote, note=note, stop_price=stop_price,
        submitted_at=submitted_at or datetime.utcnow(),
        snapshot=json.dumps(snap or {"quantity": qty}))
    db.add(r)
    db.commit()
    return r


def _bar(code="000333", day: str = "", second: str = "143000", close=10.5):
    d = day or date.today().isoformat()
    return {"code": code, "date": d, "second": second, "close": close,
            "label": f"{d} {second[:2]}:{second[2:4]}",
            "bar_end": datetime.strptime(f"{d} {second[:2]}:{second[2:4]}:00",
                                         "%Y-%m-%d %H:%M:%S")}


def test_snapshot_has_all_blocks(db):
    from core.chan import chan_monitor_service as mon
    out = mon.snapshot(db)
    assert set(out) >= {"at", "pulse", "data", "funnel", "sheets", "holdings",
                        "gates", "summary", "reconcile", "severity"}
    assert out["pulse"]["next_bar_close"] == "14:30"
    assert out["severity"]["level"] in ("ok", "warn", "error")


def test_empty_data_returns_null_not_zero(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    monkeypatch.setattr(mon, "_last_min30_bar", lambda code: None)
    out = mon.snapshot(db)
    assert out["funnel"]["pool"] is None
    assert out["sheets"]["n_inflight"] is None and out["sheets"]["counts"] is None
    assert out["holdings"]["rows"] is None and out["holdings"]["n"] is None
    assert out["summary"]["realized_pnl"] is None and out["summary"]["fees"] is None
    assert out["summary"]["filled"] is None
    assert out["gates"]["counts"] is None


def test_funnel_counts(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr(sched, "status", lambda: {
        "running": True, "auto_trade_enabled": False, "next_bar_close": None,
        "pending_buy_retry": None,
        "today": {"candidates": [{"code": "000333"}],
                  "boundaries_done": ["14:30"],
                  "triggers": [{"code": "000333"}],
                  "sheets_created": [{"sheet_id": 1}],
                  "errors": [], "auto_errors": [], "last_run": None}})
    _sheet(db, status="filled", day=date.today())
    _sheet(db, status="rejected", day=date.today(),
           note="纪律闸：非买入时段", code="600011")
    out = mon.snapshot(db)
    f = out["funnel"]
    assert f["pool"] == 1 and f["confirm_hit"] == 1 and f["sheets_created"] == 1
    assert f["filled"] == 1 and f["executed"] == 1
    assert f["rejects_top"][0]["count"] == 1
    assert "纪律闸" in f["rejects_top"][0]["reason"]


def test_data_block_flags_stale_codes(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_scheduler as sched
    # 时钟桩：滞后判定拿 `_now()` 与 bar_end 比（STALE_MINUTES=35）。不桩住的话，
    # 本机在 14:30 之后超过 35 分钟跑这条用例时，`fresh`（14:30 那根）自己就被判
    # 成 stale，断言随跑的时间点漂移（2026-12-01 15:2x 实测多出 000333）。
    today = date.today()
    monkeypatch.setattr(mon, "_now", lambda: datetime(
        today.year, today.month, today.day, 14, 32))
    monkeypatch.setattr(sched, "status", lambda: {
        "running": True, "auto_trade_enabled": False, "next_bar_close": None,
        "pending_buy_retry": None,
        "today": {"candidates": [{"code": "000333"}, {"code": "600011"}],
                  "boundaries_done": [], "triggers": [], "sheets_created": [],
                  "errors": [], "auto_errors": []}})
    fresh = _bar("000333")
    old = _bar("600011", day=(date.today() - timedelta(days=1)).isoformat())
    # 自选集合钉死两只：_watched_codes 会并上缓存/持仓里的代码，跨用例顺序不同
    # 时会多出别的票，让 stale 断言随环境漂移（2026-12-01 全量回归实测）。
    monkeypatch.setattr(mon, "_watched_codes", lambda hints: ["000333", "600011"])
    monkeypatch.setattr(mon, "_last_min30_bar",
                        lambda code: fresh if code == "000333" else old)
    out = mon.snapshot(db)
    d = out["data"]
    assert d["stale_codes"] == ["600011"]
    assert d["last_bar"] and d["last_bar"]["label"].startswith(date.today().isoformat())
    assert d["day_settled"] is True
    assert d["severity"] in ("warn", "ok", "error")


def test_sheets_lifecycle_and_slippage(db):
    from core.chan import chan_monitor_service as mon
    _sheet(db, status="submitted", requote=2,
           submitted_at=datetime.utcnow() - timedelta(seconds=420))
    _sheet(db, status="canceled", note="委托超时未成交，已撤单")
    _sheet(db, status="filled", price=10.2, day=date.today(),
           snap={"quantity": 1000, "execution_price": 10.0})
    out = mon.snapshot(db)
    s = out["sheets"]
    assert s["n_inflight"] == 1 and s["oldest_inflight_seconds"] >= 400
    assert s["requote_attempts"] == 2
    assert s["timeout_cancels"] == 1
    assert s["avg_slippage_pct"] == pytest.approx(2.0, rel=0.01)
    assert s["severity"] == "warn"


def test_holdings_block_distances_and_available(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs

    _sheet(db, status="filled", price=10.0, qty=1000, stop_price=9.5)
    state = {"000333": {"stop_line": 10.6, "entry_price": 10.0}}
    monkeypatch.setattr(hs, "_load_stop_lines", lambda: state)
    monkeypatch.setattr(mon, "_last_min30_bar", lambda code: _bar(close=11.0))
    monkeypatch.setattr(probe, "cached_positions",
                        lambda engine, mode="live": {
                            "ok": True, "rows": [{"code": "000333", "volume": 1000,
                                                  "available": 0, "cost": 10.0}],
                            "at": "2026-11-30T15:10:00", "age_seconds": 30,
                            "error": None})
    out = mon.snapshot(db)
    row = out["holdings"]["rows"][0]
    assert row["available"] == 0          # T+1：当日买入不可卖
    assert row["stop_line"] == pytest.approx(10.6)
    assert row["distance_to_stop_pct"] == pytest.approx((11.0 - 10.6) / 11.0 * 100, rel=0.01)
    assert row["next_tp_price"] == pytest.approx(10.0 + 1.5 * 0.5)
    assert row["stop_broken"] is False


def test_holdings_block_stop_broken_flags_error(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_holdings_service as hs
    _sheet(db, status="filled", price=10.0, qty=1000)
    monkeypatch.setattr(hs, "_load_stop_lines", lambda: {"000333": {"stop_line": 11.0}})
    monkeypatch.setattr(mon, "_last_min30_bar", lambda code: _bar(close=10.5))
    out = mon.snapshot(db)
    assert out["holdings"]["stops_broken"] == ["000333"]
    assert out["holdings"]["severity"] == "error"
    assert out["severity"]["level"] == "error"


def test_gates_block_counts_reasons(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr(sched, "status", lambda: {
        "running": True, "auto_trade_enabled": True, "next_bar_close": None,
        "pending_buy_retry": "2026-11-30|14:30",
        "today": {"candidates": [], "boundaries_done": [], "triggers": [],
                  "sheets_created": [], "last_run": None,
                  "auto_errors": [{"sheet_id": 9, "error": "栏目互斥：主链实盘会话运行中"},
                                  {"sheet_id": 10, "error": "窗口外：14:50 后不再挂单"}],
                  "errors": [{"boundary": "14:30", "error": "账户未锁定"}]}})
    out = mon.snapshot(db)
    assert out["pulse"]["state"] == "retrying"
    counts = out["gates"]["counts"]
    assert counts["交易互斥"] == 1 and counts["窗口外"] == 1 and counts["账户未锁定"] == 1
    assert len(out["gates"]["recent"]) == 3


def test_summary_realized_pnl_and_blocked_count(db, monkeypatch):
    from core.chan import chan_monitor_service as mon
    from core.chan import chan_blacklist_service as bl
    import tempfile, pathlib
    path = pathlib.Path(tempfile.mkdtemp()) / "bl.json"
    monkeypatch.setattr(bl, "_path", lambda: path)
    bl.block(db, "000333", "利空", "tester")

    today = date.today()
    _sheet(db, status="filled", price=10.0, qty=1000, day=today, sig="CHAN_B2")
    _sheet(db, status="filled", price=11.0, qty=500, day=today, sig="TP1",
           stype="REDUCE")
    out = mon.snapshot(db)
    assert out["summary"]["blocked_active"] == 1
    assert out["summary"]["realized_pnl"] == pytest.approx(500.0)
    assert out["summary"]["fees"] is None


def test_monitor_endpoint_ok():
    from fastapi.testclient import TestClient
    from core.main import app
    r = TestClient(app).get("/api/chan/monitor")
    assert r.status_code == 200 and r.json()["code"] == 0
    data = r.json()["data"]
    assert {"pulse", "data", "funnel", "sheets", "holdings", "gates",
            "summary", "severity"} <= set(data)
