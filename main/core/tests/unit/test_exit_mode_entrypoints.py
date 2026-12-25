"""退出模式（exit_mode/time_stop_bars）三入口接线回归（2026-12-24）。

覆盖：
- 多组合 / walk-forward / 参数微扰请求模型与统一校验（signal/hybrid 缺
  time_stop_bars → 与单组合逐字一致的错误文案）；
- 多组合服务层把 run 级模式注入每个组合的每个策略，并写进成员快照；
- walk-forward / 参数微扰子请求带上父请求的模式与持有天数；
- params_snapshot 与增量指纹含这两键。
"""
import json
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import polars as pl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, Formula, FormulaSignal, PortfolioStrategy, StockPool, StockPoolStock,
    Strategy, BacktestRecord, BacktestRunGroup,
    ParamPerturbRun, WalkForwardRun,
)
from core.services import backtest_service as svc
from core.services import incremental_backtest as ib
from core.services import param_perturb_service as pp
from core.services import walk_forward_service as wf
from core.tq.gate import TdxTaskBlocked


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    yield db
    db.close()


def _seed(db):
    pool = StockPool(code="TEST", name="test_pool")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ",
                          stock_name="平安银行"))
    formula = Formula(name="open_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    db.add(FormulaSignal(formula_id=formula.id, signal_name="open_sig",
                         signal_type="OPEN", trigger_value=1))
    db.flush()
    ps = PortfolioStrategy(
        name="test_portfolio", stock_pool_id=pool.id,
        benchmark_index="000300.SH", initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(ps)
    db.flush()
    db.add(Strategy(
        portfolio_id=ps.id, name="s1", formula_id=formula.id,
        period="1d", role="master",
        capital_ratio=Decimal("0.6"), max_positions=5,
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    ))
    db.commit()
    return ps, pool, formula


def _add_second_portfolio(db, pool, formula):
    ps2 = PortfolioStrategy(
        name="test_portfolio_2", stock_pool_id=pool.id,
        benchmark_index="000300.SH", initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(ps2)
    db.flush()
    db.add(Strategy(
        portfolio_id=ps2.id, name="s2", formula_id=formula.id,
        period="1d", role="master",
        capital_ratio=Decimal("0.6"), max_positions=5,
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    ))
    db.commit()
    return ps2


def _klines():
    df = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30),
                     datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10.2"), Decimal("9.0")],
        "High": [Decimal("10.3"), Decimal("10.5"), Decimal("9.2")],
        "Low": [Decimal("9.9"), Decimal("8.9"), Decimal("8.8")],
        "Close": [Decimal("10.2"), Decimal("9.0"), Decimal("9.1")],
        "Volume": [5_000_000, 5_000_000, 5_000_000],
    })
    return {"000001.SZ": {"1d": df}}


# ---------------------------------------------------------------------------
# 1. 请求模型 + 统一校验（四个入口同一份）
# ---------------------------------------------------------------------------
def _requests():
    from core.api.backtest import (
        BacktestRequest, MultiBacktestRequest, ParamPerturbRequest,
        WalkForwardRequest,
    )
    start, end = date(2026, 1, 5), date(2026, 6, 1)
    return (
        BacktestRequest(portfolio_strategy_id=1, name="a",
                        start_date=start, end_date=end),
        MultiBacktestRequest(portfolio_strategy_ids=[1, 2], name="m",
                             start_date=start, end_date=end),
        WalkForwardRequest(portfolio_strategy_id=1, name="w",
                           start_date=start, end_date=end),
        ParamPerturbRequest(portfolio_strategy_id=1, name="p",
                            start_date=start, end_date=end),
    )


def test_all_entrypoints_share_exit_mode_validation():
    from core.api.backtest import (
        _validate_backtest_request, _validate_multi_request,
        _validate_param_perturb_request, _validate_walk_forward_request,
    )
    single, multi, forward, perturb = _requests()
    validators = (
        _validate_backtest_request, _validate_multi_request,
        _validate_walk_forward_request, _validate_param_perturb_request,
    )
    for req, validator in zip((single, multi, forward, perturb), validators):
        # 默认 live：不要求时间止损
        assert validator(req) is None
        req.exit_mode = "signal"
        assert validator(req) == svc.validate_exit_mode_fields("signal", None)
        assert "time_stop_bars" in validator(req)
        req.time_stop_bars = 5
        assert validator(req) is None
        req.exit_mode = "bogus"
        assert validator(req) == svc.validate_exit_mode_fields("bogus", 5)


# ---------------------------------------------------------------------------
# 2. 多组合：注入每个策略 + 快照/组快照含两键
# ---------------------------------------------------------------------------
def test_run_multi_backtest_injects_exit_mode_to_each_strategy(
        db_session, monkeypatch):
    from core.api.backtest import MultiBacktestRequest

    ps1, pool, formula = _seed(db_session)
    ps2 = _add_second_portfolio(db_session, pool, formula)

    monkeypatch.setattr(
        svc, "build_klines",
        lambda ps, s, e, db=None, dividend_mode="front", **kw: _klines())
    monkeypatch.setattr(
        svc, "build_signal_cache",
        lambda ps, k, db=None, start=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(
        svc, "build_benchmark_data",
        lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_gate_tracker", lambda *a, **kw: None)
    monkeypatch.setattr(svc, "build_industry_tracker", lambda *a, **kw: None)
    monkeypatch.setattr(
        svc, "aggregate_run_group", lambda *a, **kw: {"series": []})
    monkeypatch.setattr(
        svc, "compute_post_backtest_analyses", lambda *a, **kw: None)
    monkeypatch.setattr(
        svc, "build_validation_verdict", lambda *a, **kw: {"status": "skipped"})
    monkeypatch.setattr(
        svc, "build_amount_cap_warning", lambda *a, **kw: None)

    captured = {}

    def _fake_run_multi(self, portfolios, **kw):
        captured["portfolios"] = portfolios
        return {
            p.portfolio_id: {
                "trades": [], "snapshots": [], "strategy_snapshots": {},
                "evaluations": {}, "strategy_evaluations": {},
                "pending_orders": [], "pending_order_count": 0,
            }
            for p in portfolios
        }

    monkeypatch.setattr(svc.BacktestEngine, "run_multi", _fake_run_multi)

    req = MultiBacktestRequest(
        portfolio_strategy_ids=[ps1.id, ps2.id], name="multi_exit",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        dividend_mode="front", exit_mode="hybrid", time_stop_bars=12,
    )
    out = svc.run_multi_backtest(db_session, [ps1, ps2], req)

    # 每个组合的每个策略都拿到 run 级模式（内存态，不落策略表）
    portfolios = captured["portfolios"]
    assert len(portfolios) == 2
    for port in portfolios:
        for ctx in port.strategies:
            assert ctx.strategy_risk.exit_mode == "hybrid"
            assert ctx.strategy_risk.time_stop_bars == 12

    # 成员快照：模式 + 天数 + 来源
    recs = (
        db_session.query(BacktestRecord)
        .filter_by(run_group_id=out["run_group_id"]).all()
    )
    assert len(recs) == 2
    for rec in recs:
        snap = json.loads(rec.params_snapshot)
        assert snap["exit_mode"] == "hybrid"
        assert snap["time_stop_bars"] == 12
        assert snap["exit_mode_source"] == "run"
    group = db_session.get(BacktestRunGroup, out["run_group_id"])
    gsnap = json.loads(group.params_snapshot)
    assert gsnap["exit_mode"] == "hybrid"
    assert gsnap["time_stop_bars"] == 12
    assert gsnap["exit_mode_source"] == "run"


def test_run_multi_backtest_rejects_signal_without_bars(db_session):
    from core.api.backtest import MultiBacktestRequest

    ps1, pool, formula = _seed(db_session)
    ps2 = _add_second_portfolio(db_session, pool, formula)
    req = MultiBacktestRequest(
        portfolio_strategy_ids=[ps1.id, ps2.id], name="bad",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        exit_mode="signal",
    )
    with pytest.raises(ValueError) as exc:
        svc.run_multi_backtest(db_session, [ps1, ps2], req)
    assert "time_stop_bars" in str(exc.value)


# ---------------------------------------------------------------------------
# 3. walk-forward / 参数微扰：子请求透传
# ---------------------------------------------------------------------------
def test_walk_forward_child_request_carries_exit_mode(db_session, monkeypatch):
    ps, _, _ = _seed(db_session)
    captured = []

    def _fake_run_backtest(db, ps, req, **kw):
        captured.append(req)
        return {"record_id": 1}

    monkeypatch.setattr(wf, "run_backtest", _fake_run_backtest)
    monkeypatch.setattr(wf, "safe_compute_robustness", lambda *a, **kw: None)
    req = SimpleNamespace(
        name="wf", start_date=date(2020, 1, 1), end_date=date(2024, 1, 1),
        train_years=3, test_years=1, oos_gate_min_ratio=0.5,
        dividend_mode="front", evaluation_profile="absolute",
        daily_loss_basis=None, exit_mode="hybrid", time_stop_bars=15,
    )
    out = wf.run_walk_forward(db_session, ps, req)
    assert out["status"] == "completed"
    assert captured and captured[0].exit_mode == "hybrid"
    assert captured[0].time_stop_bars == 15


def test_param_perturb_child_request_carries_exit_mode(db_session, monkeypatch):
    ps, _, _ = _seed(db_session)
    captured = []

    def _fake_run_backtest(db, ps, req, **kw):
        captured.append(req)
        return {"record_id": 1}

    monkeypatch.setattr(pp, "run_backtest", _fake_run_backtest)
    req = SimpleNamespace(
        name="pp", start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        perturb_pct=0.1, dividend_mode="front", evaluation_profile="absolute",
        daily_loss_basis=None, exit_mode="signal", time_stop_bars=7,
    )
    pp.run_param_perturb(db_session, ps, req)
    assert captured
    assert all(r.exit_mode == "signal" and r.time_stop_bars == 7
               for r in captured)


# ---------------------------------------------------------------------------
# 4. 快照与增量指纹含两键
# ---------------------------------------------------------------------------
def test_snapshot_and_params_fingerprint_include_exit_mode(db_session):
    ps, _, _ = _seed(db_session)
    snap = json.loads(svc.build_params_snapshot(
        ps, exit_mode="hybrid", time_stop_bars=12, exit_mode_source="run"))
    assert snap["exit_mode"] == "hybrid"
    assert snap["time_stop_bars"] == 12
    assert snap["exit_mode_source"] == "run"

    live_fp = ib.params_fingerprint(ps, "front", db_session)
    hybrid_fp = ib.params_fingerprint(
        ps, "front", db_session, exit_mode="hybrid", time_stop_bars=12)
    assert live_fp["hash"] != hybrid_fp["hash"]
    assert live_fp["parts"]["params"] != hybrid_fp["parts"]["params"]


# ---------------------------------------------------------------------------
# 5. 实盘占用 / 通道被拒：walk-forward 与参数微扰按 failed → 409 处理
#    （2026-12-25：与单组合 run_backtest 同语义，不得吞成「全窗/全轮出错」）
# ---------------------------------------------------------------------------
_LIVE_BUSY = "实盘占用 TQ 通道：实盘会话 #3 正在运行，…请盘后执行"


def _wf_req():
    # 3 个窗口（2020-2024 / 2021-2025 / 2022-2026），用于证明「整轮立刻终止」
    return SimpleNamespace(
        name="wf", start_date=date(2020, 1, 1), end_date=date(2026, 1, 1),
        train_years=3, test_years=1, oos_gate_min_ratio=0.5,
        dividend_mode="front", evaluation_profile="absolute",
        daily_loss_basis=None, exit_mode="live", time_stop_bars=None,
    )


def _pp_req():
    return SimpleNamespace(
        name="pp", start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        perturb_pct=0.1, dividend_mode="front", evaluation_profile="absolute",
        daily_loss_basis=None, exit_mode="live", time_stop_bars=None,
    )


def test_walk_forward_preflight_rejection_aborts_run(db_session, monkeypatch):
    """子回测发起前被拒（实盘占用）→ 整轮中止、run 标 failed、上抛 409 语义。"""
    ps, _, _ = _seed(db_session)
    calls = []

    def _rejected(db, ps, req, **kw):
        calls.append(1)
        return {"status": "failed", "error": _LIVE_BUSY}

    monkeypatch.setattr(wf, "run_backtest", _rejected)
    with pytest.raises(TdxTaskBlocked) as ei:
        wf.run_walk_forward(db_session, ps, _wf_req())

    assert _LIVE_BUSY in str(ei.value)
    assert len(calls) == 1, "整轮必须立刻终止，不得把拒绝吞成「单窗出错」跑完所有窗口"
    run = (db_session.query(WalkForwardRun)
           .order_by(WalkForwardRun.id.desc()).first())
    assert run is not None and run.status == "failed"
    assert _LIVE_BUSY in (run.error_message or "")
    assert run.completed_at is not None


def test_walk_forward_child_blocked_mid_run_marks_run_failed(db_session, monkeypatch):
    """发起后、运行中才启动实盘（取数阶段抛 TdxTaskBlocked）→ run failed + 上抛。"""
    ps, _, _ = _seed(db_session)

    def _blocked(db, ps, req, **kw):
        raise TdxTaskBlocked(_LIVE_BUSY, priority=2, reason="live_session_running")

    monkeypatch.setattr(wf, "run_backtest", _blocked)
    with pytest.raises(TdxTaskBlocked):
        wf.run_walk_forward(db_session, ps, _wf_req())
    run = (db_session.query(WalkForwardRun)
           .order_by(WalkForwardRun.id.desc()).first())
    assert run.status == "failed" and _LIVE_BUSY in (run.error_message or "")


def test_param_perturb_preflight_rejection_aborts_run(db_session, monkeypatch):
    """基准轮即被拒 → 不再跑任何扰动轮，run 标 failed 并上抛。"""
    ps, _, _ = _seed(db_session)
    calls = []

    def _rejected(db, ps, req, **kw):
        calls.append(1)
        return {"status": "failed", "error": _LIVE_BUSY}

    monkeypatch.setattr(pp, "run_backtest", _rejected)
    with pytest.raises(TdxTaskBlocked):
        pp.run_param_perturb(db_session, ps, _pp_req())

    assert len(calls) == 1, "基准轮被拒后不得继续跑扰动轮"
    run = (db_session.query(ParamPerturbRun)
           .order_by(ParamPerturbRun.id.desc()).first())
    assert run.status == "failed" and _LIVE_BUSY in (run.error_message or "")


def test_param_perturb_child_blocked_mid_run_marks_run_failed(db_session, monkeypatch):
    ps, _, _ = _seed(db_session)

    def _blocked(db, ps, req, **kw):
        raise TdxTaskBlocked(_LIVE_BUSY, priority=2, reason="live_session_running")

    monkeypatch.setattr(pp, "run_backtest", _blocked)
    with pytest.raises(TdxTaskBlocked):
        pp.run_param_perturb(db_session, ps, _pp_req())
    run = (db_session.query(ParamPerturbRun)
           .order_by(ParamPerturbRun.id.desc()).first())
    assert run.status == "failed" and _LIVE_BUSY in (run.error_message or "")


def test_walk_forward_route_returns_409_on_live_occupancy(db_session, monkeypatch):
    """路由口径与单组合一致：failed dict → body-code 409 + 可读原因。"""
    from core.api import backtest as bt_api

    ps, _, _ = _seed(db_session)
    monkeypatch.setattr(
        bt_api, "_svc_run_walk_forward",
        lambda db, ps, req: {"status": "failed", "error": _LIVE_BUSY})
    req = bt_api.WalkForwardRequest(
        portfolio_strategy_id=ps.id, name="wf",
        start_date=date(2020, 1, 1), end_date=date(2026, 1, 1))
    resp = bt_api.run_walk_forward(req, db=db_session)
    assert resp["code"] == 409
    assert _LIVE_BUSY in resp["message"]


def test_param_perturb_route_returns_409_when_child_blocked(db_session, monkeypatch):
    """运行中才启动实盘（抛 TdxTaskBlocked）→ 路由 409，不是 500。"""
    from core.api import backtest as bt_api

    ps, _, _ = _seed(db_session)

    def _blocked(db, ps, req):
        raise TdxTaskBlocked(_LIVE_BUSY, priority=2, reason="live_session_running")

    monkeypatch.setattr(bt_api, "_svc_run_param_perturb", _blocked)
    req = bt_api.ParamPerturbRequest(
        portfolio_strategy_id=ps.id, name="pp",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31))
    resp = bt_api.run_param_perturb(req, db=db_session)
    assert resp["code"] == 409
    assert _LIVE_BUSY in resp["message"]
