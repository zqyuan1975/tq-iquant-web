"""H2 参数绑定：params_drift 默认只告警、绝不阻断启动；可选开关才 409（A7）。

不启动真实引擎：build_engine / resolve_stock_codes / preflight 全部 mock。
"""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from core.models import (
    BacktestRecord, LiveDecisionEvent, LiveSession, LiveSessionPortfolio,
    PortfolioStrategy,
)
from core.services import live_service as svc


def _fake_engine():
    dispatcher = SimpleNamespace(
        heartbeat=lambda: True, channel="alert", last_error="",
        execute_mode="direct",
    )
    return SimpleNamespace(
        dispatcher=dispatcher, start_warnings=[], portfolios=[],
        recover=lambda db: None,
    )


def _mk_ps(db, *, initial_capital="500000.00", max_holdings=10):
    ps = PortfolioStrategy(
        name="p", stock_pool_id=1,
        initial_capital=Decimal(initial_capital), max_holdings=max_holdings,
    )
    db.add(ps)
    db.commit()
    db.refresh(ps)
    return ps


def _mk_record(db, ps_id, snapshot):
    rec = BacktestRecord(
        portfolio_strategy_id=ps_id, name="r",
        start_date=date(2026, 1, 1), end_date=date(2026, 6, 30),
        status="completed", params_snapshot=json.dumps(snapshot),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def _mk_session(db, record_id=None, portfolio_id=None):
    row = LiveSession(
        name="s", mode="simulation", engine="tdx", status="stopped",
        execution_mode="alert", backtest_record_id=record_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    if portfolio_id is not None:
        db.add(LiveSessionPortfolio(
            session_id=row.id, portfolio_strategy_id=portfolio_id))
        db.commit()
    return row


def test_unbound_session_has_no_drift(db_session):
    session = _mk_session(db_session)
    assert svc.compute_params_drift(db_session, session) is None


def test_drift_detected_and_run_level_fields_ignored(db_session):
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id, {
        "initial_capital": "800000.00",   # 与组合配置不一致 → 漂移
        "max_holdings": 10,               # 数值归一后相等 → 不漂移
        "volume_limit_ratio": "0.30",     # run 级覆盖字段 → 跳过
    })
    session = _mk_session(db_session, rec.id)
    drift = svc.compute_params_drift(db_session, session)
    assert drift["checked"] is True
    assert drift["drifted"] is True
    names = [f["field"] for f in drift["fields"]]
    assert names == ["initial_capital"]
    assert drift["block_enabled"] is False


def test_open_rank_mode_drift_detected(db_session, monkeypatch):
    """名额分配口径在组合 JSON 侧，原漂移比对漏掉 → 回测 industry / 实盘 code_order 无提示。"""
    from core.services import portfolio_settings

    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id, {
        "open_rank": {
            "version": "open_rank_v1",
            "mode": "industry",
            "seed": 20261207,
            "industry_rank_enabled": True,
            "industry_max_per_industry": 3,
        },
    })
    session = _mk_session(db_session, rec.id)
    # 当前组合设置：code_order + 无行业上限 → mode/enabled/cap 三项漂移
    monkeypatch.setattr(portfolio_settings, "get_industry_settings", lambda pid: {
        "open_rank_mode": "code_order",
        "open_rank_seed": 20261207,
        "industry_rank_enabled": False,
        "industry_max_per_industry": 2,
    })
    drift = svc.compute_params_drift(db_session, session)
    assert drift["drifted"] is True
    names = [f["field"] for f in drift["fields"]]
    assert "open_rank.mode" in names
    assert "open_rank.industry_rank_enabled" in names
    assert "open_rank.industry_max_per_industry" in names
    # seed 相同 → 不报漂移
    assert "open_rank.seed" not in names


def test_open_rank_old_snapshot_missing_fields_no_false_drift(db_session, monkeypatch):
    """旧记录 open_rank 块缺行业上限字段 → 按当时默认解释，不制造假漂移。"""
    from core.services import portfolio_settings

    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id, {
        "open_rank": {"version": "open_rank_v1", "mode": "code_order", "seed": None},
    })
    session = _mk_session(db_session, rec.id)
    monkeypatch.setattr(portfolio_settings, "get_industry_settings", lambda pid: {
        "open_rank_mode": "code_order",
        "open_rank_seed": 20261207,
        "industry_rank_enabled": False,
        "industry_max_per_industry": 2,
    })
    drift = svc.compute_params_drift(db_session, session)
    assert drift["drifted"] is False and drift["fields"] == []


def test_numeric_normalization_avoids_false_positive(db_session):
    ps = _mk_ps(db_session, initial_capital="500000.00")
    rec = _mk_record(db_session, ps.id, {
        "initial_capital": "500000.0",    # 只是格式差异
        "max_holdings": "10.0",
    })
    session = _mk_session(db_session, rec.id)
    drift = svc.compute_params_drift(db_session, session)
    assert drift["drifted"] is False and drift["fields"] == []


def test_params_drift_does_not_block_start(db_session, monkeypatch):
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id, {"initial_capital": "800000.00"})
    session = _mk_session(db_session, rec.id, portfolio_id=ps.id)

    monkeypatch.setattr(svc, "load_config", lambda: {"tq_trade": {}})
    monkeypatch.setattr(svc, "resolve_stock_codes",
                        lambda db, pid: {"600000.SH"})
    monkeypatch.setattr(svc, "build_engine", lambda *a, **kw: _fake_engine())
    monkeypatch.setattr(svc, "preflight_signal_config",
                        lambda db, sid, mode: None)
    monkeypatch.setattr(svc, "recommended_channel_warnings",
                        lambda db, session, engines: [])

    engine, sess, err = svc.start_session(
        db_session, session.id, {}, "simulation")
    assert err is None and engine is not None
    events = (
        db_session.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.live_session_id == session.id).all()
    )
    assert [e for e in events if e.gate == "params_drift" and e.action == "notify"]


def test_params_drift_block_switch_returns_409(db_session, monkeypatch):
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id, {"initial_capital": "800000.00"})
    session = _mk_session(db_session, rec.id)

    monkeypatch.setattr(svc, "load_config", lambda: {
        "tq_trade": {"params_drift_block": True},
    })

    engine, sess, err = svc.start_session(
        db_session, session.id, {}, "simulation")
    assert engine is None
    assert err is not None and err[0] == 409
    assert err[2]["rule"] == "params_drift"
    assert any(f["field"] == "initial_capital" for f in err[2]["fields"])


# ---------------------------------------------------------------------------
# 退出模式漂移（2026-12-24）：子记录不再恒 live；跨模式不重复报天数
# ---------------------------------------------------------------------------
def _set_session_exit_mode(db, session, mode, bars):
    session.exit_mode = mode
    session.time_stop_bars = bars
    db.commit()


def test_exit_mode_same_mode_and_bars_no_drift(db_session):
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id,
                     {"exit_mode": "hybrid", "time_stop_bars": 20})
    session = _mk_session(db_session, rec.id)
    _set_session_exit_mode(db_session, session, "hybrid", 20)
    drift = svc.compute_params_drift(db_session, session)
    assert drift["checked"] is True
    assert drift["drifted"] is False and drift["fields"] == []


def test_exit_mode_cross_mode_reports_mode_only(db_session):
    """快照 live / 会话 hybrid：只报 exit_mode，不再额外报 time_stop_bars
    （天数跨模式天然不等，重复报会把真实原因掩盖成两条）。"""
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id,
                     {"exit_mode": "live", "time_stop_bars": None})
    session = _mk_session(db_session, rec.id)
    _set_session_exit_mode(db_session, session, "hybrid", 20)
    drift = svc.compute_params_drift(db_session, session)
    assert [f["field"] for f in drift["fields"]] == ["exit_mode"]


def test_exit_mode_same_mode_bars_differs_reports_bars(db_session):
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id,
                     {"exit_mode": "hybrid", "time_stop_bars": 20})
    session = _mk_session(db_session, rec.id)
    _set_session_exit_mode(db_session, session, "hybrid", 30)
    drift = svc.compute_params_drift(db_session, session)
    assert [f["field"] for f in drift["fields"]] == ["time_stop_bars"]
    assert drift["fields"][0]["snapshot"] == "20"
    assert drift["fields"][0]["current"] == "30"


# ---------------------------------------------------------------------------
# E-12（2026-12-24）：未绑单记录时，运行组 / 拼盘成员记录快照也要做退出模式比对
# ---------------------------------------------------------------------------
def _mk_group(db, snapshot):
    from core.models import BacktestRunGroup
    group = BacktestRunGroup(
        name="g", status="completed", params_snapshot=json.dumps(snapshot),
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    return group


def _mk_plan(db, record_id=None):
    from core.models import CapitalPairingPlan
    plan = CapitalPairingPlan(
        name="plan", status="ACTIVE", backtest_record_id=record_id,
        portfolio_strategy_id=_mk_ps(db).id,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def test_run_group_exit_mode_drift_visible_for_stopped_session(db_session):
    """停止态会话 + 运行组绑定：运行组快照 hybrid/20 vs 会话 live → 报 exit_mode。"""
    group = _mk_group(db_session, {"exit_mode": "hybrid", "time_stop_bars": 20})
    session = _mk_session(db_session)
    session.backtest_run_group_id = group.id
    db_session.commit()

    drift = svc.compute_params_drift(db_session, session)
    assert drift is not None and drift["checked"] is True
    assert drift["drifted"] is True
    assert [f["field"] for f in drift["fields"]] == ["exit_mode"]
    assert drift["fields"][0]["snapshot"] == "hybrid"
    assert drift["fields"][0]["current"] == "live"
    # 默认告警不阻塞
    assert drift["block_enabled"] is False


def test_run_group_same_mode_no_false_drift(db_session):
    group = _mk_group(db_session, {"exit_mode": "hybrid", "time_stop_bars": 20})
    session = _mk_session(db_session)
    session.backtest_run_group_id = group.id
    _set_session_exit_mode(db_session, session, "hybrid", 20)
    drift = svc.compute_params_drift(db_session, session)
    assert drift["checked"] is True and drift["drifted"] is False


def test_pairing_member_record_exit_mode_drift(db_session):
    """拼盘绑定：成员记录快照 signal/5 vs 会话 live → 报 exit_mode（同一条告警口径）。"""
    from core.models import CapitalPairing
    ps = _mk_ps(db_session)
    rec = _mk_record(db_session, ps.id,
                     {"exit_mode": "signal", "time_stop_bars": 5})
    plan = _mk_plan(db_session)
    db_session.add(CapitalPairing(
        pairing_plan_id=plan.id, scope="L2", lender_type="strategy",
        lender_id=1, lender_record_id=rec.id, borrower_type="strategy",
        borrower_id=2, status="ACTIVE"))
    db_session.commit()
    session = _mk_session(db_session)
    session.pairing_plan_id = plan.id
    db_session.commit()

    drift = svc.compute_params_drift(db_session, session)
    assert drift["checked"] is True and drift["drifted"] is True
    assert [f["field"] for f in drift["fields"]] == ["exit_mode"]
    assert drift["fields"][0]["snapshot"] == "signal"
    assert "成员记录" in drift["fields"][0]["source"]


def test_pairing_without_record_snapshot_is_unchecked(db_session):
    plan = _mk_plan(db_session)
    session = _mk_session(db_session)
    session.pairing_plan_id = plan.id
    db_session.commit()
    drift = svc.compute_params_drift(db_session, session)
    assert drift["checked"] is False and drift["drifted"] is False
    assert "快照" in drift["reason"]


def test_unbound_session_still_returns_none(db_session):
    session = _mk_session(db_session)
    assert svc.compute_params_drift(db_session, session) is None
