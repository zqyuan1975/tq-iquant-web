"""会话级退出模式（exit_mode / time_stop_bars）后端链路测试。

覆盖：归一校验 → 会话 CRUD（含运行中 pending）→ 启动装配注入 →
参数漂移告警。默认 NULL 必须按 live 解释，保证存量会话逐字不变。
"""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.engine.risk_manager import EXIT_MODES, StrategyRiskManager
from core.models import (
    Base, BacktestRecord, LiveSession, LiveSessionPendingChange,
    PortfolioStrategy,
)
from core.services import live_service as svc


def _db():
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.get_bind())
    return db


def _fake_engine():
    return SimpleNamespace(
        bridge_online=True, pending_orders_count=0,
        last_backfill_time=None, reconcile_mismatches=[], _calendar=None,
    )


def _session(db, **kw):
    data = {
        "name": "s", "engine": "tdx", "execution_mode": "alert",
        "portfolio_ids": [], "capital_pool_mode": "off",
    }
    data.update(kw)
    return svc.create_session(db, data, "simulation")


def _record(db, ps_id, snapshot):
    rec = BacktestRecord(
        portfolio_strategy_id=ps_id, name="r",
        start_date=date(2026, 1, 1), end_date=date(2026, 6, 30),
        status="completed", params_snapshot=json.dumps(snapshot),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


# --- 归一与生效值 ---------------------------------------------------------

def test_normalize_accepts_all_four_modes_and_empty_values():
    patch, error = svc.normalize_session_exit_mode(
        {"exit_mode": "hybrid", "time_stop_bars": "20"})
    assert error is None
    assert patch == {"exit_mode": "hybrid", "time_stop_bars": 20}
    patch, error = svc.normalize_session_exit_mode(
        {"exit_mode": "", "time_stop_bars": None})
    assert error is None
    assert patch == {"exit_mode": None, "time_stop_bars": None}
    assert svc.normalize_session_exit_mode({})[0] == {}


def test_normalize_rejects_illegal_mode_and_bars():
    for bad in ({"exit_mode": "hard"}, {"exit_mode": "LIVE_X"},
                {"time_stop_bars": "abc"}):
        patch, error = svc.normalize_session_exit_mode(bad)
        assert patch is None
        assert error[0] == 400
    # 与回测一致：非正数天数视为关闭
    patch, error = svc.normalize_session_exit_mode({"time_stop_bars": -3})
    assert error is None and patch["time_stop_bars"] is None
    assert set(EXIT_MODES) == {"live", "signal", "trailing", "hybrid"}


def test_normalize_requires_time_stop_bars_for_signal_and_hybrid():
    """signal/hybrid 必填正天数（2026-12-22）：缺省/清空不再被接受。"""
    for mode in ("signal", "hybrid"):
        patch, error = svc.normalize_session_exit_mode({"exit_mode": mode})
        assert patch is None and error[0] == 400 and "time_stop_bars" in error[1]
        patch, error = svc.normalize_session_exit_mode(
            {"exit_mode": mode, "time_stop_bars": None})
        assert patch is None and error[0] == 400
        patch, error = svc.normalize_session_exit_mode(
            {"exit_mode": mode, "time_stop_bars": 0})
        assert patch is None and error[0] == 400
    # 只改模式时沿用会话现值天数
    patch, error = svc.normalize_session_exit_mode(
        {"exit_mode": "hybrid"}, current_mode="live", current_bars=15)
    assert error is None and patch["exit_mode"] == "hybrid"
    # 只改天数时不能把 hybrid 的天数清空（合并现值后校验）
    patch, error = svc.normalize_session_exit_mode(
        {"time_stop_bars": None}, current_mode="hybrid", current_bars=15)
    assert patch is None and error[0] == 400
    # live/trailing 不要求天数
    patch, error = svc.normalize_session_exit_mode({"exit_mode": "trailing"})
    assert error is None and patch["exit_mode"] == "trailing"


def test_resolve_defaults_to_live_and_ignores_bad_values():
    assert svc.resolve_session_exit_mode(
        SimpleNamespace(exit_mode=None, time_stop_bars=None)) == (
            "live", None, "default")
    assert svc.resolve_session_exit_mode(
        SimpleNamespace(exit_mode="bogus", time_stop_bars=0)) == (
            "live", None, "session")
    assert svc.resolve_session_exit_mode(
        SimpleNamespace(exit_mode="signal", time_stop_bars=5)) == (
            "signal", 5, "session")


# --- 装配注入 -------------------------------------------------------------

def test_apply_session_exit_mode_injects_all_strategies():
    srms = [
        StrategyRiskManager(Decimal("0.05"), Decimal("0.45"), Decimal("0.03"))
        for _ in range(2)
    ]
    port = SimpleNamespace(
        strategies=[SimpleNamespace(strategy_risk=r) for r in srms])
    row = SimpleNamespace(exit_mode="hybrid", time_stop_bars=12)
    assert svc.apply_session_exit_mode(port, row) == ("hybrid", 12, "session")
    for rm in srms:
        assert rm.exit_mode == "hybrid" and rm.time_stop_bars == 12
        assert rm.allows_stop_loss() and rm.allows_trailing_stop()
        assert rm.allows_time_stop() is True


def test_apply_session_exit_mode_null_keeps_live():
    rm = StrategyRiskManager(Decimal("0.05"), Decimal("0.45"), Decimal("0.03"))
    port = SimpleNamespace(strategies=[SimpleNamespace(strategy_risk=rm)])
    assert svc.apply_session_exit_mode(
        port, SimpleNamespace(exit_mode=None, time_stop_bars=None)) == (
            "live", None, "default")
    assert rm.exit_mode == "live" and rm.time_stop_bars is None
    assert rm.allows_time_stop() is False


# --- 会话 CRUD ------------------------------------------------------------

def test_create_session_persists_exit_mode():
    db = _db()
    result = _session(db, exit_mode="trailing", time_stop_bars=9)
    assert result["exit_mode"] == "trailing"
    assert result["time_stop_bars_effective"] == 9
    row = db.query(LiveSession).filter_by(id=result["id"]).first()
    assert (row.exit_mode, row.time_stop_bars) == ("trailing", 9)


def test_create_session_default_is_live():
    db = _db()
    result = _session(db)
    assert result["exit_mode"] is None
    assert result["exit_mode_effective"] == "live"
    assert result["time_stop_bars_effective"] is None
    assert result["exit_mode_source"] == "default"


def test_running_session_edit_queues_exit_mode_until_restart():
    db = _db()
    sid = _session(db)["id"]
    ok, result = svc.update_session(
        db, sid,
        {"exit_mode": "hybrid", "time_stop_bars": 15},
        {sid: _fake_engine()},
    )
    assert ok is True
    assert result["effective_at"] == "next_start"
    assert set(result["pending"]) == {"exit_mode", "time_stop_bars"}
    row = db.query(LiveSession).filter_by(id=sid).first()
    assert row.exit_mode is None  # 运行中未直接改库
    pending = (
        db.query(LiveSessionPendingChange)
        .filter(LiveSessionPendingChange.live_session_id == sid,
                LiveSessionPendingChange.status == "pending")
        .count()
    )
    assert pending == 2
    assert svc.apply_pending_changes(db, sid) == 2
    db.refresh(row)
    assert (row.exit_mode, row.time_stop_bars) == ("hybrid", 15)


def test_stopped_session_edit_applies_immediately():
    db = _db()
    sid = _session(db)["id"]
    ok, result = svc.update_session(
        db, sid, {"exit_mode": "signal", "time_stop_bars": 20}, {})
    assert ok is True
    assert result["effective_at"] == "now"
    row = db.query(LiveSession).filter_by(id=sid).first()
    assert (row.exit_mode, row.time_stop_bars) == ("signal", 20)


def test_update_rejects_clearing_bars_of_hybrid_session():
    """存量 hybrid 会话只改天数（清空）→ 400，不允许静默退化成无时间止损。"""
    db = _db()
    sid = _session(db, exit_mode="hybrid", time_stop_bars=20)["id"]
    ok, result = svc.update_session(
        db, sid, {"time_stop_bars": None}, {})
    assert ok is False
    assert result[0] == 400 and "time_stop_bars" in result[1]
    row = db.query(LiveSession).filter_by(id=sid).first()
    assert (row.exit_mode, row.time_stop_bars) == ("hybrid", 20)


# --- 理论 vs 实盘漂移告警 --------------------------------------------------

def test_drift_detects_exit_mode_mismatch():
    db = _db()
    ps = PortfolioStrategy(
        name="p", stock_pool_id=1, initial_capital=100000)
    db.add(ps)
    db.commit()
    rec = _record(db, ps.id, {"exit_mode": "live", "time_stop_bars": None})
    info = _session(
        db, backtest_record_id=rec.id,
        exit_mode="hybrid", time_stop_bars=20)
    session_row = db.query(LiveSession).filter_by(id=info["id"]).first()
    drift = svc.compute_params_drift(db, session_row)
    assert drift["drifted"] is True
    assert {f["field"] for f in drift["fields"]} >= {
        "exit_mode", "time_stop_bars"}
    assert drift["block_enabled"] is False


def test_old_snapshot_without_exit_mode_has_no_false_drift():
    db = _db()
    ps = PortfolioStrategy(
        name="p", stock_pool_id=1, initial_capital=100000)
    db.add(ps)
    db.commit()
    rec = _record(db, ps.id, {"initial_capital": "100000.00"})
    info = _session(db, backtest_record_id=rec.id)
    session_row = db.query(LiveSession).filter_by(id=info["id"]).first()
    drift = svc.compute_params_drift(db, session_row)
    assert drift["checked"] is True
    assert drift["drifted"] is False
    assert not [f for f in drift["fields"]
                if f["field"] in ("exit_mode", "time_stop_bars")]
