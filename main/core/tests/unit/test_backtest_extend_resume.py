"""回测续跑（延长截止日，只跑新增时期并接上原记录）单测。

锁定：
- 口径守卫：策略参数/池成分/日期/版本变化一律拒绝，绝不混算；
- 有界回放起点按历史交易日序列回看，账本重建与快照/成交一致；
- 检查点存取与口径判废；
- 续跑只追加 date > cutoff 的快照/成交/决策，全期评估重算；
- 失败/取消零污染（原记录状态与截止日不变）。
"""
import json
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base
from core.engine.event import TradeEvent
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import (
    BacktestDailySnapshot, BacktestDecisionEvent, BacktestEvaluation,
    BacktestRecord, BacktestTrade,
    Formula, PortfolioStrategy, Strategy, StockPool, StockPoolStock,
)
from core.services import backtest_resume as br
from core.services import backtest_service as bts
from tq_iquant_shared.constants import SignalType, TradeType

_T0 = date(2026, 1, 5)
_T1 = date(2026, 1, 6)
_T2 = date(2026, 1, 7)
_T3 = date(2026, 1, 8)
_CODE = "000001.SZ"


@pytest.fixture
def db_session():
    """StaticPool 内存库：API 子线程与业务代码共享同一连接，避免跨线程建表/锁问题。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _make_portfolio():
    rm = PortfolioRiskManager(Decimal("0.15"), Decimal("0.05"))
    p = Portfolio(901, Decimal("1000000"), rm)
    p.strategies.append(StrategyContext(
        901, "1d", Decimal("1"), 20, single_open_ratio=Decimal("0.05")))
    return p


def _make_ps(db, with_pool=True):
    pool = None
    if with_pool:
        pool = StockPool(id=901, code="TEST_RESUME", name="续跑测试池")
        db.add(pool)
        db.flush()
        db.add(StockPoolStock(pool_id=pool.id, stock_code=_CODE))
    ps = PortfolioStrategy(
        id=901, name="续跑组合", stock_pool_id=(pool.id if pool else None),
        initial_capital=Decimal("1000000"), buy_commission_rate=Decimal("0.0003"),
        sell_commission_rate=Decimal("0.0003"), min_commission=Decimal("5"),
        stamp_duty_rate=Decimal("0.0005"), transfer_fee_rate=Decimal("0.00001"),
        slippage=Decimal("0.001"), max_drawdown=Decimal("0.15"),
        daily_loss_limit=Decimal("0.05"),
    )
    db.add(ps)
    db.flush()
    formula = Formula(id=901, name="续跑测试公式", content="CLOSE>MA(CLOSE,5)")
    db.add(formula)
    db.flush()
    st = Strategy(
        id=901, portfolio_id=ps.id, name="策略A", formula_id=formula.id,
        period="1d", role="master",
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.50"),
        trailing_stop_ratio=Decimal("0.03"), max_order_amount=Decimal("500000"),
    )
    db.add(st)
    db.flush()
    return ps, st


def _params(ps, strategies, stock_pool_codes=None):
    return json.loads(bts.build_params_snapshot(
        ps, dividend_mode="exact",
        stock_pool_ids={ps.stock_pool_id} if ps.stock_pool_id else set(),
        fee_reserve_enabled=False, bond_t0_enabled=False, bond_lot_enabled=False,
        adaptive_slippage_enabled=False, slippage_impact_coef=None,
        volume_limit_enabled=False, volume_limit_ratio=None,
        equity_cap=None, equity_cap_mode="cap",
        daily_close_peak_enabled=False, daily_loss_basis="equity",
        strategies=strategies,
        stock_pool_codes=({901: stock_pool_codes} if stock_pool_codes and
                          isinstance(stock_pool_codes, (set, list, tuple))
                          else (stock_pool_codes or {})),
        market_gate_enabled=False, exit_mode="live", time_stop_bars=None,
        data_start="2026-01-05",
    ) or "{}")


def _make_record(db, ps, st, end_date=_T2, with_pool=True):
    rec = BacktestRecord(
        id=901, portfolio_strategy_id=ps.id, name="09",
        start_date=_T0, end_date=end_date, status="completed",
        params_snapshot=json.dumps(_params(
            ps, [st], {_CODE} if with_pool else {}), ensure_ascii=False),
        evaluation_profile="absolute",
    )
    db.add(rec)
    db.flush()
    for i, d in enumerate((_T0, _T1, _T2)):
        cash = Decimal("900000") - Decimal(i) * Decimal("10000")
        mv = Decimal("100000") + Decimal(i) * Decimal("10000")
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=cash + mv, cash=cash, market_value=mv,
            benchmark_value=Decimal("3000") + Decimal(i),
            positions_json=json.dumps([{
                "stock_code": _CODE, "quantity": 1000,
                "sellable_quantity": 1000, "market_value": str(mv),
                "cost_value": "98000",
            }]),
        ))
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="strategy", target_id=st.id,
            snap_date=d, total_value=cash + mv, cash=cash, market_value=mv,
            positions_json=json.dumps([{
                "stock_code": _CODE, "quantity": 1000,
                "sellable_quantity": 1000, "market_value": str(mv),
                "cost_value": "98000",
            }]),
        ))
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=st.id, signal_name="OPEN",
        signal_type="OPEN", stock_code=_CODE, trade_type="BUY",
        price=Decimal("10"), quantity=1000, amount=Decimal("10000"),
        commission=Decimal("5"), stamp_duty=Decimal("0"),
        transfer_fee=Decimal("0.1"),
        bar_time=datetime.combine(_T0, datetime.min.time()),
    ))
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=st.id,         signal_name="stop_loss",
        signal_type=SignalType.STOP_LOSS, stock_code=_CODE, trade_type="SELL",
        price=Decimal("11"), quantity=200, amount=Decimal("2200"),
        commission=Decimal("5"), stamp_duty=Decimal("1.1"),
        transfer_fee=Decimal("0.02"),
        bar_time=datetime.combine(_T1, datetime.min.time()),
    ))
    db.commit()
    return rec


# ---------------------------------------------------------------- 守卫与预检
def test_precheck_ok_and_date_guards(db_session):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    ok = br.check_resume_eligibility(db_session, rec.id, _T3)
    assert ok["ok"] is True, ok["reason"]
    assert ok["info"]["cutoff_date"] == _T2.isoformat()
    assert ok["info"]["mode"] == "bounded_replay"
    assert ok["info"]["replay_trading_days"] == 60
    assert br.check_resume_eligibility(db_session, rec.id, _T2)["ok"] is False
    assert br.check_resume_eligibility(db_session, 9999)["ok"] is False
    rec.status = "failed"
    db_session.commit()
    assert "已完成" in br.check_resume_eligibility(db_session, rec.id, _T3)["reason"]


def test_guard_rejects_strategy_param_drift(db_session):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    st.stop_loss_ratio = Decimal("0.08")
    db_session.commit()
    res = br.check_resume_eligibility(db_session, rec.id, _T3)
    assert res["ok"] is False
    assert "策略 #901" in res["reason"]


def test_guard_rejects_pool_drift(db_session):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    db_session.add(StockPoolStock(pool_id=ps.stock_pool_id, stock_code="600000.SH"))
    db_session.commit()
    res = br.check_resume_eligibility(db_session, rec.id, _T3)
    assert res["ok"] is False
    assert "股票池成分" in res["reason"]


def test_guard_accepts_legacy_participation_default(db_session):
    """历史快照缺 zero_volume_policy 且现行值=旧行为默认值时允许续跑；
    显式值不同或现行值非默认值仍必须拒绝。"""
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    params = json.loads(rec.params_snapshot)
    # 模拟 #4/#6 等历史快照：participation 块尚无 zero_volume_policy 键
    params["participation"] = {
        "enabled": False, "ratio": 0.1, "granularity": "5m", "max_days": 3,
        "min_slice_amount": 20000.0, "bar_share": 0.1, "bar_volume_factor": 1.0,
        "model_version": "daily_participation_v4", "minute_root": None,
    }
    rec.params_snapshot = json.dumps(params)
    db_session.commit()
    assert br.check_resume_eligibility(db_session, rec.id, _T3)["ok"] is True

    # 显式值与现行默认值不同 → 仍按口径变化拒绝
    params["participation"]["zero_volume_policy"] = "skip"
    rec.params_snapshot = json.dumps(params)
    db_session.commit()
    res = br.check_resume_eligibility(db_session, rec.id, _T3)
    assert res["ok"] is False and "zero_volume_policy" in res["reason"]


def test_guard_fingerprint_tracks_engine_versions(db_session):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    params = json.loads(rec.params_snapshot)
    fp = br.guard_fingerprint(params, "exact")
    assert fp == br.guard_fingerprint(params, "exact")
    assert fp != br.guard_fingerprint(params, "front")


# ---------------------------------------------------------------- 起点与账本重建
def test_replay_start_date_follows_trading_day_sequence():
    dates = [_T0, _T1, _T2, _T3]
    start, seed = br._replay_start_date(dates, _T3, 2)
    assert start == _T1
    assert seed == _T0
    start2, seed2 = br._replay_start_date(dates, _T0, 60)
    assert start2 == _T0 and seed2 is None
    with pytest.raises(ValueError):
        br._replay_start_date(dates, date(2026, 1, 9), 5)


def test_rebuild_seed_from_db_matches_snapshot_and_trades(db_session):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    state = br._rebuild_seed_from_db(db_session, rec.id, ps, _T1)
    assert Decimal(state["cash"]) == Decimal("890000")
    positions = state["positions"]["0"]
    assert positions[_CODE]["quantity"] == 1000
    assert positions[_CODE]["avg_cost"] == Decimal("98")
    assert positions[_CODE]["first_buy_date"] == _T0
    assert positions[_CODE]["highest_price"] >= Decimal("110")
    assert Decimal(state["risk"]["peak_value"]) >= Decimal("990000")
    assert state["risk_cooldown"].get("%s|%s" % (st.id, _CODE)) == _T1.isoformat()


# ---------------------------------------------------------------- 检查点
def test_checkpoint_roundtrip_and_guard_invalidation(db_session, monkeypatch, tmp_path):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    monkeypatch.setattr(br, "_checkpoint_path", lambda rid: tmp_path / ("ck_%s.json" % rid))
    portfolio = _make_portfolio()
    portfolio.account.cash = Decimal("888888")
    save_params = json.loads(rec.params_snapshot)
    br.save_checkpoint(db_session, rec.id, portfolio, _T2, save_params, "exact",
                       pending_orders=[], benchmark_data={_T2: Decimal("3000")})
    ck = br.load_checkpoint(rec.id)
    assert ck["as_of_date"] == _T2.isoformat()
    assert Decimal(ck["portfolio"]["cash"]) == Decimal("888888")
    assert ck["guard"] == br.guard_fingerprint(save_params, "exact")
    # 用另一口径落一份检查点 → 与记录冻结口径指纹不符，判废回落有界回放
    br.save_checkpoint(db_session, rec.id, portfolio, _T2, save_params, "front",
                       pending_orders=[], benchmark_data={_T2: Decimal("3000")})
    assert br.check_resume_eligibility(db_session, rec.id)["info"]["mode"] == "bounded_replay"


def test_portfolio_state_roundtrip():
    portfolio = _make_portfolio()
    portfolio.account.cash = Decimal("765432.10")
    ctx = portfolio.strategies[0]
    pos = Position(_CODE)
    pos.buy(1000, Decimal("12.34"), datetime(2026, 1, 5, 9, 30))
    pos.highest_price = Decimal("13.50")
    ctx.positions[_CODE] = pos
    portfolio._risk_cooldown[(ctx.strategy_id, _CODE)] = _T1
    state = br._portfolio_state(portfolio)
    restored = _make_portfolio()
    br._restore_portfolio_state(restored, state)
    assert restored.account.cash == Decimal("765432.10")
    assert restored.strategies[0].positions[_CODE].highest_price == Decimal("13.50")
    assert restored.strategies[0].positions[_CODE]._lots == {_T0: 1000}
    assert restored._risk_cooldown == {(ctx.strategy_id, _CODE): _T1}


# ---------------------------------------------------------------- 续跑执行（模拟引擎）
def _patch_run_env(monkeypatch, tmp_path, engine_result, fail_engine=False):
    import polars as pl

    def _fake_klines(ps, start, end, db=None, dividend_mode="exact", stats=None, **kw):
        ts = [datetime(2026, 1, d.day) for d in (_T0, _T1, _T2, _T3)]
        df = pl.DataFrame({
            "datetime": ts, "Open": [10.0] * 4, "High": [11.0] * 4,
            "Low": [9.0] * 4, "Close": [10.5] * 4, "Volume": [10000] * 4,
        })
        return {_CODE: {"1d": df}}

    monkeypatch.setattr(br, "load_config", lambda: {"backtest": {
        "resume_replay_trading_days": 1}})
    monkeypatch.setattr(br.bts, "build_klines", _fake_klines)
    monkeypatch.setattr(br, "build_signal_cache", lambda *a, **kw: {})
    monkeypatch.setattr(br, "build_signal_warnings", lambda *a, **kw: [])
    monkeypatch.setattr(br, "build_benchmark_data", lambda *a, **kw: {_T3: Decimal("3001")})
    monkeypatch.setattr(br, "build_gate_tracker", lambda *a, **kw: None)
    monkeypatch.setattr(br, "build_prev_close_by_day", lambda *a, **kw: {})
    monkeypatch.setattr(br, "_assemble_portfolio", lambda *a, **kw: _make_portfolio())
    monkeypatch.setattr(br, "live_tq_occupancy_reason", lambda: None)
    monkeypatch.setattr(br, "save_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(br, "recompute_evaluation", lambda *a, **kw: {"status": "ok"})
    monkeypatch.setattr(br, "compute_post_backtest_analyses", lambda *a, **kw: {})
    monkeypatch.setattr(
        "core.services.security_guard.security_preflight", lambda db=None: None)

    class _FakeEngine:
        def run(self, *a, **kw):
            if fail_engine:
                raise RuntimeError("引擎异常")
            return engine_result

    monkeypatch.setattr(br, "BacktestEngine", _FakeEngine)
    monkeypatch.setattr(br, "_checkpoint_path", lambda rid: tmp_path / ("ck_%s.json" % rid))


def _engine_result():
    def snap(d, val):
        return {"snap_date": d, "total_value": Decimal(val),
                "cash": Decimal(val) - Decimal("100000"),
                "market_value": Decimal("100000"),
                "benchmark_value": Decimal("3001"),
                "positions": []}
    return {
        "trades": [
            SimpleNamespace(
                strategy_id=901, signal_name="OPEN", signal_type=SignalType.OPEN,
                stock_code=_CODE, trade_type=TradeType.BUY, price=Decimal("10"),
                quantity=100, amount=Decimal("1000"), commission=Decimal("5"),
                stamp_duty=Decimal("0"), transfer_fee=Decimal("0.1"),
                trade_time=datetime.combine(_T2, datetime.min.time())),  # 回放段，丢弃
            SimpleNamespace(
                strategy_id=901, signal_name="OPEN", signal_type=SignalType.OPEN,
                stock_code=_CODE, trade_type=TradeType.BUY, price=Decimal("10"),
                quantity=200, amount=Decimal("2000"), commission=Decimal("5"),
                stamp_duty=Decimal("0"), transfer_fee=Decimal("0.2"),
                trade_time=datetime.combine(_T3, datetime.min.time())),  # 新增段，保留
        ],
        "snapshots": [snap(_T2, "990000"), snap(_T3, "995000")],
        "strategy_snapshots": {901: [snap(_T2, "990000"), snap(_T3, "995000")]},
        "decisions": [
            {"gate": "open_slot_allocation", "layer": "signal_gate", "action": "allocate",
             "portfolio_id": 901, "strategy_id": 901, "stock_code": None,
             "bar_time": datetime.combine(_T2, datetime.min.time()), "message": "回放段"},
            {"gate": "open_slot_allocation", "layer": "signal_gate", "action": "allocate",
             "portfolio_id": 901, "strategy_id": 901, "stock_code": None,
             "bar_time": datetime.combine(_T3, datetime.min.time()), "message": "新增段"},
        ],
        "pending_orders": [],
        "evaluations": {}, "strategy_evaluations": {},
    }


def test_run_resume_appends_only_delta_and_updates_end_date(
        db_session, monkeypatch, tmp_path):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    _patch_run_env(monkeypatch, tmp_path, _engine_result())
    out = br.run_resume(db_session, rec.id, _T3)
    assert out["status"] == "completed"
    assert out["resume_mode"] == "bounded_replay"
    assert out["appended_snapshots"] == 1
    assert out["appended_trades"] == 1
    snaps = (db_session.query(BacktestDailySnapshot)
             .filter_by(backtest_record_id=rec.id, target_type="portfolio")
             .order_by(BacktestDailySnapshot.snap_date).all())
    assert [s.snap_date for s in snaps] == [_T0, _T1, _T2, _T3]
    assert Decimal(snaps[0].total_value) == Decimal("1000000")
    assert Decimal(snaps[-1].total_value) == Decimal("995000")
    assert db_session.query(BacktestTrade).filter_by(backtest_record_id=rec.id).count() == 3
    assert db_session.query(BacktestDecisionEvent).filter_by(
        backtest_record_id=rec.id, message="新增段").count() == 1
    assert db_session.query(BacktestDecisionEvent).filter_by(
        backtest_record_id=rec.id, message="回放段").count() == 0
    # _persist_result 不得在续跑时重复插入评估行（全期评估由 recompute_evaluation 重算）
    assert db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rec.id).count() == 0
    rec = db_session.get(BacktestRecord, rec.id)
    assert rec.end_date == _T3 and rec.status == "completed"
    assert json.loads(rec.params_snapshot)["resume"]["to_end_date"] == _T3.isoformat()


def test_run_resume_failure_leaves_original_record_untouched(
        db_session, monkeypatch, tmp_path):
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    _patch_run_env(monkeypatch, tmp_path, _engine_result(), fail_engine=True)
    with pytest.raises(RuntimeError):
        br.run_resume(db_session, rec.id, _T3)
    rec = db_session.get(BacktestRecord, rec.id)
    assert rec.status == "completed" and rec.end_date == _T2
    assert db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=rec.id, target_type="portfolio").count() == 3
    assert db_session.query(BacktestTrade).filter_by(backtest_record_id=rec.id).count() == 2


def test_list_records_exposes_subrecord_null_fields(db_session):
    """续跑按钮门控依赖的字段必须由列表接口显式输出，避免前端 undefined === null 失配。"""
    from core.services import backtest_service as bts
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    rows = bts.list_records(db_session)
    row = next(r for r in rows if r["id"] == rec.id)
    assert "walk_forward_run_id" in row and row["walk_forward_run_id"] is None
    assert "param_perturb_run_id" in row and row["param_perturb_run_id"] is None
    assert "run_group_id" in row and row["run_group_id"] is None


def test_resume_api_endpoints(db_session, monkeypatch):
    from fastapi.testclient import TestClient
    from core.api import backtest as api_bt
    from core.main import app
    ps, st = _make_ps(db_session)
    rec = _make_record(db_session, ps, st)
    app.dependency_overrides[api_bt.get_db] = lambda: db_session
    monkeypatch.setattr(api_bt, "_try_acquire_slot", lambda: True)
    monkeypatch.setattr(api_bt, "_release_slot", lambda: None)
    monkeypatch.setattr(api_bt, "_run_p2", lambda fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(br, "run_resume", lambda *a, **kw: {
        "status": "completed", "record_id": rec.id, "end_date": "2026-01-08"})
    try:
        c = TestClient(app)
        pre = c.get("/api/backtest/records/901/resume/precheck")
        assert pre.status_code == 200 and pre.json()["data"]["ok"] is True
        bad = c.post("/api/backtest/records/901/resume", json={"end_date": "2026-01-06"})
        assert bad.json()["code"] == 409
        good = c.post("/api/backtest/records/901/resume", json={"end_date": "2026-01-08"})
        assert good.status_code == 200 and good.json()["data"]["end_date"] == "2026-01-08"
    finally:
        app.dependency_overrides.clear()


def test_resume_progress_api_and_stage_updates(db_session):
    """续跑进度：阶段打点/引擎百分比可查询；异常兜底不覆盖 completed。"""
    from fastapi.testclient import TestClient
    from core.api import backtest as api_bt
    from core.main import app
    rid = 990123
    br._progress_start(rid, mode="bounded_replay", cutoff=date(2026, 12, 25),
                       engine_start=date(2026, 9, 24), new_end=date(2026, 12, 31))
    br._progress_update(rid, stage="engine", stage_status="running", percent=42)
    app.dependency_overrides[api_bt.get_db] = lambda: db_session
    try:
        c = TestClient(app)
        r = c.get(f"/api/backtest/records/{rid}/resume/progress")
        assert r.status_code == 200
        p = r.json()["data"]
        assert p["status"] == "running" and p["mode"] == "bounded_replay"
        assert len(p["stages"]) == 6
        eng = next(s for s in p["stages"] if s["key"] == "engine")
        assert eng["status"] == "running" and eng["percent"] == 42
        assert isinstance(eng["elapsed_seconds"], (int, float))
        assert "_t0" not in p and "_t_start" not in eng
        br._progress_finalize_abnormal(rid)
        assert br.get_resume_progress(rid)["status"] == "failed"
        br._progress_update(rid, status="completed")
        br._progress_finalize_abnormal(rid)
        assert br.get_resume_progress(rid)["status"] == "completed"
    finally:
        app.dependency_overrides.clear()
        with br._RESUME_PROGRESS_LOCK:
            br._RESUME_PROGRESS.pop(rid, None)
