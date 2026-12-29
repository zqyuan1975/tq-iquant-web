"""backtest_service 独立单测（P1 #9 阶段 4）。

直接 `from core.services.backtest_service import ...`（不经 core.api.backtest re-export），
验证 service 层脱离 HTTP 入口仍可独立工作。覆盖：

- run_backtest 主链路：record 状态流转 running→completed，结果持久化，返回计数
- run_backtest 空行情保护：标 failed（非静默 completed），返回零计数，不抛
- run_backtest 异常路径：标 failed + re-raise
- get_record_detail：不存在返回 None
- delete_record：不存在返回 False；存在返回 True 且子表清空

monkeypatch 目标统一是 backtest_service 模块（与阶段 3 后集成测试一致），
不依赖 HTTP TestClient，不依赖真实 TQ/TDX。
"""

import json
from datetime import datetime, date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import polars as pl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, StockPool, StockPoolStock, StockPoolMembership, Formula, FormulaSignal,
    PortfolioStrategy, Strategy, BacktestRecord,
    BacktestTrade, BacktestDailySnapshot, BacktestEvaluation,
    BacktestDecisionEvent,
    BacktestCrisisAlpha,
    BacktestMarketRegimeAnalysis,
    BacktestPersistenceAnalysis,
)
from core.models.selection import SelectionScheme, SelectionPoolInterval
from core.services import backtest_service as svc
from core.tq.utils import TDXConnectionError, TDXLockTimeout


@pytest.fixture
def db_session():
    """内存 SQLite + StaticPool（单连接共享，保证同一内存库跨 session 可见）。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    yield db
    db.close()


def _seed(db) -> tuple:
    """建最小依赖链：StockPool(+成分) → Formula → FormulaSignal →
    PortfolioStrategy → Strategy。与集成测试 _seed 同构。"""
    pool = StockPool(code="TEST", name="test_pool")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ", stock_name="平安银行"))
    formula = Formula(name="open_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    sig = FormulaSignal(
        formula_id=formula.id, signal_name="open_sig",
        signal_type="OPEN", trigger_value=1,
    )
    db.add(sig)
    db.flush()
    ps = PortfolioStrategy(
        name="test_portfolio", stock_pool_id=pool.id,
        # 显式指定，避免依赖模型默认值变化（本文件 fixture 的假指数数据按 000300.SH 准备）
        benchmark_index="000300.SH",
        initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(ps)
    db.flush()
    strat = Strategy(
        portfolio_id=ps.id, name="s1", formula_id=formula.id,
        period="1d", role="master",
        capital_ratio=Decimal("0.6"), max_positions=5,
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    db.add(strat)
    db.commit()
    return ps, strat.id


def _mock_klines():
    stock = "000001.SZ"
    df = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30), datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10.2"), Decimal("9.0")],
        "High": [Decimal("10.3"), Decimal("10.5"), Decimal("9.2")],
        "Low": [Decimal("9.9"), Decimal("8.9"), Decimal("8.8")],
        "Close": [Decimal("10.2"), Decimal("9.0"), Decimal("9.1")],
        # 流动性约束 2026-12-22 起组合级默认开启（5%）：成交量必须给到真实量级，
        # 否则 1000 股的 5% 会被整手取整为 0 股、所有买入被缩掉（与闸门语义无关）。
        "Volume": [5_000_000, 5_000_000, 5_000_000],
    })
    return {stock: {"1d": df}}


class _Req:
    """轻量请求替身——service.run_backtest 只读相关字段（含 run 级可选开关）。"""

    def __init__(self, name="svc_test", start=date(2026, 7, 29), end=date(2026, 7, 31),
                 dividend_mode="front", fee_reserve_enabled=False,
                 adaptive_slippage_enabled=None, slippage_impact_coef=None,
                 volume_limit_enabled=None, volume_limit_ratio=None,
                 bond_t0_enabled=False, bond_lot_enabled=False,
                 daily_close_peak_enabled=False, liquidity_caliber=None,
                 slippage_caliber=None, max_order_amount=None,
                 execution_profile=None, limit_fill_enabled=False,
                 is_oos_gate_enabled=False, oos_gate_min_ratio=0.5,
                 exit_mode="live", time_stop_bars=None):
        self.name = name
        self.start_date = start
        self.end_date = end
        self.dividend_mode = dividend_mode
        self.fee_reserve_enabled = fee_reserve_enabled
        self.adaptive_slippage_enabled = adaptive_slippage_enabled
        self.slippage_impact_coef = slippage_impact_coef
        self.volume_limit_enabled = volume_limit_enabled
        self.volume_limit_ratio = volume_limit_ratio
        self.bond_t0_enabled = bond_t0_enabled
        self.bond_lot_enabled = bond_lot_enabled
        self.daily_close_peak_enabled = daily_close_peak_enabled
        self.liquidity_caliber = liquidity_caliber
        self.slippage_caliber = slippage_caliber
        self.max_order_amount = max_order_amount
        self.execution_profile = execution_profile
        self.limit_fill_enabled = limit_fill_enabled
        self.is_oos_gate_enabled = is_oos_gate_enabled
        self.oos_gate_min_ratio = oos_gate_min_ratio
        self.exit_mode = exit_mode
        self.time_stop_bars = time_stop_bars


def _req(**kw):
    """_Req 工厂（调用处 _req(name=...) 更轻量）。"""
    return _Req(**kw)


# ---------------------------------------------------------------------------
# run_backtest 主链路
# ---------------------------------------------------------------------------
def test_run_backtest_happy_path_marks_completed_and_persists(db_session, monkeypatch):
    """主链路：record running→completed；trades/snapshots/evaluations 落库；
    返回 {record_id, trades_count, snapshots_count, evaluations}。"""
    ps, strat_id = _seed(db_session)

    # patch 数据获取层（避开真实 TQ/TDX）
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    # patch 引擎：返回受控 result（避免构造真实 Trade 对象）
    trade = SimpleNamespace(
        strategy_id=strat_id, signal_name="open_sig",
        signal_type=SimpleNamespace(value="OPEN"), stock_code="000001.SZ",
        trade_type=SimpleNamespace(value="buy"), price=Decimal("10"),
        quantity=100, amount=Decimal("1000"), commission=Decimal("5"),
        stamp_duty=Decimal("0"), transfer_fee=Decimal("0"), trade_time=datetime(2026, 7, 30),
    )
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0")},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100995"),
         "cash": Decimal("99995"), "market_value": Decimal("1000")},
    ]
    fake_result = {
        "trades": [trade],
        "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.00995")},
        "strategy_snapshots": {},
        "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)

    result = svc.run_backtest(db_session, ps, _req())

    # 返回契约
    assert result["record_id"] > 0
    assert result["trades_count"] == 1
    assert result["snapshots_count"] == 2
    assert result["evaluations"]["total_return"] == Decimal("0.00995")

    # record 状态
    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "completed"
    assert rec.completed_at is not None

    # 持久化：1 trade + 2 snapshot(portfolio) + 1 evaluation(portfolio)
    assert db_session.query(BacktestTrade).filter_by(
        backtest_record_id=rec.id).count() == 1
    assert db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=rec.id, target_type="portfolio").count() == 2
    assert db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rec.id, target_type="portfolio").count() == 1


def test_run_backtest_max_order_amount_override_is_run_scoped(db_session, monkeypatch):
    """run 级单笔上限覆盖：只改本轮内存装配值，不落 strategies 表。

    覆盖值写入 params_snapshot（可复现），但组合/策略配置保持原值；
    不传覆盖时 ctx 保持 None（旧行为）。
    """
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    fake_result = {"trades": [], "snapshots": [], "evaluations": {},
                   "strategy_snapshots": {}, "strategy_evaluations": {}}
    captured = {}

    def _fake_run(self, portfolio, **kw):
        captured["portfolio"] = portfolio
        return fake_result

    monkeypatch.setattr(svc.BacktestEngine, "run", _fake_run)

    # 默认路径：不传覆盖 → ctx 保持 None
    svc.run_backtest(db_session, ps, _req(name="moa_default"))
    assert captured["portfolio"].strategies[0].max_order_amount is None

    # 传覆盖 → 本轮 ctx 生效，但策略表不变
    result = svc.run_backtest(db_session, ps, _req(name="moa_override", max_order_amount=600000))
    assert captured["portfolio"].strategies[0].max_order_amount == Decimal("600000")
    db_session.expire_all()
    assert db_session.get(Strategy, strat_id).max_order_amount is None
    rec = db_session.get(BacktestRecord, result["record_id"])
    snapshot = json.loads(rec.params_snapshot)
    assert snapshot["strategies"][0]["max_order_amount"] == "600000.0"


def test_run_backtest_persists_positions_json(db_session, monkeypatch):
    """新回测：快照 positions 明细落 positions_json；空仓日落 "[]" 而非 NULL。"""
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, s, e, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, k, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0"),
         "positions": []},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100000"),
         "cash": Decimal("90000"), "market_value": Decimal("10000"),
         "positions": [{
             "stock_code": "000001.SZ", "quantity": 1000, "sellable_quantity": 1000,
             "market_value": "10000.0", "cost_value": "10000.0",
         }]},
    ]
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0")},
        "strategy_snapshots": {}, "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    result = svc.run_backtest(db_session, ps, _req())

    rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=result["record_id"], target_type="portfolio",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert rows[0].positions_json == "[]"  # 空仓日是有效负载
    payload = json.loads(rows[1].positions_json)
    assert payload[0]["stock_code"] == "000001.SZ"
    assert payload[0]["quantity"] == 1000
    assert payload[0]["sellable_quantity"] == 1000


def test_run_backtest_persists_daily_dedup_last_bar(db_session, monkeypatch):
    """存储口径：引擎快照为 bar 级（30m 每天多行），落库每日只存最后一根 bar（日收盘），
    与 Evaluator._daily_rows / build_return_buckets 口径一致；snapshots_count 返回日级行数。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, s, e, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, k, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    # 组合层：7-29 两根 bar、7-30 一根；策略层同理
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0"), "positions": []},
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100500"),
         "cash": Decimal("99500"), "market_value": Decimal("1000"), "positions": []},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("101000"),
         "cash": Decimal("100000"), "market_value": Decimal("1000"), "positions": []},
    ]
    strategy_snapshots = {
        strat_id: [
            {"snap_date": date(2026, 7, 29), "total_value": Decimal("50000"),
             "cash": Decimal("50000"), "market_value": Decimal("0"), "positions": []},
            {"snap_date": date(2026, 7, 29), "total_value": Decimal("50100"),
             "cash": Decimal("49800"), "market_value": Decimal("300"), "positions": []},
            {"snap_date": date(2026, 7, 30), "total_value": Decimal("50200"),
             "cash": Decimal("49900"), "market_value": Decimal("300"), "positions": []},
        ]
    }
    fake_result = {
        "trades": [],
        "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.01")},
        "strategy_snapshots": strategy_snapshots,
        "strategy_evaluations": {strat_id: {"total_return": Decimal("0.004")}},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    result = svc.run_backtest(db_session, ps, _req())

    # 组合层落库按日去重：2 行，同日取最后一根 bar（日收盘）
    p_rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=result["record_id"], target_type="portfolio",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert len(p_rows) == 2
    assert p_rows[0].snap_date == date(2026, 7, 29)
    assert p_rows[0].total_value == Decimal("100500")
    assert p_rows[1].total_value == Decimal("101000")

    # 策略层同样按日去重
    s_rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=result["record_id"], target_type="strategy",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert len(s_rows) == 2
    assert s_rows[0].total_value == Decimal("50100")
    assert s_rows[1].total_value == Decimal("50200")

    # snapshots_count 返回日级行数（组合层）
    assert result["snapshots_count"] == 2


def test_run_backtest_backfills_daily_and_cumulative_return(db_session, monkeypatch):
    """快照收益字段回填：引擎快照字典无 daily_return/cumulative_return 键，
    落库前按 total_value 差分补齐（首日 0/0，dr=(v-prev)/prev，cum=v/base-1），
    组合层与策略层一致。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, s, e, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, k, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0"), "positions": []},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("101000"),
         "cash": Decimal("100000"), "market_value": Decimal("1000"), "positions": []},
        {"snap_date": date(2026, 7, 31), "total_value": Decimal("99000"),
         "cash": Decimal("98000"), "market_value": Decimal("1000"), "positions": []},
    ]
    strategy_snapshots = {
        strat_id: [
            {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
             "cash": Decimal("100000"), "market_value": Decimal("0"), "positions": []},
            {"snap_date": date(2026, 7, 30), "total_value": Decimal("100500"),
             "cash": Decimal("100200"), "market_value": Decimal("300"), "positions": []},
        ]
    }
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("-0.01")},
        "strategy_snapshots": strategy_snapshots,
        "strategy_evaluations": {strat_id: {"total_return": Decimal("0.01")}},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    result = svc.run_backtest(db_session, ps, _req())

    p_rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=result["record_id"], target_type="portfolio",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert len(p_rows) == 3
    # 首日 0/0
    assert float(p_rows[0].daily_return) == 0.0
    assert float(p_rows[0].cumulative_return) == 0.0
    # 次日：dr=(101000-100000)/100000=0.01；cum=0.01
    assert abs(float(p_rows[1].daily_return) - 0.01) < 1e-6
    assert abs(float(p_rows[1].cumulative_return) - 0.01) < 1e-6
    # 第三日：dr=(99000-101000)/101000≈-0.019802；cum=99000/100000-1=-0.01
    assert abs(float(p_rows[2].daily_return) - (-2000 / 101000)) < 1e-6
    assert abs(float(p_rows[2].cumulative_return) - (-0.01)) < 1e-6

    s_rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=result["record_id"], target_type="strategy",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert len(s_rows) == 2
    assert float(s_rows[0].daily_return) == 0.0
    assert float(s_rows[0].cumulative_return) == 0.0
    assert abs(float(s_rows[1].daily_return) - 0.005) < 1e-6
    assert abs(float(s_rows[1].cumulative_return) - 0.005) < 1e-6


def test_run_backtest_empty_klines_marks_failed_not_completed(db_session, monkeypatch):
    """空行情保护：TQ 拉不到 K 线 → 标 failed 并写明原因，返回零计数，不抛异常。"""
    ps, _ = _seed(db_session)

    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    result = svc.run_backtest(db_session, ps, _req(name="empty"))

    assert result["trades_count"] == 0
    assert result["snapshots_count"] == 0
    assert result["evaluations"] == {}

    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "failed"
    assert rec.error_message is not None and rec.error_message != ""
    assert "未取到任何行情数据" in rec.error_message


def test_run_backtest_incomplete_data_marks_failed(db_session, monkeypatch):
    """数据完整性闸：落盘/请求 < 90% → failed（不得以 completed 落库产半截结论）。

    2026-12-25 回测#2 实证：请求 1929 只、落盘仅 9 只（分片被按时间轴合并），
    旧实现仍 completed 落库，收益曲线被当成可用对比结论。这里按同一场景复现。
    """
    ps, _ = _seed(db_session)
    pool_id = ps.stock_pool_id
    codes = ["688%03d.SH" % i for i in range(1929)]
    for code in codes[1:]:        # 首只已由 _seed 建好
        db_session.add(StockPoolStock(
            pool_id=pool_id, stock_code=code, stock_name=code))
    db_session.commit()

    def _fake_klines(ps, start, end, db=None, dividend_mode="front", **kw):
        # 只剩排序末尾 9 只（事故的实际落盘形态）
        return {code: {"1d": pl.DataFrame()} for code in codes[-9:]}

    monkeypatch.setattr(svc, "build_klines", _fake_klines)
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    result = svc.run_backtest(db_session, ps, _req(name="incomplete"))

    assert result["trades_count"] == 0
    assert result["snapshots_count"] == 0
    assert result["evaluations"] == {}
    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "failed"
    msg = rec.error_message or ""
    assert "行情数据不完整（请求 1929 只，落盘 9 只），请勿用于对比" in msg
    assert "000001.SZ" in msg          # 缺失样例（排序首只缺失）


def test_run_backtest_exception_marks_failed_and_reraises(db_session, monkeypatch):
    """异常路径：build_klines 抛错 → record 标 failed 落库 + 异常 re-raise
    （路由层全局处理器兜底，与原 _run_backtest_locked 行为一致）。"""
    ps, _ = _seed(db_session)

    def _boom(ps, start, end, db=None, dividend_mode="front", **kw):
        raise RuntimeError("polars panic: str cannot be int")

    monkeypatch.setattr(svc, "build_klines", _boom)
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)

    with pytest.raises(RuntimeError, match="polars panic"):
        svc.run_backtest(db_session, ps, _req(name="boom"))

    # record 已建（running 入库后抛错），异常块标 failed 并落库
    rec = db_session.query(BacktestRecord).order_by(
        BacktestRecord.id.desc()).first()
    assert rec is not None
    assert rec.status == "failed"
    assert "polars panic" in (rec.error_message or "")


@pytest.mark.parametrize("exc,expect_kw", [
    (TDXConnectionError("连接通达信失败，请确认通达信已启动并登录"),
     "通达信"),
    (TDXLockTimeout("等待 TQ 通道超时"), "通道"),
])
def test_run_backtest_tdx_connection_failed_message(db_session, monkeypatch,
                                                     exc, expect_kw):
    """通道类异常 → failed 文案点明「通达信通道不可用/正在重启，非股票池或日期问题」。

    2026-12-13 实证：通达信重启窗口取数失败被误译成「未取到任何行情数据，
    请检查日期区间与股票池成分」，把用户误导去查股票池。这里要求文案明确指向通道。
    """
    ps, _ = _seed(db_session)

    def _boom(ps, start, end, db=None, dividend_mode="front", **kw):
        raise exc

    monkeypatch.setattr(svc, "build_klines", _boom)
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})

    with pytest.raises(type(exc)):
        svc.run_backtest(db_session, ps, _req(name="conn_err"))

    rec = db_session.query(BacktestRecord).order_by(
        BacktestRecord.id.desc()).first()
    assert rec is not None
    assert rec.status == "failed"
    msg = rec.error_message or ""
    assert expect_kw in msg
    # 关键：不能再把通道故障误译成让用户去查股票池/日期
    assert "请检查日期区间与股票池成分" not in msg
    assert "非股票池" in msg or "非日期" in msg or "不是股票池" in msg


# ---------------------------------------------------------------------------
# 查询：get_record_detail
# ---------------------------------------------------------------------------
def test_get_record_detail_returns_none_when_missing(db_session):
    assert svc.get_record_detail(db_session, 99999) is None


def test_get_record_detail_returns_full_payload(db_session, monkeypatch):
    """完整详情：record + snapshots + trades + evaluations + 策略层四件套齐全。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    trade = SimpleNamespace(
        strategy_id=strat_id, signal_name="open_sig",
        signal_type=SimpleNamespace(value="OPEN"), stock_code="000001.SZ",
        trade_type=SimpleNamespace(value="buy"), price=Decimal("10"),
        quantity=100, amount=Decimal("1000"), commission=Decimal("5"),
        stamp_duty=Decimal("0"), transfer_fee=Decimal("0"), trade_time=datetime(2026, 7, 30),
    )
    fake_result = {
        "trades": [trade],
        "snapshots": [{"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
                       "cash": Decimal("100000"), "market_value": Decimal("0")}],
        "evaluations": {"total_return": Decimal("0.01")},
        "strategy_snapshots": {},
        "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    result = svc.run_backtest(db_session, ps, _req())

    detail = svc.get_record_detail(db_session, result["record_id"])
    assert detail is not None
    assert detail["record"]["id"] == result["record_id"]
    assert detail["record"]["status"] == "completed"
    assert len(detail["snapshots"]) == 1
    assert len(detail["trades"]) == 1
    # 带策略名（trades 经 _serialize_trade_with_name）
    assert detail["trades"][0]["strategy_name"] == "s1"
    assert detail["evaluations"]["total_return"] == 0.01  # _f 转 float
    assert detail["strategy_evaluations"] == []
    assert detail["strategy_snapshots"] == []


# ---------------------------------------------------------------------------
# 查询：delete_record
# ---------------------------------------------------------------------------
def test_delete_record_returns_false_when_missing(db_session):
    ok_flag, msg = svc.delete_record(db_session, 99999)
    assert ok_flag is False
    assert msg is not None and "不存在" in msg


def test_delete_record_removes_record_and_children(db_session, monkeypatch):
    """存在返回 True；record + trades/snapshots/evaluations 全清。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    trade = SimpleNamespace(
        strategy_id=strat_id, signal_name="open_sig",
        signal_type=SimpleNamespace(value="OPEN"), stock_code="000001.SZ",
        trade_type=SimpleNamespace(value="buy"), price=Decimal("10"),
        quantity=100, amount=Decimal("1000"), commission=Decimal("5"),
        stamp_duty=Decimal("0"), transfer_fee=Decimal("0"), trade_time=datetime(2026, 7, 30),
    )
    fake_result = {
        "trades": [trade],
        "snapshots": [{"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
                       "cash": Decimal("100000"), "market_value": Decimal("0")}],
        "evaluations": {"total_return": Decimal("0.01")},
        "strategy_snapshots": {},
        "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    result = svc.run_backtest(db_session, ps, _req())
    rid = result["record_id"]

    # 删除前子表有数据
    assert db_session.query(BacktestTrade).filter_by(backtest_record_id=rid).count() == 1
    ok_flag, msg = svc.delete_record(db_session, rid)
    assert ok_flag is True
    assert msg is None

    # 删除后 record + 子表全空
    assert db_session.get(BacktestRecord, rid) is None
    assert db_session.query(BacktestTrade).filter_by(backtest_record_id=rid).count() == 0
    assert db_session.query(BacktestDailySnapshot).filter_by(backtest_record_id=rid).count() == 0
    assert db_session.query(BacktestEvaluation).filter_by(backtest_record_id=rid).count() == 0


# ---------------------------------------------------------------------------
# 决策闸门事件：持久化 + 详情聚合 + 级联删除
# ---------------------------------------------------------------------------
def _fake_decisions(strat_id):
    """result["decisions"] 形态：engine.run 产出的 to_dict() 列表。"""
    base = {"portfolio_id": 1, "strategy_id": strat_id}
    return [
        {**base, "gate": "stop_loss", "layer": "strategy_risk", "action": "trigger",
         "stock_code": "000001.SZ", "bar_time": datetime(2026, 7, 30),
         "param_name": "stop_loss_ratio", "param_value": 0.05, "actual_value": 0.06,
         "requested_qty": None, "final_qty": None, "message": "止损触发"},
        {**base, "gate": "stop_loss", "layer": "strategy_risk", "action": "trigger",
         "stock_code": "000002.SZ", "bar_time": datetime(2026, 7, 31),
         "param_name": "stop_loss_ratio", "param_value": 0.05, "actual_value": 0.07,
         "requested_qty": None, "final_qty": None, "message": "止损触发"},
        {**base, "gate": "insufficient_funds", "layer": "capital_gate", "action": "reject",
         "stock_code": "000003.SZ", "bar_time": datetime(2026, 7, 30),
         "param_name": "cash", "param_value": None, "actual_value": 500.0,
         "requested_qty": 1000, "final_qty": 0, "message": "资金不足拒单"},
    ]


def test_decisions_persisted_and_detail_returns_summary(db_session, monkeypatch):
    """result["decisions"] 逐行落 backtest_decision_events；详情带聚合统计 + 明细。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    fake_result = {
        "trades": [], "snapshots": [], "evaluations": {},
        "strategy_snapshots": {}, "strategy_evaluations": {},
        "decisions": _fake_decisions(strat_id),
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    rid = svc.run_backtest(db_session, ps, _req())["record_id"]

    # 落库 3 行
    assert db_session.query(BacktestDecisionEvent).filter_by(
        backtest_record_id=rid).count() == 3

    detail = svc.get_record_detail(db_session, rid)
    # 聚合：stop_loss×2 + insufficient_funds×1，按 count 降序
    summary = detail["decision_summary"]
    assert len(summary) == 2
    assert summary[0]["gate"] == "stop_loss" and summary[0]["count"] == 2
    assert summary[0]["stock_count"] == 2  # 000001/000002 两只
    assert summary[0]["param_name"] == "stop_loss_ratio"
    assert summary[0]["param_value"] == 0.05
    assert summary[1]["gate"] == "insufficient_funds" and summary[1]["count"] == 1
    assert summary[1]["requested_qty_sum"] == 1000
    assert summary[1]["final_qty_sum"] == 0
    # 时间范围（ISO 字符串）
    assert summary[0]["first_bar_time"].startswith("2026-07-30")
    assert summary[0]["last_bar_time"].startswith("2026-07-31")
    # 原始明细：按 bar_time 排序，字段齐全
    decisions = detail["decisions"]
    assert len(decisions) == 3
    assert decisions[0]["bar_time"].startswith("2026-07-30")
    assert {d["gate"] for d in decisions} == {"stop_loss", "insufficient_funds"}
    assert decisions[0]["message"]  # 人读原因透传
    # C9 年度归因：全部事件在 2026 年 → 单年聚合
    yearly = detail["decision_yearly"]
    assert [y["year"] for y in yearly] == ["2026"]
    assert yearly[0]["total"] == 3
    assert yearly[0]["stop_loss_triggers"] == 2
    assert yearly[0]["risk_triggers"] == 2
    assert yearly[0]["max_positions_full_blocks"] == 0
    assert yearly[0]["by_gate"]["insufficient_funds"]["reject"] == 1


def test_delete_record_cascades_decisions(db_session, monkeypatch):
    """删除回测记录时 decision 事件一并清空。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    fake_result = {
        "trades": [], "snapshots": [], "evaluations": {},
        "strategy_snapshots": {}, "strategy_evaluations": {},
        "decisions": _fake_decisions(strat_id),
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    rid = svc.run_backtest(db_session, ps, _req())["record_id"]
    assert db_session.query(BacktestDecisionEvent).filter_by(
        backtest_record_id=rid).count() == 3

    ok_flag, msg = svc.delete_record(db_session, rid)
    assert ok_flag is True
    assert msg is None
    assert db_session.query(BacktestDecisionEvent).filter_by(
        backtest_record_id=rid).count() == 0


# ---------------------------------------------------------------------------
# #4: delete_record 运行中守卫 — 防止并发删除运行中的回测引发 FK 500 / 数据竞争。
# 对照 live_service.delete_session 返回 (ok, msg) 风格，运行中拒绝并返回说明。
# ---------------------------------------------------------------------------
def test_delete_record_rejects_running(db_session):
    """status=running 的回测记录拒绝删除，返回 (False, '...运行中...')；
    记录与子表保持不变。回测同步内联执行，进程内运行中即代表并发删除。"""
    ps, _ = _seed(db_session)
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="running_one",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="running",
    )
    db_session.add(rec)
    db_session.commit()
    rid = rec.id

    ok_flag, msg = svc.delete_record(db_session, rid)
    assert ok_flag is False
    assert msg is not None and "运行中" in msg

    # 记录仍在，状态不变
    still = db_session.get(BacktestRecord, rid)
    assert still is not None
    assert still.status == "running"


# ---------------------------------------------------------------------------
# #5: recover_stale_running_backtests — 应用启动时清理僵尸 running 记录。
# 进程崩溃/重启后 DB 残留 status=running 的记录，前端会永久显示"运行中"。
# 启动时统一标记 failed 并附说明，让用户能识别并重新发起。
# ---------------------------------------------------------------------------
def test_recover_stale_running_backtests_marks_failed(db_session):
    """残留 running 全部标记 failed + error_message 附说明；已完成的记录不动；
    返回受影响记录数。"""
    ps, _ = _seed(db_session)
    r1 = BacktestRecord(
        portfolio_strategy_id=ps.id, name="crashed1",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="running",
    )
    r2 = BacktestRecord(
        portfolio_strategy_id=ps.id, name="completed_ok",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="completed",
    )
    r3 = BacktestRecord(
        portfolio_strategy_id=ps.id, name="crashed2",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="running",
    )
    db_session.add_all([r1, r2, r3])
    db_session.commit()

    count = svc.recover_stale_running_backtests(db_session)
    assert count == 2

    assert db_session.get(BacktestRecord, r1.id).status == "failed"
    assert db_session.get(BacktestRecord, r1.id).error_message  # 含说明
    assert db_session.get(BacktestRecord, r3.id).status == "failed"
    # 已完成的不动
    assert db_session.get(BacktestRecord, r2.id).status == "completed"


def test_recover_stale_running_backtests_noop_when_clean(db_session):
    """无残留 running 时返回 0，不写库。"""
    ps, _ = _seed(db_session)
    db_session.add(BacktestRecord(
        portfolio_strategy_id=ps.id, name="ok",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="completed",
    ))
    db_session.commit()
    assert svc.recover_stale_running_backtests(db_session) == 0


def test_recover_stale_running_batch_runs_marks_failed(db_session):
    """#5 扩展：walk_forward_runs / param_perturb_runs 残留 running 标 failed +
    error_message 附说明；completed 不动；返回受影响记录数；干净时返回 0。"""
    from core.models import WalkForwardRun, ParamPerturbRun
    ps, _ = _seed(db_session)
    wf = WalkForwardRun(
        portfolio_strategy_id=ps.id, name="wf_crashed",
        start_date=date(2020, 1, 1), end_date=date(2023, 1, 1),
        train_years=1, test_years=1, oos_gate_min_ratio=Decimal("0.5"),
        status="running",
    )
    pp = ParamPerturbRun(
        portfolio_strategy_id=ps.id, name="pp_crashed",
        start_date=date(2020, 1, 1), end_date=date(2023, 1, 1),
        perturb_pct=Decimal("0.1"), status="running",
    )
    pp_ok = ParamPerturbRun(
        portfolio_strategy_id=ps.id, name="pp_ok",
        start_date=date(2020, 1, 1), end_date=date(2023, 1, 1),
        perturb_pct=Decimal("0.1"), status="completed",
    )
    db_session.add_all([wf, pp, pp_ok])
    db_session.commit()

    count = svc.recover_stale_running_batch_runs(db_session)
    assert count == 2
    assert db_session.get(WalkForwardRun, wf.id).status == "failed"
    assert db_session.get(WalkForwardRun, wf.id).error_message
    assert db_session.get(ParamPerturbRun, pp.id).status == "failed"
    assert db_session.get(ParamPerturbRun, pp_ok.id).status == "completed"
    # 干净时 noop
    assert svc.recover_stale_running_batch_runs(db_session) == 0


def test_list_records_returns_newest_first(db_session, monkeypatch):
    """list_records：序列化字段齐全；按 created_at 倒序（同秒插入时
    created_at 相等，故断言非递增而非严格递减——避免对亚秒分辨率过约束）。"""
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    svc.run_backtest(db_session, ps, _req(name="r1"))
    svc.run_backtest(db_session, ps, _req(name="r2"))

    recs = svc.list_records(db_session)
    assert len(recs) == 2
    # 序列化字段齐全
    for r in recs:
        assert {"id", "portfolio_strategy_id", "name", "status",
                "start_date", "end_date", "created_at"} <= set(r.keys())
    # 按 created_at 倒序（非递增）；两条 name 都在
    assert recs[0]["created_at"] >= recs[1]["created_at"]
    names = {r["name"] for r in recs}
    assert names == {"r1", "r2"}


class TestReturnBucketsInDetail:
    """get_record_detail 返回 returns_buckets 字段。"""

    def test_detail_includes_returns_buckets(self, db_session):
        """构造最小快照记录，验证 detail 响应含 returns_buckets。"""
        from datetime import date as D

        # _seed 返回 (ps, strat.id)，需显式创建 BacktestRecord
        ps, strat_id = _seed(db_session)
        rec = BacktestRecord(
            portfolio_strategy_id=ps.id, name="rb_test",
            start_date=D(2024, 1, 15), end_date=D(2024, 1, 16),
            status="completed",
        )
        db_session.add(rec)
        db_session.flush()
        rec_id = rec.id

        # 插入 2 天组合快照（target_id=组合 id，与持久化口径一致）
        db_session.add_all([
            BacktestDailySnapshot(
                backtest_record_id=rec_id, target_type="portfolio",
                target_id=ps.id,
                snap_date=D(2024, 1, 15), total_value="100.00",
                cash="100.00", market_value="0.00",
            ),
            BacktestDailySnapshot(
                backtest_record_id=rec_id, target_type="portfolio",
                target_id=ps.id,
                snap_date=D(2024, 1, 16), total_value="101.00",
                cash="101.00", market_value="0.00",
            ),
        ])
        db_session.commit()

        result = svc.get_record_detail(db_session, rec_id)
        assert "returns_buckets" in result
        rb = result["returns_buckets"]
        assert "monthly_matrix" in rb
        assert "yearly" in rb
        assert len(rb["yearly"]) >= 1
        yr = rb["yearly"][0]
        assert yr["year"] == 2024
        assert len(yr["daily_returns"]) >= 1


# ---------------------------------------------------------------------------
# build_benchmark_data：自定义基准代码
# ---------------------------------------------------------------------------
def test_build_benchmark_data_uses_custom_benchmark_index(monkeypatch):
    """ps.benchmark_index 为自定义代码时，用该代码（而非默认 000300.SH）拉指数日线，
    返回 {日期: 收盘价 Decimal}。防止回退为硬编码默认基准。"""
    import pandas as pd

    captured = {}

    class _FakeTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="front", count=100):
            captured["stocks"] = stocks
            captured["periods"] = periods
            captured["start"] = start
            captured["end"] = end
            close = pd.DataFrame(
                {"000905.SH": [6000.0, 6060.0, 6030.0]},
                index=pd.to_datetime(["2026-07-29", "2026-07-30", "2026-07-31"]),
            )
            return {"1d": {"Close": close}}

    monkeypatch.setattr(svc, "TQData", lambda: _FakeTQ())
    ps = SimpleNamespace(benchmark_index="000905.SH")

    result = svc.build_benchmark_data(ps, date(2026, 7, 29), date(2026, 7, 31))

    assert captured["stocks"] == ["000905.SH"]
    assert captured["periods"] == ["1d"]
    assert captured["start"] == "20260729"
    assert captured["end"] == "20260731"
    assert result == {
        date(2026, 7, 29): Decimal("6000.0"),
        date(2026, 7, 30): Decimal("6060.0"),
        date(2026, 7, 31): Decimal("6030.0"),
    }


_CA_WEEKS_B = [-0.10, -0.10, -0.10, -0.10, 0.05, 0.05, 0.05, 0.05, -0.04, 0.04, -0.08, 0.02]
_CA_WEEKS_S = [0.02, -0.02, -0.06, -0.12, 0.03, 0.06, -0.01, 0.04, -0.03, 0.02, -0.09, 0.01]


def _ca_daily_points(weekly_returns, start="2024-01-01"):
    dates = pd.bdate_range(start=start, periods=len(weekly_returns) * 5)
    points = {}
    idx = 0
    level = 100.0
    for r in weekly_returns:
        base = level
        for _ in range(5):
            level = base * (1 + r * (_ + 1) / 5)
            points[dates[idx].date()] = level
            idx += 1
    return points


def _seed_record(db):
    ps, _ = _seed(db)
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="ca_test",
        start_date=date(2024, 1, 1), end_date=date(2024, 3, 31),
        status="completed",
    )
    db.add(rec)
    db.commit()
    return rec, ps


class _FakeIndexTQ:
    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    def get_history_raw(self, stocks, periods, start="", end="",
                        dividend_type="front", count=100):
        self.calls.append({
            "stocks": list(stocks), "periods": list(periods), "start": start,
            "end": end, "dividend_type": dividend_type, "count": count,
        })
        rows = {}
        for code in stocks:
            series = self.frames.get(code)
            if not series:
                continue
            for d, v in series.items():
                rows.setdefault(d, {})[code] = v
        keys = sorted(rows)
        frame = pd.DataFrame([rows[d] for d in keys], index=keys)
        return {"1d": {"Close": frame}}


def _ca_snapshots(points):
    return [{"snap_date": d, "total_value": v} for d, v in points.items()]


def _ca_decimal_frames(points):
    return {d: Decimal(str(v)) for d, v in points.items()}


def _seed_robustness_record(db):
    rec, ps = _seed_record(db)
    db.add(BacktestDailySnapshot(
        backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
        snap_date=date(2024, 1, 2), total_value=Decimal("100000"),
        cash=Decimal("100000"), market_value=Decimal("0"), benchmark_value=Decimal("2000")))
    db.add(BacktestDailySnapshot(
        backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
        snap_date=date(2024, 12, 31), total_value=Decimal("120000"),
        cash=Decimal("0"), market_value=Decimal("120000"), benchmark_value=Decimal("2200")))
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=1, signal_name="open_sig", signal_type="OPEN",
        stock_code="000001.SZ", trade_type="BUY", price=Decimal("10"),
        quantity=1000, amount=Decimal("10000"), commission=Decimal("5"), stamp_duty=Decimal("0"),
        bar_time=datetime(2024, 1, 3)))
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=1, signal_name="open_sig", signal_type="OPEN",
        stock_code="000001.SZ", trade_type="SELL", price=Decimal("12"),
        quantity=1000, amount=Decimal("12000"), commission=Decimal("5"), stamp_duty=Decimal("6"),
        bar_time=datetime(2024, 12, 30)))
    db.commit()
    return rec, ps


def test_compute_and_store_robustness(db_session):
    rec, _ = _seed_robustness_record(db_session)
    row = svc.compute_and_store_robustness(db_session, rec.id)
    assert row.status == "completed"
    payload = json.loads(row.payload_json)
    assert round(payload["total_return"], 4) == 0.2
    assert payload["years_positive"] == "1/1"
    assert payload["annual"][0]["year"] == "2024"
    assert round(payload["benchmark_return"], 4) == 0.1
    assert payload["concentration"]["total_stocks"] == 1
    # 单笔买卖：净利 = 12000-5-6 - (10000+5) = 1984
    assert payload["concentration"]["total_realized_pnl"] == 1984.0


def test_recompute_robustness_missing_record_returns_none(db_session):
    assert svc.recompute_robustness(db_session, 99999) is None


def test_recompute_robustness_no_snapshots_returns_failed(db_session):
    rec, _ = _seed_record(db_session)
    r = svc.recompute_robustness(db_session, rec.id)
    assert r["status"] == "failed"
    assert "无组合日快照" in r["error"]


def test_run_backtest_auto_computes_robustness(db_session, monkeypatch):
    """回测完成后自动触发 safe_compute_robustness（记录 id 被调用）。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    called = []
    monkeypatch.setattr(svc, "safe_compute_robustness",
                        lambda db, record_id: called.append(record_id))
    rid = svc.run_backtest(db_session, ps, _req())["record_id"]
    assert called == [rid]


def test_run_backtest_post_analyses_chain_order(db_session, monkeypatch):
    """回测收尾按固定顺序自动计算四块派生分析（危机Alpha→稳健性→市场状态→持续性）。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = []

    def _recorder(name):
        def _fn(*a, **kw):
            seen.append(name)
            return None
        return _fn

    for _n in ("safe_compute_crisis_alpha", "safe_compute_robustness",
               "safe_compute_market_regime", "safe_compute_persistence"):
        monkeypatch.setattr(svc, _n, _recorder(_n))
    rid = svc.run_backtest(db_session, ps, _req())["record_id"]
    assert seen == ["safe_compute_crisis_alpha", "safe_compute_robustness",
                    "safe_compute_market_regime", "safe_compute_persistence"]
    assert rid


def test_run_multi_backtest_shares_post_analyses_chain():
    """多组合批与单组合共用同一收尾链路（否则导出报告全留「未计算」占位）。"""
    import inspect

    src = inspect.getsource(svc.run_multi_backtest)
    assert "compute_post_backtest_analyses" in src
    # P2/P3 成员聚合也必须随 validation_json 冻结，不能只靠旧记录 fallback。
    assert "build_validation_verdict" in src
    # 成员 PIT 快照与单组合共用构造（source/coverage/quality 字段完整）。
    assert "build_pool_pit_snapshot" in src


# ---------------------------------------------------------------------------
# 实盘占用 TQ 通道时禁止回测（2026-12-25 18:23 事故）
# ---------------------------------------------------------------------------
def test_run_backtest_rejected_when_live_session_running(db_session, monkeypatch):
    """实盘会话 running → 回测直接拒绝：不落失败记录、不进入取数、原因可读。"""
    from core.services import live_service as ls
    from core.tq.gate import TdxTaskBlocked

    ps, _ = _seed(db_session)
    monkeypatch.setattr(ls, "ENGINES", {3: object()})   # 只判注册表键（会话 3）
    fetched = []
    monkeypatch.setattr(
        svc, "build_klines",
        lambda *a, **kw: fetched.append(1) or _mock_klines())

    result = svc.run_backtest(db_session, ps, _req(name="live_busy"))

    assert result["status"] == "failed"
    assert "实盘占用 TQ 通道" in result["error"] and "#3" in result["error"]
    assert fetched == [], "实盘占用时必须不进入取数"
    assert db_session.query(BacktestRecord).count() == 0, "不得落一条注定失败的记录"
    # 该原因是「按规则不许跑」，与等闸超时/通道掉线区分
    exc = TdxTaskBlocked(result["error"], priority=2, reason="live_session_running")
    assert svc.tdx_connection_failed_message(exc) == result["error"]


def test_build_klines_blocked_when_live_session_started_mid_run(db_session, monkeypatch):
    """发起→取数之间刚启动实盘：取数阶段必须直接失败（收盘后闸的 P2 是放行的）。"""
    from core.services import live_service as ls
    from core.tq.gate import TdxTaskBlocked

    ps, _ = _seed(db_session)
    monkeypatch.setattr(ls, "ENGINES", {3: object()})
    with pytest.raises(TdxTaskBlocked) as ei:
        svc.build_klines(ps, date(2026, 7, 29), date(2026, 7, 31), db_session)
    assert "实盘占用 TQ 通道" in str(ei.value)
    assert ei.value.reason == "live_session_running"


def test_build_klines_not_blocked_without_live_session(db_session, monkeypatch):
    """无 running 会话（盘后）行为不变：照常进入取数（空池返回 {}）。"""
    from core.services import live_service as ls

    ps, _ = _seed(db_session)
    monkeypatch.setattr(ls, "ENGINES", {})
    # 空股票池 → 取数前短路返回 {}，不触 TQ（证明未被占用判据误挡）
    monkeypatch.setattr(svc, "_pool_stocks", lambda *a, **kw: [])
    assert svc.build_klines(ps, date(2026, 7, 29), date(2026, 7, 31), db_session) == {}


# ---------------------------------------------------------------------------
# 持续性检验：回测完成自动计算（与稳健性同点）+ 手动重算（同一实现）
# ---------------------------------------------------------------------------
def _fake_index_closes(codes, start, end, **kwargs):
    """覆盖种子快照日期的基准日线（收益 0.05%，便于断言超额口径）。"""
    days = [date(2024, 1, 2), date(2024, 12, 31)]
    diag = kwargs.get("diag")
    if isinstance(diag, dict):
        diag.update({"errors": [], "empty_batches": 0,
                     "got": sorted(codes), "missing_columns": []})
    return {c: {d: Decimal("2000") + Decimal(i) for i, d in enumerate(days)}
            for c in codes}


def test_recompute_persistence_completed_and_detail_embeds(db_session, monkeypatch):
    rec, _ = _seed_robustness_record(db_session)
    monkeypatch.setattr(svc, "build_index_close_series", _fake_index_closes)
    r = svc.recompute_persistence(db_session, rec.id)
    assert r["status"] == "completed"
    assert r["skipped_benchmarks"] == []
    assert r["data"]["years"][0]["year"] == 2024
    assert r["data"]["years"][0]["bench_returns"]["000300.SH"] is not None
    # 详情接口直接带出（页面/报告无需再点按钮）
    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["persistence"]["status"] == "completed"
    assert detail["persistence"]["data"]["years"]


def test_recompute_persistence_marks_running_while_fetching(db_session, monkeypatch):
    """取指数日线期间状态必须是 running（长回测时页面可见「计算中」）。"""
    rec, _ = _seed_robustness_record(db_session)
    seen = {}

    def _spy(codes, start, end, **kw):
        row = (db_session.query(BacktestPersistenceAnalysis)
               .filter_by(backtest_record_id=rec.id).one_or_none())
        seen["status"] = row.status if row is not None else None
        return _fake_index_closes(codes, start, end, **kw)

    monkeypatch.setattr(svc, "build_index_close_series", _spy)
    svc.recompute_persistence(db_session, rec.id)
    assert seen["status"] == "running"


def test_safe_compute_persistence_marks_failed_on_error(db_session, monkeypatch):
    """计算异常只标本模块 failed（含原因），不抛、不留在 running。"""
    rec, _ = _seed_robustness_record(db_session)

    def _boom(*a, **kw):
        raise RuntimeError("persist_boom")

    monkeypatch.setattr(svc, "build_index_close_series", _boom)
    r = svc.safe_compute_persistence(db_session, rec.id)
    assert r["status"] == "failed"
    assert "persist_boom" in r["error"]
    row = (db_session.query(BacktestPersistenceAnalysis)
           .filter_by(backtest_record_id=rec.id).one())
    assert row.status == "failed"
    assert "persist_boom" in row.error


def test_recompute_persistence_overwrites_previous_result(db_session, monkeypatch):
    """重算覆盖旧结果：单行 upsert，payload 换成新口径。"""
    rec, _ = _seed_robustness_record(db_session)
    monkeypatch.setattr(svc, "build_index_close_series", _fake_index_closes)
    first = svc.recompute_persistence(db_session, rec.id)
    assert first["status"] == "completed"

    def _flat(codes, start, end, **kw):
        days = [date(2024, 1, 2), date(2024, 12, 31)]
        return {c: {d: Decimal("2000") for d in days} for c in codes}

    monkeypatch.setattr(svc, "build_index_close_series", _flat)
    second = svc.recompute_persistence(db_session, rec.id)
    rows = (db_session.query(BacktestPersistenceAnalysis)
            .filter_by(backtest_record_id=rec.id).all())
    assert len(rows) == 1
    assert json.loads(rows[0].payload_json)["years"][0]["bench_returns"]["000300.SH"] == 0.0
    assert second["data"]["years"][0]["bench_returns"]["000300.SH"] == 0.0


def test_recompute_persistence_skips_when_already_running(db_session, monkeypatch):
    """同一记录已在计算 → 不再取数/重算，直接回现状（重复点击不重复计算）。"""
    rec, _ = _seed_robustness_record(db_session)
    calls = []
    monkeypatch.setattr(
        svc, "build_index_close_series",
        lambda codes, start, end, **kw: calls.append(1)
        or _fake_index_closes(codes, start, end, **kw))
    assert svc._persistence_try_begin(rec.id) is True
    try:
        r = svc.recompute_persistence(db_session, rec.id)
    finally:
        svc._persistence_end(rec.id)
    assert r["status"] == "running"
    assert calls == []


def test_recompute_persistence_missing_record_returns_none(db_session):
    assert svc.recompute_persistence(db_session, 99999) is None


def test_run_backtest_still_completed_when_persistence_fails(db_session, monkeypatch):
    """持续性检验计算失败只标本模块 failed，回测记录仍 completed（不拖垮回测）。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, None)
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0")},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100995"),
         "cash": Decimal("99995"), "market_value": Decimal("1000")},
    ]
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.00995")},
        "strategy_snapshots": {}, "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    monkeypatch.setattr(svc, "build_index_close_series", _fake_index_closes)

    def _boom(*a, **kw):
        raise RuntimeError("persistence_boom")

    monkeypatch.setattr(svc, "compute_persistence", _boom)
    result = svc.run_backtest(db_session, ps, _req())
    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "completed"
    row = (db_session.query(BacktestPersistenceAnalysis)
           .filter_by(backtest_record_id=rec.id).one())
    assert row.status == "failed"
    assert "persistence_boom" in row.error
    # 记录翻 completed 之前分析结果已落库：详情立刻带出 failed 行（不是空白）
    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["persistence"]["status"] == "failed"


def test_run_backtest_completes_only_after_post_analyses_ready(db_session, monkeypatch):
    """回归：派生分析必须在记录翻 completed 之前同步跑完。

    否则列表轮询/详情会先看到「已完成」，而持续性检验（收尾链最后一块）
    仍空白/计算中，表现为「回测完成后才开始计算、然后才有结果」。
    """
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(db, record_id, *a, **kw):
        rec = db.get(BacktestRecord, record_id)
        seen["status"] = rec.status
        seen["completed_at"] = rec.completed_at
        seen["progress"] = svc.run_progress(record_id)
        return None

    monkeypatch.setattr(svc, "safe_compute_persistence", _capture)
    rid = svc.run_backtest(db_session, ps, _req())["record_id"]
    assert seen["status"] == "running"
    assert seen["completed_at"] is None
    assert (seen["progress"] or {}).get("stage") == "派生分析"
    rec = db_session.get(BacktestRecord, rid)
    assert rec.status == "completed"
    assert rec.completed_at is not None


def test_run_multi_completes_after_member_analyses():
    """多组合：成员/组翻 completed 的代码位于成员派生分析之后（时序回归）。"""
    import inspect

    src = inspect.getsource(svc.run_multi_backtest)
    analysis_at = src.index("compute_post_backtest_analyses(")
    assert analysis_at < src.index('rec.status = "completed"')
    assert analysis_at < src.index('group.status = "completed"')


def test_ensure_pool_clone_copies_params_and_swaps_pool(db_session):
    ps, strat_id = _seed(db_session)
    db_session.add(StockPool(code="T2", name="池2"))
    db_session.flush()
    pool2 = db_session.query(StockPool).filter_by(code="T2").one()
    clone = svc.ensure_pool_clone(db_session, ps.id, pool2.id, "QZQ-池2")
    assert clone.id != ps.id
    assert clone.stock_pool_id == pool2.id
    assert clone.initial_capital == ps.initial_capital
    assert clone.max_drawdown == ps.max_drawdown
    strat = db_session.query(Strategy).filter_by(portfolio_id=clone.id).one()
    assert strat.stock_pool_id == pool2.id
    assert strat.formula_id is not None
    # 幂等：同名复用
    clone2 = svc.ensure_pool_clone(db_session, ps.id, pool2.id, "QZQ-池2")
    assert clone2.id == clone.id


def test_run_pool_comparison_runs_each_pool_and_returns_summary(db_session, monkeypatch):
    ps, strat_id = _seed(db_session)
    db_session.add(StockPool(code="T3", name="池3"))
    db_session.add(StockPool(code="T4", name="池4"))
    db_session.flush()
    pools = {r.code: r.id for r in db_session.query(StockPool).all()}

    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    results = svc.run_pool_comparison(
        db_session, ps.id, [pools["T3"], pools["T4"]],
        date(2026, 7, 29), date(2026, 7, 31), name_prefix="对比",
    )
    assert len(results) == 2
    for r in results:
        assert r["status"] == "completed"
        assert r["record_id"] is not None
        assert r["metrics"] is not None
        assert r["robustness"] is not None  # 每次回测自动算稳健性检验
    assert {r["pool_name"] for r in results} == {"池3", "池4"}
    assert results[0]["record_id"] != results[1]["record_id"]


def test_build_index_close_series_back_dividend_mode(monkeypatch):
    days = [date(2026, 1, 5)]
    fake = _FakeIndexTQ({"000300.SH": {days[0]: 3000.0}})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.build_index_close_series(
        ["000300.SH"], date(2026, 1, 1), date(2026, 1, 31), dividend_mode="back"
    )
    assert set(out) == {"000300.SH"}
    assert fake.calls[0]["dividend_type"] == "back"


def test_build_params_snapshot_includes_dividend_mode():
    ps = SimpleNamespace(
        benchmark_index="000300.SH", initial_capital=Decimal("1000000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        max_holdings=10, min_commission=Decimal("5"),
        buy_commission_rate=Decimal("0.00025"), sell_commission_rate=Decimal("0.00025"),
        stamp_duty_rate=Decimal("0.0005"), slippage=Decimal("0"),
        trading_session="full", stock_pool_id=2,
    )
    snap = json.loads(svc.build_params_snapshot(ps, dividend_mode="back"))
    assert snap["dividend_mode"] == "back"
    assert snap["benchmark_index"] == "000300.SH"
    # 取数窗口起点随快照冻结：跨记录比价前先确认复权基准同源
    snap2 = json.loads(svc.build_params_snapshot(
        ps, dividend_mode="back", data_start="2015-01-05"))
    assert snap2["data_start_date"] == "2015-01-05"


def test_open_rank_snapshot_freezes_industry_cap_and_keeps_version():
    """2026-12-18：同行业上限口径冻结入快照，但不升版本（旧记录不判 stale）。"""
    cfg = {
        "open_rank_mode": "industry",
        "open_rank_seed": 20261207,
        "industry_rank_enabled": True,
        "industry_max_per_industry": 3,
    }
    built = svc.build_open_rank_snapshot(cfg)
    assert built["mode"] == "industry"
    assert built["industry_rank_enabled"] is True
    assert built["industry_max_per_industry"] == 3
    # 缺省按旧行为解释，不让补齐字段制造假漂移
    default = svc.build_open_rank_snapshot(None)
    assert default["mode"] == "code_order"
    assert default["industry_rank_enabled"] is False
    assert default["industry_max_per_industry"] == 0
    # 非法值夹取为 0
    assert svc.build_open_rank_snapshot(
        {"industry_max_per_industry": "bad"})["industry_max_per_industry"] == 0

    ps = SimpleNamespace(
        benchmark_index="000300.SH", initial_capital=Decimal("1000000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        max_holdings=10, min_commission=Decimal("5"),
        buy_commission_rate=Decimal("0.00025"), sell_commission_rate=Decimal("0.00025"),
        stamp_duty_rate=Decimal("0.0005"), slippage=Decimal("0"),
        trading_session="full", stock_pool_id=2,
    )
    snap = json.loads(svc.build_params_snapshot(
        ps, dividend_mode="exact", open_rank=built))
    assert snap["open_rank"]["industry_rank_enabled"] is True
    assert snap["open_rank"]["industry_max_per_industry"] == 3
    # 版本不变 → 历史 v1 记录不会被误判 stale
    assert snap["open_rank"]["version"] == svc.OPEN_RANK_VERSION
    version, mode, stale = svc.open_rank_from_snapshot(json.dumps(snap))
    assert mode == "industry" and stale is False


def test_build_params_snapshot_includes_equity_cap_mode():
    """层 2：mode 必须冻结进快照（缺省 cap，老记录无该键即 v1/cap）。"""
    ps = SimpleNamespace(
        benchmark_index="000300.SH", initial_capital=Decimal("1000000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        max_holdings=10, min_commission=Decimal("5"),
        buy_commission_rate=Decimal("0.00025"), sell_commission_rate=Decimal("0.00025"),
        stamp_duty_rate=Decimal("0.0005"), slippage=Decimal("0"),
        trading_session="full", stock_pool_id=2,
    )
    snap = json.loads(svc.build_params_snapshot(ps, dividend_mode="back"))
    assert snap["equity_cap_mode"] == "cap"
    snap2 = json.loads(svc.build_params_snapshot(
        ps, dividend_mode="back", equity_cap_mode="distribute"))
    assert snap2["equity_cap_mode"] == "distribute"
    # 非法值回落 cap，避免脏值落库
    snap3 = json.loads(svc.build_params_snapshot(
        ps, dividend_mode="back", equity_cap_mode="bogus"))
    assert snap3["equity_cap_mode"] == "cap"


def test_build_params_snapshot_freezes_strategy_params_and_pool_composition():
    """2026-11-16 P1：策略级参数/池成分/口径版本全部冻进 params_snapshot（纯 JSON）。"""
    ps = SimpleNamespace(
        benchmark_index="000300.SH", initial_capital=Decimal("1000000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        max_holdings=10, min_commission=Decimal("5"),
        buy_commission_rate=Decimal("0.00025"), sell_commission_rate=Decimal("0.00025"),
        stamp_duty_rate=Decimal("0.0005"), slippage=Decimal("0"),
        trading_session="full", stock_pool_id=2,
    )
    strat = SimpleNamespace(
        id=7, name="s7", formula_id=3, period="5m", role="master",
        master_strategy_id=None, capital_ratio=Decimal("0.5"),
        max_positions=3, single_open_ratio=Decimal("0.3"),
        stop_loss_ratio=Decimal("0.08"), take_profit_ratio=Decimal("0.25"),
        trailing_stop_ratio=Decimal("0.05"),
        add_position_threshold=Decimal("0.03"), max_add_count=2,
        add_position_ratio=Decimal("0.1"), rotation_enabled=False,
        regime_filter_enabled=True,
    )
    snap = json.loads(svc.build_params_snapshot(
        ps, dividend_mode="dual", strategies=[strat],
        stock_pool_codes={"2": ["600000.SH", "000001.SZ"]}))

    # 口径版本（改口径后旧记录不可混比）
    assert snap["no_trade_bar_policy"] == svc.NO_TRADE_BAR_POLICY
    assert snap["stamp_duty_segments"] == "cn_a_share_sell_2008_20230828_v2"
    assert snap["fee_threshold_basis"] == "adjusted_price_space_v1"

    row = snap["strategies"][0]
    assert row["id"] == 7 and row["formula_id"] == 3 and row["period"] == "5m"
    assert row["stop_loss_ratio"] == "0.08"
    assert row["take_profit_ratio"] == "0.25"
    assert row["trailing_stop_ratio"] == "0.05"
    assert row["single_open_ratio"] == "0.3"
    assert row["add_position_threshold"] == "0.03"
    assert row["max_add_count"] == 2
    assert row["max_positions"] == 3
    assert row["role"] == "master"
    assert row["regime_filter_enabled"] is True
    assert snap["stock_pool_codes"] == {"2": ["000001.SZ", "600000.SH"]}
    # 前复权/原始价空间标记不同
    snap_front = json.loads(svc.build_params_snapshot(ps, dividend_mode="front"))
    assert snap_front["fee_threshold_basis"] == "raw_price_space_v1"


def test_strategy_snapshot_freezes_risk_eval_periods():
    """2026-12-25：风控评估周期进策略快照——NULL（跟随周期）与显式值可区分。"""
    ps = SimpleNamespace(benchmark_index="000300.SH", stock_pool_id=None)
    follow = SimpleNamespace(
        id=7, name="s7", formula_id=3, period="1d", risk_eval_periods=None)
    explicit = SimpleNamespace(
        id=8, name="s8", formula_id=3, period="1d", risk_eval_periods="1m,5m")
    # 老装配对象没有该属性时同样写 null（快照结构稳定，不因缺属性少键）
    legacy = SimpleNamespace(id=9, name="s9", formula_id=3, period="1d")
    snap = json.loads(svc.build_params_snapshot(
        ps, strategies=[follow, explicit, legacy]))

    assert "risk_eval_periods" in svc.STRATEGY_SNAPSHOT_FIELDS
    rows = {r["id"]: r for r in snap["strategies"]}
    assert all("risk_eval_periods" in r for r in snap["strategies"])
    # NULL（=跟随本策略周期）与显式周期串必须能区分，不能都落成同一个值
    assert rows[7]["risk_eval_periods"] is None
    assert rows[9]["risk_eval_periods"] is None
    assert rows[8]["risk_eval_periods"] == "1m,5m"
    # 同一字段进增量续跑指纹：改了风控评估周期就必须判废 checkpoint
    from core.services import incremental_backtest as ib
    assert "risk_eval_periods" in ib._FP_STRATEGY_FIELDS


def test_pool_stocks_and_composition_are_stable_sorted(db_session):
    """候选股票顺序稳定（ORDER BY pool_id, stock_code）：与增量侧 _pool_fp 同口径。"""
    ps, _ = _seed(db_session)
    pool_id = ps.stock_pool_id
    db_session.add_all([
        StockPoolStock(pool_id=pool_id, stock_code="600000.SH", stock_name="浦发银行"),
        StockPoolStock(pool_id=pool_id, stock_code="000002.SZ", stock_name="万科A"),
    ])
    db_session.commit()

    assert svc._pool_stocks(ps, db_session) == [
        "000001.SZ", "000002.SZ", "600000.SH"]
    assert svc.pool_composition(ps, db_session) == {
        str(pool_id): ["000001.SZ", "000002.SZ", "600000.SH"]}


def test_build_pool_timeline_merges_selection_intervals(db_session):
    """序列池历史期（selection_pool_intervals）并入回测 PIT 时间轴。

    交付只往 memberships 累积最近几期；2024-04-30 起的历史期在选股区间表里。
    只读 memberships 时，早于最近交付的日期没有区间 → 引擎 fail-open 回落当前
    成分（历史信号用的其实是今天的股池），回测失真。
    """
    ps, _ = _seed(db_session)
    series = StockPool(code="SEL_GROWTH", name="成长选股序列")
    db_session.add(series)
    db_session.add(SelectionScheme(code="growth", name="成长", pool_key="growth"))
    db_session.flush()
    db_session.add_all([
        # 最近一期交付：memberships 有区间（开口）
        StockPoolMembership(pool_id=series.id, stock_code="000001.SZ",
                            effective_from=date(2026, 12, 2), effective_to=None),
        # 历史期：只落在 selection_pool_intervals（回放补建，末条常是开口区间）
        SelectionPoolInterval(pool_key="growth", code="600000.SH",
                              effective_from=date(2024, 4, 30),
                              effective_to=None, source="backfill"),
    ])
    ps.stock_pool_id = series.id
    db_session.commit()

    tl = svc.build_pool_timeline(db_session, ps, date(2026, 12, 10))

    assert tl.coverage_from == date(2024, 4, 30)
    assert tl.codes_on(date(2025, 6, 30)) == ("600000.SH",)
    # 进入交付窗口后以 memberships 为准：回放的开口区间不能把老成分续到最新日
    assert tl.codes_on(date(2026, 12, 5)) == ("000001.SZ",)
    # 历史成分必须进入候选股票：当时在池、现已剔除的票也要取行情，否则无信号
    assert "600000.SH" in svc._pool_stocks(ps, db_session, include_historical=True)


def test_build_index_close_series_batches_codes_and_skips_missing(monkeypatch):
    days = [date(2026, 1, 5), date(2026, 1, 6)]
    fake = _FakeIndexTQ({
        "000300.SH": {days[0]: 3000.0, days[1]: 3010.0},
        "000905.SH": {days[0]: 5000.0, days[1]: 4990.0},
    })
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.build_index_close_series(
        ["000300.SH", "000905.SH", "000985.CSI"], date(2026, 1, 1), date(2026, 1, 31)
    )
    assert set(out) == {"000300.SH", "000905.SH"}
    assert float(out["000300.SH"][days[0]]) == pytest.approx(3000.0)
    assert float(out["000905.SH"][days[1]]) == pytest.approx(4990.0)
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["stocks"] == ["000300.SH", "000905.SH", "000985.CSI"]
    assert call["periods"] == ["1d"]
    assert call["start"] == "20260101"
    assert call["end"] == "20260131"
    assert call["dividend_type"] == "none"
    assert call["count"] == -1


def test_build_index_close_series_swallows_tq_error(monkeypatch):
    class _Boom:
        def get_history_raw(self, **kw):
            raise RuntimeError("tdx down")

    monkeypatch.setattr(svc, "TQData", lambda: _Boom())
    assert svc.build_index_close_series(
        ["000300.SH"], date(2026, 1, 1), date(2026, 1, 31)
    ) == {}


def test_build_index_close_series_empty_codes_skips_tq(monkeypatch):
    def _boom(**kw):
        raise AssertionError("不应调用 TQ")

    monkeypatch.setattr(svc, "TQData", lambda: SimpleNamespace(get_history_raw=_boom))
    assert svc.build_index_close_series([], date(2026, 1, 1), date(2026, 1, 31)) == {}
    assert svc.build_index_close_series([""], date(2026, 1, 1), date(2026, 1, 31)) == {}


def test_build_benchmark_data_returns_empty_on_tq_error(monkeypatch):
    class _Boom:
        def get_history_raw(self, **kw):
            raise RuntimeError("tdx down")

    monkeypatch.setattr(svc, "TQData", lambda: _Boom())
    ps = SimpleNamespace(benchmark_index="000300.SH")
    assert svc.build_benchmark_data(ps, date(2026, 1, 1), date(2026, 1, 31)) == {}


def test_build_benchmark_data_uses_default_code_when_unset(monkeypatch):
    fake = _FakeIndexTQ({"000001.SH": {date(2026, 1, 5): 3000.0}})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.build_benchmark_data(
        SimpleNamespace(benchmark_index=None), date(2026, 1, 1), date(2026, 1, 31)
    )
    assert fake.calls[0]["stocks"] == ["000001.SH"]
    assert list(out) == [date(2026, 1, 5)]


def test_compute_and_store_crisis_alpha_completed(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    fake = _FakeIndexTQ({
        "000300.SH": _ca_decimal_frames(bm_pts),
        "000905.SH": _ca_decimal_frames(bm_pts),
    })
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    row = svc.compute_and_store_crisis_alpha(
        db_session, rec.id, ps, _ca_snapshots(nav_pts),
        date(2024, 1, 1), date(2024, 3, 31),
    )
    assert row.status == "completed"
    assert row.benchmark_code == "000300.SH"
    assert row.benchmark_name == "沪深300"
    assert row.error is None
    data = json.loads(row.payload_json)
    assert data["n_weeks"] == 12
    assert data["alpha_rating"] == "较弱"
    assert data["strategy_name"] == ps.name
    assert [r["name"] for r in data["multi_bench"]] == ["沪深300", "中证500"]
    assert [r["is_main"] for r in data["multi_bench"]] == [True, False]
    assert len(data["nav"]["dates"]) == 65
    assert len(data["weekly_detail"]) == 12
    skipped = json.loads(row.skipped_benchmarks_json)
    assert "中证500" not in skipped
    assert set(skipped) == {"中证全指", "中证1000", "创业板指", "科创50"}
    assert row.computed_at is not None


def test_compute_and_store_crisis_alpha_insufficient_when_common_days_short(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    pts = _ca_daily_points([0.0, 0.01, 0.01])
    fake = _FakeIndexTQ({"000300.SH": _ca_decimal_frames(pts)})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    row = svc.compute_and_store_crisis_alpha(
        db_session, rec.id, ps, _ca_snapshots(pts),
        date(2024, 1, 1), date(2024, 1, 31),
    )
    assert row.status == "insufficient"
    assert "共同交易日不足" in row.error
    assert row.payload_json is None


def test_compute_and_store_crisis_alpha_failed_when_main_benchmark_missing(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    fake = _FakeIndexTQ({"000905.SH": _ca_decimal_frames(bm_pts)})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    row = svc.compute_and_store_crisis_alpha(
        db_session, rec.id, ps, _ca_snapshots(nav_pts),
        date(2024, 1, 1), date(2024, 3, 31),
    )
    assert row.status == "failed"
    assert "主基准" in row.error
    assert "沪深300" in json.loads(row.skipped_benchmarks_json)
    assert row.payload_json is None


def test_compute_and_store_crisis_alpha_reports_dropped_secondary_benchmark(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    short_pts = dict(list(bm_pts.items())[:10])
    fake = _FakeIndexTQ({
        "000300.SH": _ca_decimal_frames(bm_pts),
        "000905.SH": _ca_decimal_frames(short_pts),
    })
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    row = svc.compute_and_store_crisis_alpha(
        db_session, rec.id, ps, _ca_snapshots(nav_pts),
        date(2024, 1, 1), date(2024, 3, 31),
    )
    assert row.status == "completed"
    data = json.loads(row.payload_json)
    assert [r["name"] for r in data["multi_bench"]] == ["沪深300"]
    skipped = json.loads(row.skipped_benchmarks_json)
    assert "中证500" in skipped
    assert set(skipped) == {"中证500", "中证全指", "中证1000", "创业板指", "科创50"}


def test_compute_and_store_crisis_alpha_upserts_single_row(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    fake = _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    args = (
        db_session, rec.id, ps, _ca_snapshots(nav_pts),
        date(2024, 1, 1), date(2024, 3, 31),
    )
    svc.compute_and_store_crisis_alpha(*args)
    svc.compute_and_store_crisis_alpha(*args)
    rows = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).all()
    assert len(rows) == 1


def test_safe_compute_crisis_alpha_swallows_and_marks_failed(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)

    def _boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(svc, "compute_and_store_crisis_alpha", _boom)
    row = svc.safe_compute_crisis_alpha(
        db_session, rec.id, ps, [], date(2024, 1, 1), date(2024, 3, 31)
    )
    assert row is not None
    assert row.status == "failed"
    assert "boom" in row.error


def test_run_backtest_still_completed_when_crisis_alpha_fails(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})

    def _boom(*a, **kw):
        raise RuntimeError("crisis_alpha_boom")

    monkeypatch.setattr(svc, "compute_and_store_crisis_alpha", _boom)
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0")},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100995"),
         "cash": Decimal("99995"), "market_value": Decimal("1000")},
    ]
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.00995")},
        "strategy_snapshots": {}, "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)

    result = svc.run_backtest(db_session, ps, _req())
    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "completed"
    rows = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "failed"
    assert "crisis_alpha_boom" in row.error
    assert row.computed_at is not None


def test_run_backtest_calls_crisis_alpha_after_main_commit(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0")},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100995"),
         "cash": Decimal("99995"), "market_value": Decimal("1000")},
    ]
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.00995")},
        "strategy_snapshots": {}, "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    seen = {}

    def _capture(db, record_id, ps_arg, snaps, start, end):
        seen["record_id"] = record_id
        rec = db.get(BacktestRecord, record_id)
        seen["status_at_call"] = rec.status
        seen["completed_at_at_call"] = rec.completed_at
        seen["snapshot_count"] = len(snaps)
        # 数据已 commit（不是仅 pending）：分析内部 rollback 不会弄丢回测结果
        seen["db_snapshot_count"] = (
            db.query(BacktestDailySnapshot)
            .filter_by(backtest_record_id=record_id, target_type="portfolio")
            .count()
        )
        seen["start"] = start
        seen["end"] = end

    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", _capture)
    result = svc.run_backtest(db_session, ps, _req())
    assert seen["record_id"] == result["record_id"]
    # 派生分析在主数据 commit 之后、记录翻 completed 之前同步执行
    assert seen["status_at_call"] == "running"
    assert seen["completed_at_at_call"] is None
    assert seen["db_snapshot_count"] == 2
    assert seen["snapshot_count"] == 2
    assert seen["start"] == _req().start_date
    assert seen["end"] == _req().end_date


def test_run_backtest_calls_market_regime_with_persisted_trades(db_session, monkeypatch):
    """机遇/中性Alpha 随回测同时计算：run_backtest 落库成交后调
    safe_compute_market_regime，传入持久化的 backtest_trades（与离线重算同路径）。"""
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    snapshots = [
        {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
         "cash": Decimal("100000"), "market_value": Decimal("0")},
        {"snap_date": date(2026, 7, 30), "total_value": Decimal("100995"),
         "cash": Decimal("99995"), "market_value": Decimal("1000")},
    ]
    fake_result = {
        "trades": [], "snapshots": snapshots,
        "evaluations": {"total_return": Decimal("0.00995")},
        "strategy_snapshots": {}, "strategy_evaluations": {},
    }
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: fake_result)
    seen = {}

    def _capture(db, record_id, ps_arg, snaps, trades, start, end, benchmark_code=None):
        seen["record_id"] = record_id
        seen["trades_type"] = type(trades).__name__
        seen["snap_count"] = len(snaps)

    monkeypatch.setattr(svc, "safe_compute_market_regime", _capture)
    result = svc.run_backtest(db_session, ps, _req())
    assert seen["record_id"] == result["record_id"]
    assert seen["snap_count"] == 2
    # 传入的是持久化 ORM trades（list[BacktestTrade]），与离线重算一致
    assert seen["trades_type"] == "list"


def test_recompute_crisis_alpha_rebuilds_from_db_snapshots(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    for d, v in nav_pts.items():
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(round(v, 2))),
            cash=Decimal("0"), market_value=Decimal("0"),
        ))
    db_session.commit()
    fake = _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    assert out["status"] == "completed"
    assert out["error"] is None
    assert out["computed_at"] is not None
    row = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).one()
    data = json.loads(row.payload_json)
    assert data["n_weeks"] == 12
    assert len(data["nav"]["dates"]) == 65


def test_recompute_crisis_alpha_returns_none_for_missing_record(db_session):
    assert svc.recompute_crisis_alpha(db_session, 9999) is None


def test_recompute_crisis_alpha_without_snapshots_returns_failed(db_session):
    rec, _ = _seed_record(db_session)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    assert out["status"] == "failed"
    assert "无组合日快照" in out["error"]


# ---------------------------------------------------------------------------
# 市场状态×绩效分析（Task 8，TR-8.1 / TR-8.2）
# ---------------------------------------------------------------------------
def _mr_seed_snapshots(db, rec, ps, limit=None):
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    items = list(nav_pts.items())[:limit] if limit else nav_pts.items()
    for d, v in items:
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(round(v, 2))),
            cash=Decimal("0"), market_value=Decimal("0"),
        ))
    db.commit()


def test_recompute_market_regime_upserts_and_detail_embeds(db_session, monkeypatch):
    """TR-8.1: 重算→落库→详情返回；重复重算 upsert 不新增行。"""
    # 样本量闸已提到 210 天（2026-11-16），本用例只验证 upsert/嵌入，放宽下限
    monkeypatch.setattr(svc, "_MARKET_REGIME_MIN_DAYS", 10)
    rec, ps = _seed_record(db_session)
    _mr_seed_snapshots(db_session, rec, ps)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))

    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "completed"
    assert out["error"] is None
    assert out["computed_at"] is not None
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    payload = json.loads(row.payload_json)
    assert set(payload) == {"meta", "regime_table", "opportunity",
                            "rebound", "neutral", "style", "dispersion",
                            "exposure", "quadrant_exposure",
                            "industry_attribution", "robustness"}
    # fake TQ 未提供四象限指数 → 全部 skipped，安全空结构
    assert payload["quadrant_exposure"]["available_codes"] == []
    assert len(payload["quadrant_exposure"]["skipped"]) == 6
    assert payload["regime_table"]["range"]["weeks"] >= 0
    # 老记录（无 positions_json）→ needs_rerun，不伪装结果
    assert payload["industry_attribution"]["status"] == "needs_rerun"

    # 重复重算：upsert 不新增行
    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    out2 = svc.recompute_market_regime(db_session, rec.id)
    assert out2["status"] == "completed"
    rows = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).all()
    assert len(rows) == 1

    # 详情接口内嵌 market_regime 摘要
    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["market_regime"]["status"] == "completed"
    assert detail["market_regime"]["benchmark_code"] == "000300.SH"
    assert detail["market_regime"]["data"] == payload


def test_backfilled_positions_unblock_industry_attribution(db_session, monkeypatch):
    """回测 positions_json 后，recompute_market_regime 的行业归因不再 needs_rerun。

    这是回测功能的端到端验收：双门禁
    （backtest_service._build_industry_attribution 与
    industry_attribution.compute_industry_attribution 都以
    `any(positions is not None)` 为条件）。
    """
    # 样本量闸已提到 210 天（2026-11-16），本用例只验证双门禁，放宽下限
    monkeypatch.setattr(svc, "_MARKET_REGIME_MIN_DAYS", 10)
    rec, ps = _seed_record(db_session)
    strat = db_session.query(Strategy).filter_by(portfolio_id=ps.id).one()
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    days = sorted(bm_pts)

    # 两腿持仓（前 5 日 + 第 6 日起），现金序列随之下降，使差分校验真正发挥作用
    for i, d in enumerate(days):
        held = i >= 5
        cash = Decimal("997900.00" if held else "999000.00")
        market_value = Decimal("2100.00" if held else "1000.00")
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=cash + market_value, cash=cash,
            market_value=market_value))
    for i, (price, amount) in enumerate(
            [("10.00", "1000.00"), ("11.00", "1100.00")]):
        d = days[0] if i == 0 else days[5]
        db_session.add(BacktestTrade(
            backtest_record_id=rec.id, strategy_id=strat.id,
            signal_name="open_sig", signal_type="OPEN", stock_code="000001.SZ",
            trade_type="BUY", price=Decimal(price), quantity=100,
            amount=Decimal(amount), commission=Decimal("0.00"),
            stamp_duty=Decimal("0.00"),
            bar_time=datetime(d.year, d.month, d.day, 15, 0)))
    db_session.commit()

    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    svc.recompute_market_regime(db_session, rec.id)
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    assert json.loads(row.payload_json)[
        "industry_attribution"]["status"] == "needs_rerun"

    # 模拟历史记录已回填每日持仓（结构与 backtest_engine 落盘一致），越过双门禁
    for i, d in enumerate(days):
        if i < 5:
            continue
        snap = db_session.query(BacktestDailySnapshot).filter_by(
            backtest_record_id=rec.id, snap_date=d,
            target_type="portfolio").one()
        snap.positions_json = json.dumps([{
            "stock_code": "000001.SZ", "quantity": 200,
            "sellable_quantity": 200, "market_value": "2100.00",
            "cost_value": "2000.00",
        }])
    db_session.commit()

    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    svc.recompute_market_regime(db_session, rec.id)
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    # fake TQ 未提供行业指数 → failed（而非 needs_rerun），证明已越过双门禁
    assert json.loads(row.payload_json)[
        "industry_attribution"]["status"] == "failed"


def test_recompute_market_regime_without_benchmark_marks_failed(db_session, monkeypatch):
    """TR-8.2: 基准无数据 status=failed；详情主链路完整、其他模块不受影响。"""
    rec, ps = _seed_record(db_session)
    _mr_seed_snapshots(db_session, rec, ps)
    monkeypatch.setattr(svc, "TQData", lambda: _FakeIndexTQ({}))
    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "failed"
    assert "无数据" in out["error"]
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    assert row.status == "failed"
    assert row.payload_json is None

    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["record"]["id"] == rec.id
    assert detail["snapshots"], "快照模块不受影响"
    assert detail["market_regime"]["status"] == "failed"
    assert detail["market_regime"]["data"] is None


def test_recompute_market_regime_insufficient_common_days(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    _mr_seed_snapshots(db_session, rec, ps, limit=10)  # 10 个共同日 < 210
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    # 2026-11-16 P1：MA30W 预热要求样本 ≥210 天；40 周预热只用于打标
    assert svc._MARKET_REGIME_MIN_DAYS == 210
    assert svc._MARKET_REGIME_WARMUP_DAYS == 280
    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "insufficient"
    assert "不足" in out["error"]


class _FakeIndustryTQ(_FakeIndexTQ):
    """支持行业列表/个股行业反查的 TQ mock。"""

    def __init__(self, frames, industries, stock_industry):
        super().__init__(frames)
        self._industries = industries
        self._stock_industry = stock_industry

    def get_industry_list(self):
        return list(self._industries)

    def get_stock_industry(self, stock_code):
        return self._stock_industry.get(stock_code)


def test_tr16_industry_attribution_ok_with_positions(db_session, monkeypatch):
    """TR-16.1 service 链路：positions_json → 行业归因 ok 块并入 payload。"""
    monkeypatch.setattr(svc, "_MARKET_REGIME_MIN_DAYS", 10)
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    for d, v in nav_pts.items():
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(round(v, 2))),
            cash=Decimal("0"), market_value=Decimal(str(round(v, 2))),
            positions_json=json.dumps([
                {"stock_code": "000001.SZ", "quantity": 100,
                 "sellable_quantity": 100,
                 "market_value": str(round(v, 2)), "cost_value": "1000"},
            ]),
        ))
    db_session.commit()

    industries = [
        {"code": "881001.SH", "name": "测试行业A"},
        {"code": "881002.SH", "name": "测试行业B"},
        {"code": "881003.SH", "name": "测试行业C"},
        {"code": "881004.SH", "name": "测试行业D"},
    ]
    # A（持仓行业）持续上涨；其余行业下跌
    frames = {"000300.SH": _ca_decimal_frames(bm_pts)}
    up = {d: Decimal(str(1000 * (1 + 0.004 * i)))
          for i, d in enumerate(sorted(nav_pts))}
    down = {d: Decimal("1000") for d in nav_pts}
    frames["881001.SH"] = up
    for c in ("881002.SH", "881003.SH", "881004.SH"):
        frames[c] = down
    fake = _FakeIndustryTQ(
        frames, industries,
        {"000001.SZ": {"code": "881001.SH", "name": "测试行业A"}})
    monkeypatch.setattr(svc, "TQData", lambda: fake)

    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "completed"
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    payload = json.loads(row.payload_json)
    ia = payload["industry_attribution"]
    assert ia["status"] == "ok"
    # 暴露：A 行业满仓
    ia_series = {s["code"]: s for s in ia["exposure"]["series"]}
    assert "881001.SH" in ia_series
    assert abs(ia_series["881001.SH"]["avg_weight"] - 1.0) < 1e-6
    # 命中率：每周都命中领涨 Top3
    wk = ia["hit_rate"]["weekly"]
    assert wk["periods_holding"] >= 10
    assert wk["hits"] == wk["periods_holding"]
    # 贡献：A 正贡献
    assert ia["contribution"]["available"] is True
    row_a = next(r for r in ia["contribution"]["rows"]
                 if r["code"] == "881001.SH")
    assert row_a["contribution"] > 0


def test_tr16_industry_attribution_failure_isolated(db_session, monkeypatch):
    """行业归因 TQ 异常不影响市场态主链路，落 failed 块。"""
    monkeypatch.setattr(svc, "_MARKET_REGIME_MIN_DAYS", 10)
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    for d, v in nav_pts.items():
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(round(v, 2))),
            cash=Decimal("0"), market_value=Decimal(str(round(v, 2))),
            positions_json=json.dumps([
                {"stock_code": "000001.SZ", "quantity": 100,
                 "market_value": str(round(v, 2))},
            ]),
        ))
    db_session.commit()

    class _BoomIndustryTQ(_FakeIndexTQ):
        def get_industry_list(self):
            raise RuntimeError("industry_boom")

    monkeypatch.setattr(
        svc, "TQData",
        lambda: _BoomIndustryTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "completed"
    row = db_session.query(BacktestMarketRegimeAnalysis).filter_by(
        backtest_record_id=rec.id).one()
    payload = json.loads(row.payload_json)
    assert payload["industry_attribution"]["status"] == "failed"
    assert "industry_boom" in payload["industry_attribution"]["error"]


def test_tr18_robustness_never_calls_backtest_engine(db_session, monkeypatch):
    """AC-8/TR-18.1：稳健性只读快照/基准，BacktestEngine.run 零调用。"""
    from core.engine import backtest_engine
    monkeypatch.setattr(svc, "_MARKET_REGIME_MIN_DAYS", 10)
    rec, ps = _seed_record(db_session)
    _mr_seed_snapshots(db_session, rec, ps)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    monkeypatch.setattr(
        svc, "TQData",
        lambda: _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)}))
    run_mock = MagicMock(side_effect=AssertionError("稳健性分析禁止触发回测重跑"))
    monkeypatch.setattr(backtest_engine.BacktestEngine, "run", run_mock)

    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "completed"
    payload = json.loads(
        db_session.query(BacktestMarketRegimeAnalysis)
        .filter_by(backtest_record_id=rec.id).one().payload_json)
    rob = payload["robustness"]
    assert rob["status"] == "ok"
    assert "half_year_matrix" in rob and "rolling" in rob
    assert "longest_loss_window" in rob and "benchmark_sensitivity" in rob
    assert run_mock.call_count == 0


def test_recompute_market_regime_without_snapshots_returns_failed(db_session):
    rec, _ = _seed_record(db_session)
    out = svc.recompute_market_regime(db_session, rec.id)
    assert out["status"] == "failed"
    assert "无组合日快照" in out["error"]


def test_recompute_market_regime_missing_record_returns_none(db_session):
    assert svc.recompute_market_regime(db_session, 9999) is None


def test_safe_compute_market_regime_swallows_and_marks_failed(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)

    def _boom(*a, **kw):
        raise RuntimeError("mr_boom")

    monkeypatch.setattr(svc, "compute_and_store_market_regime", _boom)
    row = svc.safe_compute_market_regime(
        db_session, rec.id, ps, [], [], date(2024, 1, 1), date(2024, 3, 31)
    )
    assert row is not None
    assert row.status == "failed"
    assert "mr_boom" in row.error


# ---------------------------------------------------------------------------
# recompute_evaluation：离线从 DB 快照/成交重算评估（老记录补基准相对指标）
# ---------------------------------------------------------------------------
def _seed_linear_snapshots(db, rec, ps, n_days=25):
    """25 日线性序列入库：rs=0.5*rb+0.0003，rb 循环 ±1%/±2%（同 evaluator 测试）。

    快照列仅 Numeric(15,2)，基准则放大到百万点级以压低 2 位小数舍入噪声
    （服务测试只验证接线，数学精度已在 evaluator 单测固化）。
    """
    from datetime import timedelta
    rb_seq = [0.01, -0.01, 0.02, -0.02]
    vs, vb = 100_000_000.0, 10_000_000.0
    for i in range(n_days):
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=date(2024, 1, 1) + timedelta(days=i),
            total_value=Decimal(str(round(vs, 2))),
            cash=Decimal("0"), market_value=Decimal(str(round(vs, 2))),
            benchmark_value=Decimal(str(round(vb, 2))),
        ))
        rb = rb_seq[i % 4]
        vs *= 1 + 0.5 * rb + 0.0003
        vb *= 1 + rb
    db.commit()


def test_recompute_evaluation_fills_relative_metrics(db_session):
    rec, ps = _seed_record(db_session)
    _seed_linear_snapshots(db_session, rec, ps)
    db_session.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=1, signal_name="", signal_type="OPEN",
        stock_code="000001.SZ", trade_type="BUY",
        price=Decimal("10"), quantity=1000, amount=Decimal("10000"),
        commission=Decimal("5"), stamp_duty=Decimal("0"),
        bar_time=datetime(2024, 1, 1, 10, 0),
    ))
    db_session.commit()

    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "ok"
    assert out["evaluations"]["beta"] == pytest.approx(0.5, abs=1e-3)
    assert out["evaluations"]["excess_annual_return"] == pytest.approx(0.0756, abs=2e-3)
    assert out["evaluations"]["up_capture_ratio"] == pytest.approx(0.52, abs=1e-2)
    assert out["evaluations"]["total_trades"] == 1
    # 重算必须注入基准序列：否则 benchmark_return 被覆盖为 0（快照里有基准值也被丢弃）
    snaps = (
        db_session.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=rec.id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date).all()
    )
    expected_bench = float(snaps[-1].benchmark_value / snaps[0].benchmark_value - 1)
    assert float(out["evaluations"]["benchmark_return"]) == pytest.approx(expected_bench, abs=1e-4)
    # 仅 1 笔 BUY、无 SELL → 成交 1 笔，平仓批次 0
    assert out["evaluations"]["closed_trades"] == 0

    row = db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rec.id, target_type="portfolio").one()
    assert float(row.beta) == pytest.approx(0.5, abs=1e-3)
    assert row.closed_trades == 0


def test_recompute_evaluation_updates_existing_row_in_place(db_session):
    rec, ps = _seed_record(db_session)
    _seed_linear_snapshots(db_session, rec, ps)
    # 老评估行：新指标列全 NULL（模拟老记录）
    db_session.add(BacktestEvaluation(
        backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
        total_return=Decimal("0.1"), beta=None,
    ))
    db_session.commit()

    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "ok"
    rows = db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rec.id, target_type="portfolio").all()
    assert len(rows) == 1  # upsert，不新增
    assert rows[0].beta == Decimal("0.5000")


def test_recompute_evaluation_migrates_first_day_returns(db_session):
    """旧快照首日 0/0 在显式重算后迁移到初始本金口径。"""
    rec, ps = _seed_record(db_session)
    for day, value in ((date(2024, 1, 2), 110000), (date(2024, 1, 3), 121000)):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=day, total_value=Decimal(str(value)),
            cash=Decimal("100000"), market_value=Decimal(str(value - 100000)),
            daily_return=Decimal("0"), cumulative_return=Decimal("0"),
        ))
    db_session.commit()

    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "ok"
    rows = db_session.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=rec.id, target_type="portfolio",
    ).order_by(BacktestDailySnapshot.snap_date).all()
    assert float(rows[0].daily_return) == pytest.approx(0.1)
    assert float(rows[0].cumulative_return) == pytest.approx(0.1)
    assert float(rows[1].cumulative_return) == pytest.approx(0.21)
    assert out["evaluations"]["total_return"] == pytest.approx(0.21)


def test_recompute_evaluation_none_for_missing_record(db_session):
    assert svc.recompute_evaluation(db_session, 9999) is None


def test_recompute_evaluation_failed_without_snapshots(db_session):
    rec, _ = _seed_record(db_session)
    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "failed"
    assert "快照不足" in out["error"]


def test_recompute_evaluation_reads_positions_json(db_session):
    """positions_json（仅新回测有）经重算进入 HHI / 最大单票权重。"""
    from datetime import timedelta
    rec, ps = _seed_record(db_session)
    for i in range(24):
        holdings = (
            [{"stock_code": "A", "market_value": 60000},
             {"stock_code": "B", "market_value": 40000}]
            if i % 2 == 0
            else [{"stock_code": "A", "market_value": 100000}]
        )
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=date(2024, 1, 1) + timedelta(days=i),
            total_value=Decimal("100000"),
            cash=Decimal("0"), market_value=Decimal("100000"),
            benchmark_value=Decimal("1000"),
            positions_json=json.dumps(holdings),
        ))
    db_session.commit()

    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "ok"
    assert out["evaluations"]["hhi"] == 0.76
    assert out["evaluations"]["max_single_weight"] == 1.0
    # 基准恒定 → 相对指标仍为 None（互不干扰）
    assert out["evaluations"]["beta"] is None


def test_json_safe_sanitizes_nonfinite_floats():
    """_json_safe：NaN/±Inf → None（嵌套 dict/list/tuple），有限值原样。"""
    from core.services.backtest_service import _json_safe
    bad = {"a": float("nan"), "b": [1.5, float("inf"), (float("-inf"), 2)],
           "c": {"d": float("nan")}, "e": "文本", "f": None, "g": 3}
    out = _json_safe(bad)
    assert out == {"a": None, "b": [1.5, None, [None, 2]],
                   "c": {"d": None}, "e": "文本", "f": None, "g": 3}
    # 清洗后可过 allow_nan=False 严格序列化
    json.dumps(_json_safe(bad), allow_nan=False)


def test_recompute_evaluation_fills_strategy_level_metrics(db_session):
    """策略层：老快照无 benchmark_value → 重算时按日注入组合基准值，相对指标补齐。

    覆盖 2026-09 截图问题：策略卡「基准相对/磨损仓位/路径质量」整组「—」，
    根因是策略层评估无基准数据。修复后重算可补（持仓结构仍依赖 positions_json）。
    """
    from datetime import timedelta
    rec, ps = _seed_record(db_session)
    _seed_linear_snapshots(db_session, rec, ps)
    # 策略层快照（sid=7）：无 benchmark_value（模拟老记录），净值同组合线性规律
    rb_seq = [0.01, -0.01, 0.02, -0.02]
    vs = 50_000_000.0
    for i in range(25):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="strategy", target_id=7,
            snap_date=date(2024, 1, 1) + timedelta(days=i),
            total_value=Decimal(str(round(vs, 2))),
            cash=Decimal("0"), market_value=Decimal(str(round(vs, 2))),
            benchmark_value=None,
        ))
        vs *= 1 + 0.5 * rb_seq[i % 4] + 0.0003
    db_session.commit()

    out = svc.recompute_evaluation(db_session, rec.id)
    assert out["status"] == "ok"
    srow = db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rec.id, target_type="strategy", target_id=7).one()
    # 注入组合基准后：beta≈0.5（与组合同规律），年化超额≈7.56%
    assert float(srow.beta) == pytest.approx(0.5, abs=1e-3)
    assert float(srow.excess_annual_return) == pytest.approx(0.0756, abs=2e-3)


def test_get_record_detail_includes_crisis_alpha(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    nav_pts = _ca_daily_points([0.0] + _CA_WEEKS_S)
    bm_pts = _ca_daily_points([0.0] + _CA_WEEKS_B)
    fake = _FakeIndexTQ({"000300.SH": _ca_decimal_frames(bm_pts)})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    svc.compute_and_store_crisis_alpha(
        db_session, rec.id, ps, _ca_snapshots(nav_pts),
        date(2024, 1, 1), date(2024, 3, 31),
    )
    detail = svc.get_record_detail(db_session, rec.id)
    ca = detail["crisis_alpha"]
    assert ca["status"] == "completed"
    assert ca["benchmark_code"] == "000300.SH"
    assert ca["data"]["n_weeks"] == 12
    assert "中证全指" in ca["skipped_benchmarks"]
    assert ca["computed_at"] is not None


def test_get_record_detail_crisis_alpha_is_null_without_row(db_session):
    rec, _ = _seed_record(db_session)
    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["crisis_alpha"] is None


def _seed_strategy_detail_pair(db):
    """组合 + 两条策略：sid=1 有成交有持仓；sid=2 全程 0 成交 0 持仓。

    策略级 total_value 按引擎口径 = 本策略持股市值 + 组合现金 × 50%：
    sid=2 的净值因此随组合现金 5万→1万→5万 起落（正是 ±100% 锯齿的数据形态）。
    """
    rec, ps = _seed_record(db)
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    port = [(100000, 100000, 0), (100000, 20000, 80000), (100000, 100000, 0)]
    live = [(50000, 50000, 0), (90000, 10000, 80000), (50000, 50000, 0)]
    dead = [(50000, 50000, 0), (10000, 10000, 0), (50000, 50000, 0)]
    for d, (tv, cash, mv) in zip(days, port):
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(tv)), cash=Decimal(str(cash)),
            market_value=Decimal(str(mv)), benchmark_value=Decimal("2000")))
    for sid, series in ((1, live), (2, dead)):
        for d, (tv, cash, mv) in zip(days, series):
            db.add(BacktestDailySnapshot(
                backtest_record_id=rec.id, target_type="strategy", target_id=sid,
                snap_date=d, total_value=Decimal(str(tv)), cash=Decimal(str(cash)),
                market_value=Decimal(str(mv))))
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=1, signal_name="open_sig",
        signal_type="OPEN", stock_code="000001.SZ", trade_type="BUY",
        price=Decimal("10"), quantity=1000, amount=Decimal("10000"),
        commission=Decimal("5"), stamp_duty=Decimal("0"),
        bar_time=datetime(2024, 1, 3, 10, 0)))
    db.add(BacktestEvaluation(
        backtest_record_id=rec.id, target_type="strategy", target_id=1,
        total_return=Decimal("0.12"), annual_return=Decimal("0.30"),
        volatility=Decimal("0.33"), max_drawdown=Decimal("0.05"),
        sharpe_ratio=Decimal("0.9"), total_trades=1, win_rate=Decimal("1")))
    # 0 成交策略落库的指标：均由现金分摊噪声派生（实测同型：波动率 769、回撤 99.99%）
    db.add(BacktestEvaluation(
        backtest_record_id=rec.id, target_type="strategy", target_id=2,
        total_return=Decimal("-0.5214"), annual_return=Decimal("-0.7275"),
        volatility=Decimal("769.0118"), max_drawdown=Decimal("0.9999"),
        beta=Decimal("124.66"), total_trades=0))
    db.commit()
    return rec, ps


def test_detail_drops_metrics_and_curve_for_zero_trade_strategy(db_session):
    """0 成交且无持仓的策略：曲线缺席、指标全空（前端「—」）；有成交策略逐位不变。"""
    rec, _ps = _seed_strategy_detail_pair(db_session)
    detail = svc.get_record_detail(db_session, rec.id)

    curves = {c["strategy_id"]: c for c in detail["strategy_snapshots"]}
    assert 1 in curves and 2 not in curves
    assert len(curves[1]["curve"]) == 3

    evals = {e["strategy_id"]: e for e in detail["strategy_evaluations"]}
    dead = evals[2]
    assert dead["strategy_name"]  # 卡片保留，只清指标
    assert dead["no_equity_curve"] is True
    for f in svc._EVALUATION_FIELDS:
        assert dead[f] is None, f

    # 有成交策略：沿用落库值，修复前后逐位一致
    live = evals[1]
    assert live["total_return"] == 0.12
    assert live["annual_return"] == 0.30
    assert live["volatility"] == 0.33
    assert live["max_drawdown"] == 0.05
    assert live["sharpe_ratio"] == 0.9
    assert live["total_trades"] == 1
    assert "no_equity_curve" not in live

    # 勾稽仍用全量曲线，不能因隐藏展示曲线而误报「策略净值之和 ≠ 组合净值」
    checks = {c["key"]: c for c in detail["reconciliation"]["checks"]}
    assert checks["strategy_sum"]["passed"] is not False


def test_detail_keeps_cash_only_strategy_with_trades(db_session):
    """有成交但每日 market_value 均为 0 的策略仍是真实权益，不能被当作零成交剔除。"""
    rec, _ps = _seed_record(db_session)
    for d in (date(2024, 1, 2), date(2024, 1, 3)):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="strategy", target_id=3,
            snap_date=d, total_value=Decimal("50000"), cash=Decimal("50000"),
            market_value=Decimal("0")))
    db_session.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=3, signal_name="open_sig",
        signal_type="OPEN", stock_code="000001.SZ", trade_type="BUY",
        price=Decimal("10"), quantity=1000, amount=Decimal("10000"),
        commission=Decimal("5"), stamp_duty=Decimal("0"),
        bar_time=datetime(2024, 1, 2, 10, 0)))
    db_session.add(BacktestEvaluation(
        backtest_record_id=rec.id, target_type="strategy", target_id=3,
        total_return=Decimal("0.01"), volatility=Decimal("0.2"), total_trades=1))
    db_session.commit()

    detail = svc.get_record_detail(db_session, rec.id)
    curves = {c["strategy_id"]: c for c in detail["strategy_snapshots"]}
    assert 3 in curves and len(curves[3]["curve"]) == 2
    evals = {e["strategy_id"]: e for e in detail["strategy_evaluations"]}
    assert evals[3]["total_return"] == 0.01
    assert evals[3]["volatility"] == 0.2
    assert "no_equity_curve" not in evals[3]


def test_detail_oos_refreshed_from_later_walk_forward(db_session):
    """回测完成时未跑 WF（validation.oos 冻结为 None）→ 之后补跑 WF，
    详情页必须显示该 WF 结果，而不是永久"未执行"。"""
    from core.models import WalkForwardRun
    rec, ps = _seed_record(db_session)
    rec.validation_json = json.dumps(
        {"capacity": [], "crisis": [], "oos": None}, ensure_ascii=False)
    wf = WalkForwardRun(
        portfolio_strategy_id=ps.id, name="成长组合-WF",
        start_date=date(2021, 1, 1), end_date=date(2025, 1, 1),
        train_years=3, test_years=1, oos_gate_min_ratio=Decimal("0.5"),
        status="completed",
        summary_json=json.dumps(
            {"windows_passed": "2/2", "overall_pass": True}, ensure_ascii=False),
    )
    db_session.add(wf)
    db_session.commit()

    detail = svc.get_record_detail(db_session, rec.id)
    oos = detail["record"]["validation"]["oos"]
    assert oos is not None
    assert oos["run_id"] == wf.id
    assert oos["windows_passed"] == "2/2"
    assert oos["overall_pass"] is True


def test_get_record_detail_exposes_data_fingerprint(db_session):
    """P1-5：params_snapshot['data'] 序列化为详情 data_fingerprint（只增字段）。"""
    rec, _ps = _seed_record(db_session)
    rec.params_snapshot = json.dumps({
        "data": {
            "version": "data_fingerprint_v1",
            "window": {"start": "2024-01-01", "end": "2024-03-31"},
            "codes": 2, "hash": "abc123",
            "per_code": {"000001.SZ": {"1d": {
                "bars": 10, "first": "2024-01-02", "last": "2024-01-16"}}},
        },
    }, ensure_ascii=False)
    db_session.commit()
    detail = svc.get_record_detail(db_session, rec.id)
    fp = detail["data_fingerprint"]
    assert fp["hash"] == "abc123"
    assert fp["codes"] == 2
    assert fp["per_code"]["000001.SZ"]["1d"]["bars"] == 10


def test_get_record_detail_data_fingerprint_none_for_old_record(db_session):
    """老记录缺 data 键 → None（前端隐藏对比视图，不报错）。"""
    rec, _ps = _seed_record(db_session)
    rec.params_snapshot = json.dumps({"dividend_mode": "exact"},
                                     ensure_ascii=False)
    db_session.commit()
    assert svc.get_record_detail(db_session, rec.id)["data_fingerprint"] is None


def test_detail_oos_ignores_running_walk_forward(db_session):
    """仅有 running 的 WF 时不得当作已完成样本外结果注入。"""
    from core.models import WalkForwardRun
    rec, ps = _seed_record(db_session)
    rec.validation_json = json.dumps(
        {"capacity": [], "crisis": [], "oos": None}, ensure_ascii=False)
    db_session.add(WalkForwardRun(
        portfolio_strategy_id=ps.id, name="进行中WF",
        start_date=date(2021, 1, 1), end_date=date(2025, 1, 1),
        train_years=3, test_years=1, oos_gate_min_ratio=Decimal("0.5"),
        status="running",
    ))
    db_session.commit()

    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["record"]["validation"]["oos"] is None


_SNAPSHOT_KEYS = {
    "benchmark_index", "initial_capital", "max_drawdown", "daily_loss_limit",
    "max_holdings", "min_commission", "buy_commission_rate",
    "sell_commission_rate", "stamp_duty_rate", "transfer_fee_rate", "slippage", "trading_session",
    # 组合多池（2026-12-17）：冻结完整池集合，单池组合=[stock_pool_id]
    "stock_pool_id", "stock_pool_ids", "dividend_mode", "position_sizing",
    "price_limit_check_enabled", "volume_limit_enabled", "volume_limit_ratio",
    "adaptive_slippage_enabled", "slippage_impact_coef",
    "cash_enhance_enabled", "cash_enhance_equity_threshold",
    "cash_enhance_position_ratio_threshold", "equity_cap",
    # 层 2（2026-11-19）：上限处理模式（cap 默认 / distribute 日终出金）
    "equity_cap_mode",
    # 层 1（2026-11-19，v3 2026-12-27）：容量模型版本（v1 旧口径 / v3-sqrt-…）
    "capacity_model_version",
    "fee_reserve_enabled",
    "bond_t0_enabled", "bond_lot_enabled",
    "daily_close_peak_enabled",
    "daily_loss_basis",
    # 回测退出模式（run 级）：默认 live，老记录缺键=live
    "exit_mode", "time_stop_bars",
    # 每日参与率 + 跨日累积（2026-12-23，默认关闭）：冻结 5 个参数与是否启用
    "participation",
    # 风控卖出后冷静期（修复 5，PortfolioStrategy 列自动进快照）
    "risk_cooldown_days",
    # 取数窗口起点（复权基准同源确认用）
    "data_start_date",
    # 2026-11-16 P1：口径版本 + 策略级参数 + 池成分冻结（纯 JSON，不加表列）
    "no_trade_bar_policy", "stamp_duty_segments", "fee_threshold_basis",
    "strategies", "stock_pool_codes",
    # 市场多空门控（2026-11-18）：未启用时只冻结开关位
    "market_gate_enabled",
    # E3 门控维度扩展（2026-11-18，默认值=旧语义，列自动进快照）
    "market_gate_indices", "market_gate_vote_mode",
    "market_gate_strength_threshold", "market_gate_bear_reduce_ratio",
    # D4 熔断处置动作（2026-11-18）：触发后卖出行为口径
    "breaker_action",
    # 公司行为（2026-11-18，J1/J2）：未启用时写显式否定值（区分关闭与旧记录缺键）
    "corporate_actions",
    # 时点股票池（J7）+ 执行档位（N1，2026-11-18）：未启用/legacy 时同样写块
    "pool_timeline", "execution",
    # 流动性口径（2026-11-19）：prev5d_avg=前 5 日均量（无前视）；旧记录缺键=same_day_bar
    # 来源（2026-12-05）：run/portfolio/default，审计口径来自哪里
    "liquidity_caliber", "liquidity_caliber_source",
    # 自适应滑点分母口径（2026-12-05）与来源；旧记录缺键=same_day_bar
    "slippage_caliber", "slippage_caliber_source",
    # 回测/实盘桥复权口径冻结（J3，21c011d）：始终写块，含版本与 aligned_with_live
    "price_caliber",
    # 名额分配口径（P0，2026-12-07）：mode+seed+版本，旧记录缺键=旧口径
    "open_rank",
    # 成交端金额复核口径（2026-12-08）：单笔上限/单仓预算改按成交价重算整手股数
    "fill_amount_cap_version",
    # 随机滑点（可选压力测试增量，2026-12-09）：0bps=关闭，旧记录缺键按关闭解释
    "stochastic_slippage_version", "stochastic_slippage_bps", "stochastic_seed",
    # 成交金额/费用到分入账（2026-12-14）：旧记录缺键=未舍入口径
    "fee_rounding_version",
    # 成本口径来源（2026-12-24）：费用预留/自适应滑点/成交量约束的生效值 + 来源
    # （run/portfolio/default）与入口（single/walk_forward/param_perturb），
    # 旧记录缺该键=口径未标注。
    "cost_caliber",
}

_NO_TRADES_RESULT = {
    "trades": [], "snapshots": [], "evaluations": {},
    "strategy_snapshots": {}, "strategy_evaluations": {},
}


def _patch_data_layer(monkeypatch, result=None):
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, start, end, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    monkeypatch.setattr(svc, "safe_compute_market_regime", lambda *a, **kw: None)
    if result is not None:
        monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: result)


def _seed_ca_daily_snapshots(db, rec, ps, points):
    for d, v in points.items():
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(round(v, 2))),
            cash=Decimal("0"), market_value=Decimal("0"),
        ))
    db.commit()


def _seed_stored_ca_row(db, rec, code, name):
    db.add(BacktestCrisisAlpha(
        backtest_record_id=rec.id, benchmark_code=code, benchmark_name=name,
        status="completed", skipped_benchmarks_json="[]", payload_json=None,
        computed_at=datetime(2026, 1, 2, 3, 4, 5),
    ))
    db.commit()


def test_run_backtest_writes_params_snapshot(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    rid = svc.run_backtest(db_session, ps, _req(name="snap"))["record_id"]
    rec = db_session.get(BacktestRecord, rid)
    assert rec.params_snapshot is not None
    data = json.loads(rec.params_snapshot)
    assert data["benchmark_index"] == ps.benchmark_index == "000300.SH"


def test_params_snapshot_round_trips_source_attributes(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    rid = svc.run_backtest(db_session, ps, _req(name="snap_rt"))["record_id"]
    data = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    expected_keys = set(_SNAPSHOT_KEYS)
    if "capital_pool" in data:
        # 0021 A5：总开关开启时 params_snapshot 冻结资金池版本块；
        # config.yaml 属部署配置，测试需同时兼容开启/关闭两种状态。
        expected_keys.add("capital_pool")
    if "data" in data:
        # P1-5：回测快照并入数据指纹块（每票末根/行数/区间摘要 hash）。
        expected_keys.add("data")
    assert set(data) == expected_keys
    # 默认不选新口径：写入 same_day_bar（与改动前一致，禁止默认走 prev5d）
    assert data["liquidity_caliber"] == "same_day_bar"
    assert data["liquidity_caliber_source"] == "default"
    assert data["slippage_caliber"] == "same_day_bar"
    assert data["slippage_caliber_source"] == "default"
    assert data["benchmark_index"] == ps.benchmark_index
    assert data["stock_pool_ids"] == [ps.stock_pool_id]  # 单池组合回落主池
    assert data["trading_session"] == ps.trading_session
    assert int(data["max_holdings"]) == ps.max_holdings
    assert int(data["stock_pool_id"]) == ps.stock_pool_id
    assert Decimal(data["initial_capital"]) == ps.initial_capital
    assert Decimal(data["max_drawdown"]) == ps.max_drawdown
    assert Decimal(data["daily_loss_limit"]) == ps.daily_loss_limit
    assert Decimal(data["min_commission"]) == ps.min_commission
    assert Decimal(data["buy_commission_rate"]) == ps.buy_commission_rate
    assert Decimal(data["sell_commission_rate"]) == ps.sell_commission_rate
    assert Decimal(data["stamp_duty_rate"]) == ps.stamp_duty_rate
    assert Decimal(data["slippage"]) == ps.slippage
    assert data["position_sizing"] == ps.position_sizing
    assert data["price_limit_check_enabled"] == ps.price_limit_check_enabled
    assert data["volume_limit_enabled"] == ps.volume_limit_enabled
    assert Decimal(data["volume_limit_ratio"]) == ps.volume_limit_ratio
    assert data["cash_enhance_enabled"] == ps.cash_enhance_enabled
    assert (data["cash_enhance_equity_threshold"]
            == (str(ps.cash_enhance_equity_threshold)
                if ps.cash_enhance_equity_threshold is not None else None))
    assert (data["cash_enhance_position_ratio_threshold"]
            == (str(ps.cash_enhance_position_ratio_threshold)
                if ps.cash_enhance_position_ratio_threshold is not None else None))
    assert (data["equity_cap"]
            == (str(ps.equity_cap) if ps.equity_cap is not None else None))
    assert json.dumps(data, allow_nan=False)


def test_liquidity_caliber_opt_in_prev5d_reaches_engine_and_snapshot(
        db_session, monkeypatch):
    """显式选择 prev5d_avg：run_options 下传引擎，快照写新口径（默认路径不变）。"""
    ps, _ = _seed(db_session)
    captured = {}

    def _fake_run(self, portfolio, **kw):
        captured.update(kw)
        return _NO_TRADES_RESULT

    _patch_data_layer(monkeypatch)
    monkeypatch.setattr(svc.BacktestEngine, "run", _fake_run)
    rid = svc.run_backtest(
        db_session, ps, _req(name="snap_prev5d", liquidity_caliber="prev5d_avg")
    )["record_id"]
    data = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert data["liquidity_caliber"] == "prev5d_avg"
    assert (captured.get("run_options") or {}).get("liquidity_caliber") == "prev5d_avg"


def test_liquidity_caliber_invalid_value_falls_back_to_default(
        db_session, monkeypatch):
    """非法口径值不改变默认行为：按 same_day_bar 处理并写快照。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    rid = svc.run_backtest(
        db_session, ps, _req(name="snap_bad_caliber", liquidity_caliber="bogus")
    )["record_id"]
    data = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert data["liquidity_caliber"] == "same_day_bar"


def test_run_backtest_fee_reserve_and_adaptive_slippage_run_level_wiring(db_session, monkeypatch):
    """run 级可选开关接线：fee_reserve_enabled / adaptive_slippage 覆盖装配进
    portfolio，且快照冻结生效值。默认不传 → 用组合默认（行为不变）。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["fee_reserve"] = portfolio.fee_reserve_enabled
        seen["adaptive"] = portfolio.adaptive_slippage_enabled
        seen["coef"] = portfolio.slippage_impact_coef
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    # 显式开启 + 覆盖
    rid = svc.run_backtest(
        db_session, ps,
        _req(fee_reserve_enabled=True, adaptive_slippage_enabled=True,
             slippage_impact_coef=0.25))["record_id"]
    assert seen["fee_reserve"] is True
    assert seen["adaptive"] is True
    assert seen["coef"] == Decimal("0.25")
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert snap["fee_reserve_enabled"] is True
    assert snap["adaptive_slippage_enabled"] is True
    assert Decimal(snap["slippage_impact_coef"]) == Decimal("0.25")

    # 不传 → 用组合默认（2026-12-22 起 adaptive_slippage 组合级默认开启）
    seen2 = {}

    def _capture2(self, portfolio, **kw):
        seen2["fee_reserve"] = portfolio.fee_reserve_enabled
        seen2["adaptive"] = portfolio.adaptive_slippage_enabled
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture2)
    svc.run_backtest(db_session, ps, _req())
    assert seen2["fee_reserve"] is False
    assert seen2["adaptive"] is True


def test_run_backtest_execution_snapshot_reflects_run_overrides(db_session, monkeypatch):
    """2026-12-18：profile=legacy 但 run 级覆盖开了成交量/自适应滑点时，
    params_snapshot.execution 必须写实际生效开关（不再只写全关的 legacy 档）。
    撮合行为不变：这里只校验快照与 Portfolio 装配值，不改引擎入参语义。
    """
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["volume"] = portfolio.volume_limit_enabled
        seen["ratio"] = portfolio.volume_limit_ratio
        seen["adaptive"] = portfolio.adaptive_slippage_enabled
        seen["peak"] = kw.get("daily_close_peak_enabled")
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    rid = svc.run_backtest(
        db_session, ps,
        _req(volume_limit_enabled=True, volume_limit_ratio=0.05,
             adaptive_slippage_enabled=True, daily_close_peak_enabled=False),
    )["record_id"]
    assert seen["volume"] is True
    assert seen["ratio"] == Decimal("0.05")
    assert seen["adaptive"] is True
    assert seen["peak"] is False
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    exe = snap["execution"]
    assert exe["profile"] == "legacy"  # 档位名不变，partial_fill/first_bar 仍关
    assert exe["partial_fill_enabled"] is False
    assert exe["first_bar_no_fill"] is False
    assert exe["volume_limit_enabled"] is True
    assert exe["adaptive_slippage_enabled"] is True
    assert exe["daily_close_peak_enabled"] is False
    assert Decimal(exe["volume_limit_ratio"]) == Decimal("0.05")
    assert "volume_limit_enabled" in exe["effective_flags"]
    assert "adaptive_slippage_enabled" in exe["effective_flags"]


def test_run_backtest_realistic_profile_keeps_explicit_run_overrides(db_session, monkeypatch):
    """2026-12-23（死链修复）：realistic 档只补「调用方未显式下发」的字段。

    原实现无条件把 run 级 volume/adaptive 改成 True/0.10 → 弹窗显式下发的
    3% 或关闭态被静默丢弃。本用例锁死新语义：显式值原样生效，且快照不写
    profile_defaults_applied（三个字段都由调用方给出）。
    """
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["volume"] = portfolio.volume_limit_enabled
        seen["ratio"] = portfolio.volume_limit_ratio
        seen["adaptive"] = portfolio.adaptive_slippage_enabled
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    rid = svc.run_backtest(
        db_session, ps,
        _req(execution_profile="realistic", volume_limit_enabled=True,
             volume_limit_ratio=0.03, adaptive_slippage_enabled=False),
    )["record_id"]

    assert seen["volume"] is True
    assert seen["ratio"] == Decimal("0.03")
    assert seen["adaptive"] is False
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert Decimal(snap["volume_limit_ratio"]) == Decimal("0.03")
    assert snap["volume_limit_enabled"] is True
    assert snap["adaptive_slippage_enabled"] is False
    assert "profile_defaults_applied" not in snap


def test_run_backtest_realistic_profile_fills_only_omitted_fields(db_session, monkeypatch):
    """realistic 档对未下发的字段仍补默认（True / 0.10 / 自适应开），并写快照清单。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["volume"] = portfolio.volume_limit_enabled
        seen["ratio"] = portfolio.volume_limit_ratio
        seen["adaptive"] = portfolio.adaptive_slippage_enabled
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    rid = svc.run_backtest(
        db_session, ps, _req(execution_profile="realistic"))["record_id"]

    assert seen["volume"] is True
    assert seen["ratio"] == Decimal("0.10")
    assert seen["adaptive"] is True
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert snap["profile_defaults_applied"] == [
        "adaptive_slippage_enabled", "volume_limit_enabled", "volume_limit_ratio"]


def test_run_backtest_daily_close_peak_flag_wiring(db_session, monkeypatch):
    """日末 peak 保护 run 级开关：透传引擎并冻结入 params_snapshot；默认关。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["daily_close_peak"] = kw.get("daily_close_peak_enabled")
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    rid = svc.run_backtest(
        db_session, ps, _req(daily_close_peak_enabled=True)
    )["record_id"]
    assert seen["daily_close_peak"] is True
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert snap["daily_close_peak_enabled"] is True

    svc.run_backtest(db_session, ps, _req())
    assert seen["daily_close_peak"] is False


def test_run_backtest_bond_switches_run_level_wiring(db_session, monkeypatch):
    """可转债 run 级可选开关（bond_t0_enabled / bond_lot_enabled）装配进 portfolio
    并冻结入 params_snapshot；默认不传 → False（行为不变）。"""
    ps, _ = _seed(db_session)
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    seen = {}

    def _capture(self, portfolio, **kw):
        seen["t0"] = portfolio.bond_t0_enabled
        seen["lot"] = portfolio.bond_lot_enabled
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture)
    rid = svc.run_backtest(
        db_session, ps, _req(bond_t0_enabled=True, bond_lot_enabled=True)
    )["record_id"]
    assert seen["t0"] is True
    assert seen["lot"] is True
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert snap["bond_t0_enabled"] is True
    assert snap["bond_lot_enabled"] is True

    seen2 = {}

    def _capture2(self, portfolio, **kw):
        seen2["t0"] = portfolio.bond_t0_enabled
        seen2["lot"] = portfolio.bond_lot_enabled
        return _NO_TRADES_RESULT

    monkeypatch.setattr(svc.BacktestEngine, "run", _capture2)
    svc.run_backtest(db_session, ps, _req())
    assert seen2["t0"] is False
    assert seen2["lot"] is False


def _trade(amount, code="000001.SZ"):
    return SimpleNamespace(stock_code=code, amount=Decimal(str(amount)))


def _low_volume_klines():
    """容量预警用例专用：把成交量压回 1000 股，构造「单笔接近 ADV」的极端组合。"""
    klines = _mock_klines()
    df = klines["000001.SZ"]["1d"].with_columns(pl.lit(1000).alias("Volume"))
    return {"000001.SZ": {"1d": df}}


def test_capacity_warning_fires_when_single_trade_exceeds_adv():
    """单笔成交 ≥30% 该股日均成交额 → 容量预警（动态且未设 cap → 附建议）。

    _low_volume_klines: 000001.SZ 日均成交额 = mean(1000股×Close) ≈ 9433 元；
    单笔 50 万 = 远大于 30% → 触发预警 + 建议。"""
    klines = _low_volume_klines()
    trades = [_trade(500_000), _trade(20_000)]
    warns = svc.build_capacity_warnings(trades, klines, {}, "dynamic", None)
    assert any("容量预警" in w for w in warns)
    assert any("equity_cap" in w for w in warns)  # 动态未设 cap → 建议


def test_capacity_warning_silent_when_trades_small():
    """单笔远小于日均成交额 → 无容量预警。

    _mock_klines Volume 单位为股：ADV = mean(1000×10.2, 1000×9, 1000×9.1) ≈ 9433 元；
    单笔 2000/1000 元 < 30% → 不触发。"""
    klines = _mock_klines()
    trades = [_trade(2_000), _trade(1_000)]
    warns = svc.build_capacity_warnings(trades, klines, {}, "dynamic", None)
    assert warns == []


def test_capacity_warning_concentration_on_max_single_weight():
    """max_single_weight > 25% → 集中度预警；设了 equity_cap → 不再附建议。"""
    klines = _mock_klines()
    trades = [_trade(50_000)]
    warns = svc.build_capacity_warnings(
        trades, klines, {"max_single_weight": 0.31}, "dynamic", None)
    assert any("集中度预警" in w for w in warns)
    # 已设 equity_cap：仍有集中度预警，但不再附"建议设置 equity_cap"
    warns2 = svc.build_capacity_warnings(
        trades, klines, {"max_single_weight": 0.31}, "dynamic", 50_000_000)
    assert any("集中度预警" in w for w in warns2)
    assert not any("equity_cap" in w for w in warns2)


def test_capacity_warning_uses_volume_close_for_adv():
    """ADV 用 量(股)×价(元)（TQ 单位实测：Volume=股、Amount=万元），
    不再把 Amount 当元直接算（那会小 10000 倍导致虚高预警）。

    Volume=1000 股 × Close=10 → 日均成交额 1 万元；单笔 5000 元 = 50% → 触发。
    若误用 Amount(万元=100000) 当元 → 5% 不触发，可区分。"""
    df = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30), datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10"), Decimal("10")],
        "High": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Low": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Close": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Volume": [1000, 1000, 1000],
        "Amount": [Decimal("100000"), Decimal("100000"), Decimal("100000")],
    })
    klines = {"000001.SZ": {"1d": df}}
    warns = svc.build_capacity_warnings([_trade(5_000)], klines, {}, "dynamic", None)
    assert any("容量预警" in w for w in warns)
    assert any("5,000 元" in w and "1.0 万" in w for w in warns)


def test_capacity_warning_no_suggestion_for_fixed_sizing():
    """fixed 仓位（不随净值放大）→ 命中预警但不附 equity_cap 建议。"""
    klines = _low_volume_klines()
    trades = [_trade(500_000)]
    warns = svc.build_capacity_warnings(trades, klines, {}, "fixed", None)
    assert any("容量预警" in w for w in warns)
    assert not any("equity_cap" in w for w in warns)


def _adv_klines(days, volumes, close=10.0):
    return {"000001.SZ": {"1d": pl.DataFrame({
        "datetime": [datetime.combine(d, datetime.min.time()) for d in days],
        "Close": [Decimal(str(close))] * len(days),
        "Volume": volumes,
    })}}


def test_capacity_adv_uses_previous_20_trading_days_only():
    """ADV = 成交日之前最近 20 个交易日日均成交额（不含当日、不用全期均值）。

    30 个交易日：前 9 天放巨量 10 万/天，后 21 天 1000/天；成交日在最后一天、
    当日故意放天量 1000 万（若含当日会被抬到失真）。前 20 日窗口 = 第 10~29 天
    （索引 9~28）全部 1000/天 → ADV=1000，成交 1500 → 150%（触发预警）。
    若用全期均值 30700 → 4.9%（漏报），可区分。
    """
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    volumes = [10_000] * 9 + [100] * 20 + [1_000_000]  # Close=10 → 金额 10万/1000/1000万
    klines = _adv_klines(days, volumes, close=10.0)
    trade = SimpleNamespace(
        stock_code="000001.SZ", amount=Decimal("1500"), trade_type="BUY",
        bar_time=datetime.combine(days[-1], datetime.min.time()))
    adv = svc.build_capacity_profile([trade], klines, {})["adv"]
    assert adv is not None
    assert adv["adv"] == pytest.approx(1000.0)
    assert adv["ratio"] == pytest.approx(1.5)
    assert adv["hit"] is True
    assert adv["caliber"] == "prev20d_rolling"
    assert adv["window_days"] == 20


def test_capacity_adv_skips_trade_without_prior_history():
    """首日成交（成交日前无行情）→ 不使用未来数据，该笔不参与 ADV（adv=None）。"""
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(5)]
    klines = _adv_klines(days, [100] * 5, close=10.0)
    trade = SimpleNamespace(
        stock_code="000001.SZ", amount=Decimal("1500"), trade_type="BUY",
        bar_time=datetime.combine(days[0], datetime.min.time()))
    assert svc.build_capacity_profile([trade], klines, {})["adv"] is None


def _snap(d, total, cash=Decimal("0"), bench=None):
    return {"snap_date": d, "total_value": Decimal(str(total)),
            "cash": Decimal(str(cash)), "benchmark_value": bench}


def test_build_crisis_verification_defensive_verdicts():
    """危机防御判定：窗口内正收益 → defensive；负收益但高现金 → defensive。"""
    snaps = [
        _snap(date(2018, 1, 2), 100, 40, 3000),   # 2018 窗口前
        _snap(date(2018, 2, 1), 105, 90, 2900),  # 窗口内涨、高现金
        _snap(date(2018, 6, 1), 108, 100, 2600),
        _snap(date(2018, 12, 28), 130, 120, 2200),
    ]
    crisis = svc.build_crisis_verification(snaps)
    w2018 = [c for c in crisis if c["key"] == "2018_tradewar"]
    assert len(w2018) == 1
    assert w2018[0]["strategy_return"] > 0
    assert w2018[0]["verdict"] == "defensive"


def test_build_crisis_verification_exposed_when_low_cash_loss():
    """窗口内负收益且现金占比低 → exposed。"""
    snaps = [
        _snap(date(2020, 1, 2), 100, 5, 4000),
        _snap(date(2020, 2, 3), 90, 5, 3600),   # 跌 10%，现金仅 5%
        _snap(date(2020, 3, 31), 85, 5, 3400),
    ]
    crisis = svc.build_crisis_verification(snaps)
    w = [c for c in crisis if c["key"] == "2020_covid"][0]
    assert w["strategy_return"] < 0
    assert w["min_cash_ratio"] < 0.70
    assert w["verdict"] == "exposed"


def test_crisis_windows_tightened_boundaries():
    """窗口收紧（去恢复期稀释）：2020 止于 3 月、23-24 起于 1 月、2025 止于 4 月。"""
    span = {w["key"]: (w["start"], w["end"]) for w in svc.CRISIS_WINDOWS}
    assert span["2020_covid"] == ("2020-01-01", "2020-03-31")
    assert span["2024_liquidity"] == ("2024-01-01", "2024-02-29")
    assert span["2025_tradewar"] == ("2025-04-01", "2025-04-30")


def test_crisis_window_excludes_recovery_tail():
    """恢复期快照不参与窗口计算：2020-04 反弹不得把 exposed 翻成 defensive。"""
    snaps = [
        _snap(date(2020, 1, 2), 100, 5, 4000),
        _snap(date(2020, 3, 31), 85, 5, 3400),   # 急跌 -15%，现金 5%
        _snap(date(2020, 4, 30), 105, 5, 3600),  # 4 月修复（旧窗口纳入 → +5% 防御）
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2020_covid"][0]
    assert w["end"] == "2020-03-31"
    assert w["strategy_return"] < 0
    assert w["verdict"] == "exposed"


def test_crisis_window_excludes_pre_shock_drift():
    """23-24 流动性危机窗口自 2024-01-01 起：11-12 月阴跌漂移不进窗。"""
    snaps = [
        _snap(date(2023, 11, 15), 100, 20, 3500),  # 旧窗口起点（阴跌漂移）
        _snap(date(2023, 12, 29), 108, 20, 3580),  # 年末反弹
        _snap(date(2024, 1, 31), 105, 10, 3450),   # 1 月微盘崩
        _snap(date(2024, 2, 8), 101, 10, 3390),    # 雪球/DMA 去杠杆底部
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2024_liquidity"][0]
    assert w["start"] == "2024-01-01"
    # 新窗 108→101 = -6.5% exposed；旧窗 100→101 = +1% 防御（稀释）
    assert w["strategy_return"] < 0
    assert w["verdict"] == "exposed"


def test_crisis_window_excludes_v_shaped_recovery():
    """2025 贸易战窗口止于 04-30：5-7 月 V 型反弹不进窗（急跌单月即危机）。"""
    snaps = [
        _snap(date(2025, 3, 31), 100, 30, 3900),
        _snap(date(2025, 4, 7), 92, 60, 3620),    # 关税暴跌日
        _snap(date(2025, 4, 30), 94, 55, 3700),
        _snap(date(2025, 7, 31), 112, 30, 4080),  # 反弹新高（旧窗口纳入 → +12% 防御）
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2025_tradewar"][0]
    assert w["end"] == "2025-04-30"
    assert w["strategy_return"] < 0
    assert w["verdict"] == "exposed"


def test_crisis_outperform_benchmark_counts_as_defensive():
    """危机中亏损但显著跑赢基准（≥5pp）且现金不高 → defensive（相对口径兜底）。

    benchmark_return 为窗口内首末日比值：3800→3300 = -13.2%，
    策略 -6% → 跑赢 7.2pp ≥ 5pp。"""
    snaps = [
        _snap(date(2017, 12, 29), 100, 50, 4000),
        _snap(date(2018, 6, 1), 95, 50, 3800),
        _snap(date(2018, 12, 28), 94, 45, 3300),
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2018_tradewar"][0]
    assert w["strategy_return"] < 0
    assert w["min_cash_ratio"] < 0.70
    assert w["verdict"] == "defensive"
    assert "跑赢" in w["reason"]


def test_crisis_benchmark_requires_matching_endpoints():
    """危机窗口首日缺基准时，不能用剩余首末值拼出基准收益。"""
    snaps = [
        _snap(date(2023, 12, 29), 100, 20, None),  # 实际基期缺基准
        _snap(date(2024, 1, 2), 90, 20, 900),
        _snap(date(2024, 1, 31), 80, 20, 990),
    ]
    row = next(r for r in svc.build_crisis_verification(snaps) if r["key"] == "2024_liquidity")
    assert row["strategy_return"] == pytest.approx(-0.2)
    assert row["benchmark_return"] is None


def test_crisis_windows_supplemented_from_2008():
    """补充 2008 起标志性危机窗口（部分回测区间可早至 2008）。"""
    span = {w["key"]: (w["start"], w["end"]) for w in svc.CRISIS_WINDOWS}
    assert span["2008_gfc"] == ("2008-01-01", "2008-12-31")
    assert span["2010_eurozone"] == ("2010-04-01", "2010-07-31")
    assert span["2013_cash_squeeze"] == ("2013-06-01", "2013-07-31")
    assert span["2021_crowded_unwind"] == ("2021-02-18", "2021-03-31")
    assert span["2022_multi_shock"] == ("2022-01-01", "2022-04-30")


def test_crisis_new_window_computes_verdict():
    """新增窗口命中快照即出判定（2013 钱荒：策略 -8% vs 基准 -13.5%，跑赢 5.5pp ≥ 5pp → defensive）。

    两侧同起点：策略用 5/31 净值 100 → 7/31 92，基准同起点 2600 → 2250，
    口径必须一致（原实现基准只在窗口内取，会系统性偏移超额，翻转 5pp 判定）。
    """
    snaps = [
        _snap(date(2013, 5, 31), 100, 30, 2600),
        _snap(date(2013, 6, 25), 88, 30, 2300),   # 钱荒底
        _snap(date(2013, 7, 31), 92, 30, 2250),   # 7 月弱势整理
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2013_cash_squeeze"][0]
    assert w["start"] == "2013-06-01" and w["end"] == "2013-07-31"
    assert w["strategy_return"] == pytest.approx(-0.08)
    assert w["benchmark_return"] == pytest.approx(2250 / 2600 - 1)
    assert w["min_cash_ratio"] < 0.70
    assert w["verdict"] == "defensive"


def test_crisis_outperform_below_threshold_stays_exposed():
    """跑赢不足 5pp（-6% vs -5.3% = -0.7pp）→ 仍 exposed。"""
    snaps = [
        _snap(date(2017, 12, 29), 100, 50, 4000),
        _snap(date(2018, 6, 1), 96, 50, 3800),
        _snap(date(2018, 12, 28), 94, 45, 3600),  # 基准 3800→3600 = -5.3%
    ]
    w = [c for c in svc.build_crisis_verification(snaps) if c["key"] == "2018_tradewar"][0]
    assert w["strategy_return"] < 0
    assert w["benchmark_return"] < 0
    assert w["min_cash_ratio"] < 0.70
    assert w["verdict"] == "exposed"


def test_build_validation_verdict_includes_all_blocks():
    """验证结论聚合容量、危机、样本外及 P2/P3 诊断块。"""
    from core.models import WalkForwardRun as _WF
    db = next(iter([])) if False else None
    # 用无 db 调用（oos=None），crisis 用 2018 快照
    result = {
        "snapshots": [_snap(date(2018, 1, 2), 100, 40),
                      _snap(date(2018, 12, 28), 130, 120)],
        "trades": [_trade(50_000)],
        "evaluations": {"max_single_weight": 0.10},
    }
    ps = SimpleNamespace(position_sizing="dynamic", equity_cap=None, id=1)
    v = svc.build_validation_verdict(result, _mock_klines(), ps, None)
    assert set(v) == {
        "capacity", "crisis", "oos", "capacity_metrics",
        "signal_funnel", "execution_audit",
    }
    assert isinstance(v["capacity"], list)
    # K7：结构化容量画像与文案同源，随验证结论一并返回/落库
    assert set(v["capacity_metrics"]) == {"adv", "concentration", "exposure", "advice"}
    assert isinstance(v["crisis"], list)
    assert v["oos"] is None


def test_fmt_yuan_uses_appropriate_unit():
    """金额按量级选单位：亿/万/元，小金额不再显示 0.00亿。"""
    assert svc._fmt_yuan(2_000_000_000) == "20.00 亿"
    assert svc._fmt_yuan(200_000) == "20.0 万"
    assert svc._fmt_yuan(14_000) == "1.4 万"
    assert svc._fmt_yuan(5_000) == "5,000 元"


def test_capacity_warning_shows_real_amount_not_zero_yi():
    """单笔 20 万 vs 日均 14 万（ratio≈143%）→ 消息带真实数值（20.0 万/14.0 万），
    而非 0.00亿；用户可分辨来源。

    TQ 单位已实测确认：Volume=股、Amount=万元。此处 Volume=14000 股 × Close 10 元
    → 日均成交额 14 万元。"""
    df = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30), datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10"), Decimal("10")],
        "High": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Low": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Close": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Volume": [14000, 14000, 14000],
    })
    klines = {"000001.SZ": {"1d": df}}
    warns = svc.build_capacity_warnings([_trade(200_000)], klines, {}, "dynamic", None)
    msg = warns[0]
    assert "20.0 万" in msg and "14.0 万" in msg
    assert "0.00" not in msg


# ---------------------------------------------------------------------------
# 敞口上限预警（单仓上限×持仓数 vs 净值规模）+ 验证结论离线重算
# ---------------------------------------------------------------------------
def _ceiling_snaps():
    """4 日快照：净值 100万→250万，利用率恒 0.5；期末净值 250 万。"""
    out = []
    for i, (d, tv, mv) in enumerate((
        (date(2024, 1, 2), 1_000_000, 500_000),
        (date(2024, 1, 3), 1_500_000, 750_000),
        (date(2024, 1, 4), 2_000_000, 1_000_000),
        (date(2024, 1, 5), 2_500_000, 1_250_000),
    )):
        out.append({"snap_date": d, "total_value": Decimal(str(tv)),
                    "cash": Decimal(str(tv - mv)), "market_value": Decimal(str(mv))})
    return out


def test_capacity_ceiling_warning_fires_when_below_half_equity():
    """敞口上限 100 万 < 期末净值 250 万的 50% → 敞口上限预警（含利用率数值）。"""
    warns = svc.build_capacity_warnings(
        [], None, {}, "dynamic", None,
        snapshots=_ceiling_snaps(), exposure_ceiling=Decimal("1_000_000"),
    )
    hit = [w for w in warns if "敞口上限预警" in w]
    assert len(hit) == 1
    assert "40%" in hit[0]          # 100万 / 250万
    assert "50.0%" in hit[0]        # 利用率
    assert "max_order_amount" in hit[0]


def test_capacity_ceiling_warning_silent_when_ceiling_loose():
    """敞口上限 ≥ 期末净值 50% → 不预警（上限未约束弹性）。"""
    warns = svc.build_capacity_warnings(
        [], None, {}, "dynamic", None,
        snapshots=_ceiling_snaps(), exposure_ceiling=Decimal("2_000_000"),
    )
    assert not any("敞口上限预警" in w for w in warns)


def test_capacity_ceiling_warning_absent_without_ceiling_or_snaps():
    """未配置单仓上限（None）或缺快照 → 无该预警、不抛错（老调用行为不变）。"""
    assert not any("敞口上限预警" in w for w in svc.build_capacity_warnings(
        [], None, {}, "dynamic", None, snapshots=_ceiling_snaps()))
    assert not any("敞口上限预警" in w for w in svc.build_capacity_warnings(
        [], None, {}, "dynamic", None, exposure_ceiling=Decimal("1")))
    assert svc.build_capacity_warnings([], None, {}, "dynamic", None) == []


def test_capacity_ceiling_warning_reads_orm_snapshots():
    """snapshots 传 ORM 行（属性访问）与 dict 同样可用（离线重算路径）。"""
    rows = [SimpleNamespace(snap_date=s["snap_date"], total_value=s["total_value"],
                            market_value=s["market_value"], cash=s["cash"])
            for s in _ceiling_snaps()]
    warns = svc.build_capacity_warnings(
        [], None, {}, "dynamic", None,
        snapshots=rows, exposure_ceiling=Decimal("1_000_000"),
    )
    assert any("敞口上限预警" in w for w in warns)


def test_recompute_validation_rebuilds_all_blocks(db_session):
    """离线重算验证结论：capacity（集中度+敞口上限）+ crisis + oos 全量重建并落库。"""
    rec, ps = _seed_record(db_session)
    strat = db_session.query(Strategy).filter_by(portfolio_id=ps.id).one()
    strat.max_order_amount = Decimal("200000")     # ceiling = 5 × 20万 = 100万
    db_session.commit()
    rec.validation_json = json.dumps(
        {"capacity": ["旧容量告警"], "crisis": [], "oos": {"run_id": 1}},
        ensure_ascii=False)
    # 2024-01 流动性危机窗口 + 期末净值 250 万（ceiling 占比 40% < 50%）
    for d, tv, mv, bv in (
        (date(2024, 1, 2), 1_000_000, 500_000, 3400),
        (date(2024, 1, 31), 950_000, 475_000, 3200),
        (date(2024, 2, 8), 920_000, 460_000, 3150),
        (date(2024, 2, 29), 2_500_000, 1_250_000, 3300),
    ):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(tv)), cash=Decimal(str(tv - mv)),
            market_value=Decimal(str(mv)), benchmark_value=Decimal(str(bv)),
        ))
    db_session.commit()

    out = svc.recompute_validation(db_session, rec.id)
    assert out["status"] == "ok"
    payload = json.loads(rec.validation_json)
    assert any("敞口上限预警" in w for w in payload["capacity"])
    assert not any("旧容量告警" in w for w in payload["capacity"])
    # K7 结构化容量画像随验证结论一起落库（前端规模约束卡数据源）
    assert payload["capacity_metrics"]["exposure"]["hit"] is True
    assert payload["capacity_metrics"]["exposure"]["ceiling"] == 1_000_000.0
    assert payload["capacity_metrics"]["exposure"]["final_equity"] == 2_500_000.0
    assert payload["capacity_metrics"]["advice"][0]["key"] == "raise_exposure"
    assert "2024_liquidity" in [c["key"] for c in payload["crisis"]]
    assert payload["oos"] is None


def test_recompute_validation_preserves_p2_p3_blocks(db_session):
    """重算只更新 capacity/crisis/oos，不得抹掉 signal_funnel / execution_audit。"""
    rec, ps = _seed_record(db_session)
    rec.validation_json = json.dumps({
        "capacity": ["旧告警"],
        "capacity_metrics": {"old": True},
        "crisis": [],
        "oos": None,
        "signal_funnel": {"version": "signal_funnel_v2", "scope": "all_open_bars",
                          "candidates": 3, "allocated": 2},
        "execution_audit": {"version": "execution_audit_v3", "buy_orders": 4},
        "keep_me": {"x": 1},
    }, ensure_ascii=False)
    for d, tv, mv, bv in (
        (date(2024, 1, 2), 1_000_000, 500_000, 3400),
        (date(2024, 1, 31), 950_000, 475_000, 3200),
        (date(2024, 2, 8), 920_000, 460_000, 3150),
        (date(2024, 2, 29), 2_500_000, 1_250_000, 3300),
    ):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(tv)), cash=Decimal(str(tv - mv)),
            market_value=Decimal(str(mv)), benchmark_value=Decimal(str(bv)),
        ))
    db_session.commit()

    out = svc.recompute_validation(db_session, rec.id)
    assert out["status"] == "ok"
    payload = json.loads(rec.validation_json)
    assert payload["signal_funnel"]["candidates"] == 3
    assert payload["execution_audit"]["buy_orders"] == 4
    assert payload["keep_me"] == {"x": 1}
    # capacity/crisis/oos 仍按本次重算覆盖
    assert payload["capacity_metrics"] != {"old": True}
    assert not any("旧告警" in w for w in payload["capacity"])
    assert out["signal_funnel"]["candidates"] == 3
    assert out["execution_audit"]["buy_orders"] == 4


def test_recompute_validation_rebuilds_missing_diagnostics(db_session):
    """老记录 validation=null：重算后仍要补齐 signal_funnel / execution_audit。"""
    rec, ps = _seed_record(db_session)
    rec.validation_json = None
    for d, tv, mv, bv in (
        (date(2024, 1, 2), 1_000_000, 500_000, 3400),
        (date(2024, 1, 31), 950_000, 475_000, 3200),
    ):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=d, total_value=Decimal(str(tv)), cash=Decimal(str(tv - mv)),
            market_value=Decimal(str(mv)), benchmark_value=Decimal(str(bv)),
        ))
    db_session.commit()

    out = svc.recompute_validation(db_session, rec.id)
    assert out["status"] == "ok"
    payload = json.loads(rec.validation_json)
    assert payload["signal_funnel"]["version"] == "signal_funnel_v2"
    assert payload["execution_audit"]["version"] == "execution_audit_v3"
    assert out["signal_funnel"]["version"] == "signal_funnel_v2"
    assert out["execution_audit"]["version"] == "execution_audit_v3"


def test_recompute_validation_missing_record_returns_none(db_session):
    assert svc.recompute_validation(db_session, 9999) is None


def test_recompute_validation_failed_without_snapshots(db_session):
    rec, _ = _seed_record(db_session)
    out = svc.recompute_validation(db_session, rec.id)
    assert out["status"] == "failed"
    assert "快照" in out["error"]


def test_evaluation_reproducible_from_stored_snapshots(db_session, monkeypatch):
    """W1.3 不变式：落库 evaluation 必须能从落库日快照重算复现（消除 record-4 类偏差）。"""
    ps, strat_id = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines",
                        lambda ps, s, e, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_benchmark_data",
                        lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    cache = {
        (strat_id, "000001.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }
    monkeypatch.setattr(svc, "build_signal_cache",
                        lambda ps, k, db=None, start=None, diagnostics=None, dividend_mode="front", **kw: cache)

    rid = svc.run_backtest(db_session, ps, _req(name="roundtrip"))["record_id"]
    stored = db_session.query(BacktestEvaluation).filter_by(
        backtest_record_id=rid, target_type="portfolio").one()
    assert stored.total_trades and stored.total_trades >= 1

    out = svc.recompute_evaluation(db_session, rid)
    assert out["status"] == "ok"
    got = out["evaluations"]
    assert float(got["total_return"]) == pytest.approx(float(stored.total_return), abs=1e-4)
    assert float(got["annual_return"]) == pytest.approx(float(stored.annual_return), abs=1e-4)
    assert float(got["max_drawdown"]) == pytest.approx(float(stored.max_drawdown), abs=1e-4)
    assert got["closed_trades"] == stored.closed_trades


def test_run_backtest_dual_mode_resolves_signal_none_accounting_back(db_session, monkeypatch):
    """dual 模式（历史兼容）：引擎 K线/基准走后复权（记账），公式信号不复权
    （2026-11-22 起与实盘桥 /quote 同口径）；且 params_snapshot 记录
    dividend_mode=dual。"""
    ps, _ = _seed(db_session)
    seen = {}

    def _kl(ps, start, end, db=None, dividend_mode="front", **kw):
        seen["klines"] = dividend_mode
        return _mock_klines()

    def _cache(ps, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw):
        seen["cache"] = dividend_mode
        return {}

    def _bench(ps, start, end, db=None, dividend_mode="front"):
        seen["bench"] = dividend_mode
        return {}

    monkeypatch.setattr(svc, "build_klines", _kl)
    monkeypatch.setattr(svc, "build_signal_cache", _cache)
    monkeypatch.setattr(svc, "build_benchmark_data", _bench)
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _NO_TRADES_RESULT)
    rid = svc.run_backtest(db_session, ps, _req(dividend_mode="dual"))["record_id"]
    assert seen == {"klines": "back", "cache": "none", "bench": "back"}
    snap = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert snap["dividend_mode"] == "dual"


def test_exact_mode_marks_corporate_actions_missing(db_session, monkeypatch, tmp_path):
    """exact 档：池内未回填公司行为的票必须显式标记，不得静默当「无除权」。"""
    from core.services import corporate_action_sync as cas

    monkeypatch.setattr(cas, "coverage_path", lambda: tmp_path / "coverage.json")
    ps, _ = _seed(db_session)
    monkeypatch.setattr(svc, "build_klines", lambda *a, **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _NO_TRADES_RESULT)

    rid = svc.run_backtest(db_session, ps, _Req(dividend_mode="exact"))["record_id"]
    rec = db_session.get(BacktestRecord, rid)
    ca = json.loads(rec.params_snapshot)["corporate_actions"]
    assert ca["coverage_status"] == "corporate_actions_missing"
    assert ca["missing_codes"] == ["000001.SZ"]
    assert ca["missing_count"] == 1
    assert "corporate_actions_missing" in (rec.warnings_json or "")

    # 同步确认「取数成功但无事件」后，同一只票不再算缺失
    cas._mark_coverage("000001.SZ", "no_events")
    rid2 = svc.run_backtest(db_session, ps, _Req(dividend_mode="exact"))["record_id"]
    ca2 = json.loads(db_session.get(BacktestRecord, rid2).params_snapshot)["corporate_actions"]
    assert ca2["coverage_status"] == "complete"
    assert ca2["missing_count"] == 0


def test_recompute_prefers_snapshot_benchmark(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    _seed_ca_daily_snapshots(
        db_session, rec, ps, _ca_daily_points([0.0] + _CA_WEEKS_S))
    rec.params_snapshot = json.dumps({"benchmark_index": "000905.SH"})
    db_session.commit()
    ps.benchmark_index = "000300.SH"
    db_session.commit()
    fake = _FakeIndexTQ({
        "000905.SH": _ca_decimal_frames(_ca_daily_points([0.0] + _CA_WEEKS_B))})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    assert out["status"] == "completed"
    br = out["benchmark_resolution"]
    assert br["from_snapshot"] is True
    assert br["benchmark_code"] == "000905.SH"
    assert br["benchmark_name"] == "中证500"
    assert br["live_benchmark_code"] == "000300.SH"
    assert br["mismatch"] is True
    row = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).one()
    assert row.benchmark_code == "000905.SH"
    assert row.benchmark_name == "中证500"
    data = json.loads(row.payload_json)
    assert data["benchmark_code"] == "000905.SH"
    assert data["benchmark_name"] == "中证500"
    assert "沪深300" in json.loads(row.skipped_benchmarks_json)


def test_recompute_falls_back_to_live_when_no_snapshot(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    _seed_ca_daily_snapshots(
        db_session, rec, ps, _ca_daily_points([0.0] + _CA_WEEKS_S))
    assert rec.params_snapshot is None
    fake = _FakeIndexTQ({
        "000300.SH": _ca_decimal_frames(_ca_daily_points([0.0] + _CA_WEEKS_B))})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    assert out["status"] == "completed"
    br = out["benchmark_resolution"]
    assert br["from_snapshot"] is False
    assert br["benchmark_code"] == "000300.SH"
    assert br["benchmark_name"] == "沪深300"
    assert br["mismatch"] is False
    assert br["stored_benchmark_code"] is None
    row = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).one()
    assert row.benchmark_code == "000300.SH"


def test_recompute_legacy_record_preserves_stored_benchmark_and_warns(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    _seed_ca_daily_snapshots(
        db_session, rec, ps, _ca_daily_points([0.0] + _CA_WEEKS_S))
    _seed_stored_ca_row(db_session, rec, "000300.SH", "沪深300")
    ps.benchmark_index = "000905.SH"
    db_session.commit()
    fake = _FakeIndexTQ({
        "000300.SH": _ca_decimal_frames(_ca_daily_points([0.0] + _CA_WEEKS_B))})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    assert out["status"] == "completed"
    br = out["benchmark_resolution"]
    assert br["from_snapshot"] is False
    assert br["benchmark_code"] == "000300.SH"
    assert br["benchmark_name"] == "沪深300"
    assert br["live_benchmark_code"] == "000905.SH"
    assert br["live_benchmark_name"] == "中证500"
    assert br["stored_benchmark_code"] == "000300.SH"
    assert br["stored_benchmark_name"] == "沪深300"
    assert br["mismatch"] is True
    row = db_session.query(BacktestCrisisAlpha).filter_by(
        backtest_record_id=rec.id).one()
    assert row.benchmark_code == "000300.SH"
    assert row.benchmark_name == "沪深300"
    assert json.loads(row.payload_json)["benchmark_code"] == "000300.SH"


def test_recompute_snapshot_matching_live_reports_no_mismatch(db_session, monkeypatch):
    rec, ps = _seed_record(db_session)
    _seed_ca_daily_snapshots(
        db_session, rec, ps, _ca_daily_points([0.0] + _CA_WEEKS_S))
    _seed_stored_ca_row(db_session, rec, "000300.SH", "沪深300")
    rec.params_snapshot = json.dumps({"benchmark_index": "000300.SH"})
    db_session.commit()
    fake = _FakeIndexTQ({
        "000300.SH": _ca_decimal_frames(_ca_daily_points([0.0] + _CA_WEEKS_B))})
    monkeypatch.setattr(svc, "TQData", lambda: fake)
    out = svc.recompute_crisis_alpha(db_session, rec.id)
    br = out["benchmark_resolution"]
    assert br["from_snapshot"] is True
    assert br["benchmark_code"] == "000300.SH"
    assert br["live_benchmark_code"] == "000300.SH"
    assert br["mismatch"] is False


def test_resolve_crisis_benchmark_cases_without_db():
    ps = SimpleNamespace(benchmark_index="000300.SH")
    snap = SimpleNamespace(params_snapshot=json.dumps({"benchmark_index": "000905.SH"}))
    row = SimpleNamespace(benchmark_code="000300.SH", benchmark_name="沪深300")
    from_snap = svc.resolve_crisis_benchmark(snap, row, ps)
    assert from_snap["benchmark_code"] == "000905.SH"
    assert from_snap["benchmark_name"] == "中证500"
    assert from_snap["from_snapshot"] is True
    assert from_snap["mismatch"] is True
    assert from_snap["stored_benchmark_code"] == "000300.SH"
    assert from_snap["stored_benchmark_name"] == "沪深300"
    legacy = svc.resolve_crisis_benchmark(
        SimpleNamespace(params_snapshot=None), row, ps)
    assert legacy["benchmark_code"] == "000300.SH"
    assert legacy["from_snapshot"] is False
    assert legacy["mismatch"] is False
    assert legacy["live_benchmark_name"] == "沪深300"
    legacy_edited = svc.resolve_crisis_benchmark(
        SimpleNamespace(params_snapshot=None), row,
        SimpleNamespace(benchmark_index="000905.SH"))
    assert legacy_edited["benchmark_code"] == "000300.SH"
    assert legacy_edited["from_snapshot"] is False
    assert legacy_edited["mismatch"] is True
    assert legacy_edited["live_benchmark_code"] == "000905.SH"
    assert legacy_edited["live_benchmark_name"] == "中证500"
    assert legacy_edited["stored_benchmark_code"] == "000300.SH"
    fresh = svc.resolve_crisis_benchmark(SimpleNamespace(params_snapshot=None), None, ps)
    assert fresh["benchmark_code"] == "000300.SH"
    assert fresh["from_snapshot"] is False
    assert fresh["mismatch"] is False
    assert fresh["stored_benchmark_code"] is None
    broken = svc.resolve_crisis_benchmark(
        SimpleNamespace(params_snapshot="{not json"), row, ps)
    # 坏 snapshot 回落到已存记录行的基准（不是兜底常量）
    assert broken["benchmark_code"] == "000300.SH"
    assert broken["from_snapshot"] is False
    defaulted = svc.resolve_crisis_benchmark(
        SimpleNamespace(params_snapshot=None), None,
        SimpleNamespace(benchmark_index=None))
    assert defaulted["benchmark_code"] == "000001.SH"


# ---------------------------------------------------------------------------
# 僵尸 running 记录恢复（#5）
# ---------------------------------------------------------------------------
def test_recover_stale_running_marks_old_running_as_failed(db_session):
    from datetime import date, datetime, timedelta
    from core.models.backtest_record import BacktestRecord

    def _rec(status, created_at):
        return BacktestRecord(
            portfolio_strategy_id=1, name="run", status=status,
            start_date=date(2026, 1, 1), end_date=date(2026, 1, 31),
            created_at=created_at,
        )

    old = _rec("running", datetime.now() - timedelta(hours=2))
    fresh = _rec("running", datetime.now())
    db_session.add_all([old, fresh]); db_session.commit()
    n = svc.recover_stale_running(db_session, max_age_minutes=30)
    db_session.refresh(old); db_session.refresh(fresh)
    assert n == 1
    assert old.status == "failed"
    assert fresh.status == "running"

# 信号预检：build_signal_warnings（零信号 / 输出线缺失 / 公式报错）
# 场景根因：30 分钟主图公式挂在 1d 策略上时公式不报错但全程零信号，
# 回测静默 completed，用户无法判断"为什么没有交易"。
# ---------------------------------------------------------------------------
def _seed_strat(db, period="1d", trigger=1, sig_name="open_sig"):
    """基于 _seed 改周期/触发值/信号名，返回 (ps, strat)。"""
    ps, strat_id = _seed(db)
    strat = db.get(Strategy, strat_id)
    strat.period = period
    sig = db.query(FormulaSignal).filter_by(formula_id=strat.formula_id).one()
    sig.signal_name = sig_name
    sig.trigger_value = trigger
    db.commit()
    return ps, strat


def test_build_signal_warnings_zero_signal(db_session):
    """信号在回测区间内从未触发 → 警告含策略名/信号名/触发值/周期。"""
    ps, strat = _seed_strat(db_session, period="30m", trigger=2, sig_name="最终强交易买")
    t = datetime(2026, 7, 29)
    # 输出线存在，但全程为 0（无信号常态值），永不等于 trigger=2
    cache = {(strat.id, "000001.SZ", t): [{"name": "最终强交易买", "value": 0}]}
    diagnostics = {"errors": {}, "output_lines": {strat.id: {"最终强交易买"}}}

    warnings = svc.build_signal_warnings(db_session, [strat], cache, diagnostics)

    assert len(warnings) == 1
    assert "s1" in warnings[0]
    assert "最终强交易买" in warnings[0]
    assert "2" in warnings[0]
    assert "30m" in warnings[0]
    assert "从未触发" in warnings[0]


def test_build_signal_warnings_triggered_no_warning(db_session):
    """区间内存在一次匹配触发 → 无警告。"""
    ps, strat = _seed_strat(db_session, trigger=2)
    t = datetime(2026, 7, 29)
    cache = {(strat.id, "000001.SZ", t): [{"name": "open_sig", "value": 2}]}
    diagnostics = {"errors": {}, "output_lines": {strat.id: {"open_sig"}}}

    assert svc.build_signal_warnings(db_session, [strat], cache, diagnostics) == []


def test_build_signal_warnings_missing_output_line(db_session):
    """配置的信号名不在公式实际输出线中 → 输出线缺失警告（线名写错/公式版本不同）。"""
    ps, strat = _seed_strat(db_session, sig_name="最终强交易买")
    diagnostics = {"errors": {}, "output_lines": {strat.id: {"MACD柱", "趋势"}}}

    warnings = svc.build_signal_warnings(db_session, [strat], {}, diagnostics)

    assert len(warnings) == 1
    assert "最终强交易买" in warnings[0]
    assert "输出线" in warnings[0]


def test_build_signal_warnings_formula_error_short_circuits(db_session):
    """公式执行报错 → 一条错误警告，不再逐信号报零触发（错误才是根因）。"""
    ps, strat = _seed_strat(db_session)
    diagnostics = {"errors": {strat.id: "ErrorId=3 Error=公式语法错误"}, "output_lines": {}}

    warnings = svc.build_signal_warnings(db_session, [strat], {}, diagnostics)

    assert len(warnings) == 1
    assert "公式执行失败" in warnings[0]
    assert "公式语法错误" in warnings[0]


def test_build_signal_warnings_empty_diagnostics_no_crash(db_session):
    """诊断信息缺失（如 build_signal_cache 被旁路）→ 不误报、不异常。"""
    ps, strat = _seed_strat(db_session)
    assert svc.build_signal_warnings(db_session, [strat], {}, {}) == []


def test_build_signal_cache_collects_error_diagnostics(db_session, monkeypatch):
    """ErrorId 异常 → diagnostics['errors'] 记录策略与错误，cache 为空。"""
    ps, strat = _seed_strat(db_session)
    klines = _mock_klines()

    class _FakeTQ:
        def compute(self, **kw):
            return {"ErrorId": 7, "Error": "公式语法错误"}

    monkeypatch.setattr(svc, "TQFormula", _FakeTQ)

    diagnostics = {}
    cache = svc.build_signal_cache(ps, klines, db_session, diagnostics=diagnostics)

    assert cache == {}
    assert strat.id in diagnostics["errors"]
    assert "ErrorId=7" in diagnostics["errors"][strat.id]


def test_build_signal_cache_collects_output_lines(db_session, monkeypatch):
    """正常返回 → diagnostics['output_lines'] 收集该公式全部真实输出线名。"""
    ps, strat = _seed_strat(db_session)
    klines = _mock_klines()

    class _FakeTQ:
        def compute(self, **kw):
            return {
                "ErrorId": 0,
                "000001.SZ": {
                    "open_sig": [{"Date": "20260729", "Value": "2.00"}],
                    "MACD柱": [{"Date": "20260729", "Value": "0.10"}],
                },
            }

    monkeypatch.setattr(svc, "TQFormula", _FakeTQ)

    diagnostics = {}
    cache = svc.build_signal_cache(ps, klines, db_session, diagnostics=diagnostics)

    assert diagnostics["errors"] == {}
    assert diagnostics["output_lines"][strat.id] == {"open_sig", "MACD柱"}
    # cache 正常转换不受影响
    key = (strat.id, "000001.SZ", datetime(2026, 7, 29))
    assert {"name": "open_sig", "value": 2} in cache[key]


def _patch_common_backtest_deps(monkeypatch):
    """run_backtest 周边依赖（信号/基准/危机Alpha走桩，引擎由各用例自行替换）。"""
    monkeypatch.setattr(svc, "build_klines", lambda ps, s, e, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_benchmark_data", lambda ps, s, e, db=None, dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)


def _fake_engine_result():
    return {
        "trades": [],
        "snapshots": [
            {"snap_date": date(2026, 7, 29), "total_value": Decimal("100000"),
             "cash": Decimal("100000"), "market_value": Decimal("0")},
        ],
        "evaluations": {"total_return": Decimal("0")},
        "strategy_snapshots": {},
        "strategy_evaluations": {},
    }


def test_run_backtest_zero_signal_persists_warning(db_session, monkeypatch):
    """端到端：零信号回测 completed 但 warnings_json 落库，详情接口可读。"""
    ps, strat = _seed_strat(db_session, trigger=2, sig_name="最终强交易买")
    _patch_common_backtest_deps(monkeypatch)

    def _fake_cache(ps_, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw):
        if diagnostics is not None:
            diagnostics["errors"] = {}
            diagnostics["output_lines"] = {strat.id: {"最终强交易买"}}
        return {}  # 全程零信号

    monkeypatch.setattr(svc, "build_signal_cache", _fake_cache)
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _fake_engine_result())

    result = svc.run_backtest(db_session, ps, _req())

    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "completed"
    warnings = json.loads(rec.warnings_json)
    assert any("最终强交易买" in w and "从未触发" in w for w in warnings)

    detail = svc.get_record_detail(db_session, rec.id)
    assert any("最终强交易买" in w for w in detail["record"]["warnings"])


def test_run_backtest_triggered_signal_has_no_warning(db_session, monkeypatch):
    """信号正常触发时无信号预检/行情跳过告警；0 成交则按新契约写零成交预警。"""
    ps, strat = _seed_strat(db_session, trigger=2)
    _patch_common_backtest_deps(monkeypatch)

    def _fake_cache(ps_, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw):
        if diagnostics is not None:
            diagnostics["errors"] = {}
            diagnostics["output_lines"] = {strat.id: {"open_sig"}}
        t = datetime(2026, 7, 29)
        return {(strat.id, "000001.SZ", t): [{"name": "open_sig", "value": 2}]}

    monkeypatch.setattr(svc, "build_signal_cache", _fake_cache)

    def _fake_engine_many_snapshots():
        # W5-O5：样本 ≥252 交易日 → 不触发"不足一年"告警，验证信号正常触发无告警
        snaps = [
            {"snap_date": date(2025, 1, 2) + timedelta(days=i),
             "total_value": Decimal("100000"),
             "cash": Decimal("100000"), "market_value": Decimal("0")}
            for i in range(260)
        ]
        return {
            "trades": [],
            "snapshots": snaps,
            "evaluations": {"total_return": Decimal("0")},
            "strategy_snapshots": {},
            "strategy_evaluations": {},
        }

    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _fake_engine_many_snapshots())

    result = svc.run_backtest(db_session, ps, _req())

    rec = db_session.get(BacktestRecord, result["record_id"])
    warns = json.loads(rec.warnings_json or "[]")
    assert not any(("零信号" in w or "公式" in w or "行情跳过" in w) for w in warns)
    assert any("0 笔成交（全程空仓）" in w for w in warns)
    detail = svc.get_record_detail(db_session, rec.id)
    assert detail["record"]["warnings"] == warns


def test_run_backtest_missing_pool_stock_persists_data_warning(db_session, monkeypatch):
    """个别股票行情取不到（逐股兜底已跳过）→ 回测仍 completed，
    但 warnings_json 落库记录被跳过的股票，详情接口可读。

    2026-12-25 起有数据完整性闸（落盘/请求 < 90% 直接 failed，见
    ``MIN_DATA_COMPLETENESS_RATIO``）：池子放大到 21 只、只缺 1 只（95.2%），
    验证「个别缺失仍非致命、告警留痕」这条既有契约没被闸误伤。
    """
    ps, strat = _seed_strat(db_session, trigger=2, sig_name="open_sig")
    healthy = ["6009%02d.SH" % i for i in range(19)]
    for code in healthy:
        db_session.add(StockPoolStock(
            pool_id=ps.stock_pool_id, stock_code=code, stock_name=code))
    db_session.add(StockPoolStock(
        pool_id=ps.stock_pool_id, stock_code="920000.BJ", stock_name="坏数据"))
    db_session.commit()
    _patch_common_backtest_deps(monkeypatch)  # build_klines 只返回 000001.SZ
    _base = _mock_klines()

    def _fake_klines(ps, s, e, db=None, dividend_mode="front", **kw):
        out = dict(_base)
        for code in healthy:      # 健康票有行情；920000.BJ 取不到（缺失告警）
            out[code] = _base["000001.SZ"]
        return out

    monkeypatch.setattr(svc, "build_klines", _fake_klines)

    def _fake_cache(ps_, klines, db=None, start=None, diagnostics=None, dividend_mode="front", **kw):
        if diagnostics is not None:
            diagnostics["errors"] = {}
            diagnostics["output_lines"] = {strat.id: {"open_sig"}}
        t = datetime(2026, 7, 29)
        return {(strat.id, "000001.SZ", t): [{"name": "open_sig", "value": 2}]}

    monkeypatch.setattr(svc, "build_signal_cache", _fake_cache)
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _fake_engine_result())

    result = svc.run_backtest(db_session, ps, _req())

    rec = db_session.get(BacktestRecord, result["record_id"])
    assert rec.status == "completed"
    warnings = json.loads(rec.warnings_json)
    assert any("920000.BJ" in w for w in warnings)
    assert any("920000.BJ" in w for w in result["warnings"])

    detail = svc.get_record_detail(db_session, rec.id)
    assert any("920000.BJ" in w for w in detail["record"]["warnings"])


# ---------------------------------------------------------------------------
# A: build_klines 合并预热段为单次拉取（减少 TQ 往返）
# ---------------------------------------------------------------------------
def test_build_klines_merges_warmup_into_single_fetch(monkeypatch):
    """W-A：主段 start 前推覆盖预热窗口 → 一次 get_history_raw(count=-1) 取全量，
    不再每周期单独预热拉取。预热 bar 保留（喂公式），引擎由调用方切片回主区间。"""
    captured = {}

    class _FakeTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="front", count=100):
            captured["calls"] = captured.get("calls", 0) + 1
            captured["start"] = start
            captured["end"] = end
            captured["count"] = count
            # 返回 [start,end] 区间的 1d 原始行情（含被前推的预热 bar）
            index = pd.to_datetime(["2026-06-20", "2026-06-21", "2026-07-29",
                                    "2026-07-30", "2026-07-31"])
            close = pd.DataFrame({"000001.SZ": [9.0, 9.1, 10.0, 10.2, 9.0]}, index=index)
            return {"1d": {"Close": close}}

    monkeypatch.setattr(svc, "TQData", lambda: _FakeTQ())
    monkeypatch.setattr(svc, "_pool_stocks", lambda ps, db: ["000001.SZ"])
    monkeypatch.setattr(svc, "_strategy_periods", lambda ps, db: ["1d"])
    monkeypatch.setattr(svc, "warmup_counts_by_period", lambda ps, db: {"1d": 30})
    monkeypatch.setattr(svc, "_convert_market_data_multi",
                        lambda raw, stocks, **kw: {"000001.SZ": {"1d": pl.DataFrame()}})

    ps = SimpleNamespace(id=1)
    svc.build_klines(ps, date(2026, 7, 29), date(2026, 7, 31))

    # 只拉取 1 次（主段含预热），且 count=-1 全量
    assert captured["calls"] == 1
    assert captured["count"] == -1
    # start 前推（早于回测开始 20260729），end 不变
    assert captured["start"] < "20260729"
    assert captured["end"] == "20260731"


def test_build_klines_no_warmup_keeps_exact_start(monkeypatch):
    """W-A：无公式预热需求（warmup_counts 空）→ start 不前推，保持原语义。"""
    captured = {}

    class _FakeTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="front", count=100):
            captured["start"] = start
            return {"1d": {"Close": pd.DataFrame(index=pd.DatetimeIndex([]))}}

    monkeypatch.setattr(svc, "TQData", lambda: _FakeTQ())
    monkeypatch.setattr(svc, "_pool_stocks", lambda ps, db: ["000001.SZ"])
    monkeypatch.setattr(svc, "_strategy_periods", lambda ps, db: ["1d"])
    monkeypatch.setattr(svc, "warmup_counts_by_period", lambda ps, db: {})
    monkeypatch.setattr(svc, "_convert_market_data_multi",
                        lambda raw, stocks, **kw: {"000001.SZ": {"1d": pl.DataFrame()}})

    ps = SimpleNamespace(id=1)
    svc.build_klines(ps, date(2026, 7, 29), date(2026, 7, 31))

    assert captured["start"] == "20260729"


# ---------------------------------------------------------------------------
# B: run_backtest 基准取数去重（regime 启用时复用 regime_closes）
# ---------------------------------------------------------------------------
def test_run_backtest_regime_reuses_benchmark_series(db_session, monkeypatch):
    """W-B：任一策略启用 regime → benchmark_data 从 regime_closes 切片，
    不再单独调 build_benchmark_data（同一指数、区间重叠，避免二次 TQ 往返）。"""
    ps, strat = _seed_strat(db_session)
    strat.regime_filter_enabled = True
    ps.benchmark_index = "000905.SH"
    db_session.commit()

    _patch_common_backtest_deps(monkeypatch)
    # 信号缓存走桩：否则 build_signal_cache 走真实 TQ 公式 → TDXConnectionError
    monkeypatch.setattr(svc, "build_signal_cache",
                        lambda ps, klines, db=None, start=None, diagnostics=None,
                        dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _fake_engine_result())

    # regime 预喂拉取全区间（含主区间），供 benchmark 切片复用
    closes = {
        date(2026, 7, 20): Decimal("5900"),
        date(2026, 7, 29): Decimal("6000"),
        date(2026, 7, 30): Decimal("6060"),
        date(2026, 7, 31): Decimal("6030"),
    }
    monkeypatch.setattr(svc, "build_index_close_series",
                        lambda codes, start, end, dividend_mode="front":
                        {"000905.SH": closes})

    # build_benchmark_data 若被调用则记录（断言不应被调）
    benchmark_called = {"n": 0}
    monkeypatch.setattr(svc, "build_benchmark_data",
                        lambda ps, start, end, db=None, dividend_mode="front", **kw:
                        (benchmark_called.__setitem__("n", benchmark_called["n"] + 1) or {}))

    result = svc.run_backtest(db_session, ps, _req())

    assert result["record_id"] > 0
    assert benchmark_called["n"] == 0


def test_run_backtest_no_regime_still_calls_benchmark(db_session, monkeypatch):
    """W-B：未启用 regime → 维持原 build_benchmark_data 调用（回归）。"""
    ps, strat = _seed_strat(db_session)
    db_session.commit()

    _patch_common_backtest_deps(monkeypatch)
    # 信号缓存走桩：否则 build_signal_cache 走真实 TQ 公式 → TDXConnectionError
    monkeypatch.setattr(svc, "build_signal_cache",
                        lambda ps, klines, db=None, start=None, diagnostics=None,
                        dividend_mode="front", **kw: {})
    monkeypatch.setattr(svc.BacktestEngine, "run",
                        lambda self, portfolio, **kw: _fake_engine_result())

    benchmark_called = {"n": 0}
    monkeypatch.setattr(svc, "build_benchmark_data",
                        lambda ps, start, end, db=None, dividend_mode="front", **kw:
                        (benchmark_called.__setitem__("n", benchmark_called["n"] + 1) or {}))

    result = svc.run_backtest(db_session, ps, _req())

    assert result["record_id"] > 0
    assert benchmark_called["n"] == 1


# ---------------------------------------------------------------------------
# C: build_signal_cache 按 (公式,周期) 分组批量
# ---------------------------------------------------------------------------
def test_build_signal_cache_groups_by_formula_period(monkeypatch):
    """W-C：多策略共享 (公式,周期) → compute 只调 1 次（stocks=并集），
    转换按策略拆分；不同周期分属不同组（各 1 次）。"""
    from core.models import Strategy as _Strategy

    class _FakeTQ:
        def __init__(self):
            self.calls = []

        def compute(self, **kw):
            self.calls.append(kw)
            return {
                "ErrorId": 0,
                "000001.SZ": {
                    "open_sig": [
                        {"Date": "20260729", "Value": "1.00"},
                        {"Date": "20260730", "Value": "1.00"},
                        {"Date": "20260731", "Value": "1.00"},
                    ],
                },
            }

    fake = _FakeTQ()
    monkeypatch.setattr(svc, "TQFormula", lambda: fake)

    # 手搓 ps + 两个策略：s1/s2 同公式同周期 1d，s3 同公式周期 5m
    ps = SimpleNamespace(id=1)
    s1 = SimpleNamespace(id=1, formula_id=11, period="1d", stock_pool_id=None)
    s2 = SimpleNamespace(id=2, formula_id=11, period="1d", stock_pool_id=None)
    s3 = SimpleNamespace(id=3, formula_id=11, period="5m", stock_pool_id=None)
    monkeypatch.setattr(svc, "_portfolio_strategies", lambda ps, db: [s1, s2, s3])

    formula = SimpleNamespace(name="open_formula", formula_count=5, engine="tq")

    class _FakeDb:
        def get(self, model, fid):
            return formula

    klines = _mock_klines()

    cache = svc.build_signal_cache(ps, klines, db=_FakeDb())

    # 两组：("1d") 一次、("5m") 一次
    assert len(fake.calls) == 2
    by_period = {c["period"]: c for c in fake.calls}
    assert set(by_period) == {"1d", "5m"}
    assert by_period["1d"]["stocks"] == ["000001.SZ"]
    assert by_period["1d"]["formula_name"] == "open_formula"
    # s1/s2 共享 1d 组 → 各自产出入 cache（按 strategy_id 拆 key）；
    # s3 的 5m 组：klines 无 5m bar 时 _convert_formula_output 走日线 Date 匹配，同样出条目
    sids = {k[0] for k in cache}
    assert {1, 2, 3} <= sids


def test_recompute_persistence_benchmark_override(db_session, monkeypatch):
    """判定基准可覆盖：切到创业板指后，主基准标记与超额键随之切换；非法代码报 ValueError。"""
    rec, ps = _seed_record(db_session)
    ps.benchmark_index = "000300.SH"
    for i, v in enumerate([Decimal("100"), Decimal("110"), Decimal("120"), Decimal("130")]):
        db_session.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=date(2024, 1, 2 + i), total_value=v,
            cash=v, market_value=Decimal("0"), benchmark_value=v))
    db_session.commit()

    def _idx(codes, start, end, **kw):
        base = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        return {
            "000300.SH": {d: Decimal("100") + i * 2 for i, d in enumerate(base)},
            "399006.SZ": {d: Decimal("200") + i * 5 for i, d in enumerate(base)},
        }

    monkeypatch.setattr(svc, "build_index_close_series", _idx)

    out = svc.recompute_persistence(db_session, rec.id, benchmark_code="399006.SZ")
    data = out["data"]
    main = [b for b in data["benchmarks"] if b["is_main"]]
    assert main and main[0]["code"] == "399006.SZ"
    assert main[0]["name"] == "创业板指"
    assert "399006.SZ" in data["years"][0]["excess"]
    assert "000300.SH" not in [b["code"] for b in data["benchmarks"] if b["is_main"]]

    with pytest.raises(ValueError):
        svc.recompute_persistence(db_session, rec.id, benchmark_code="BAD.CODE")


def test_upsert_persistence_failed_keeps_last_payload(db_session):
    """重算失败不得清空上次成功结果；computed_at 每次重算都要刷新（前端"计算于"）。"""
    rec, _ = _seed_record(db_session)
    row = svc._upsert_persistence(
        db_session, rec.id, "completed",
        payload={"verdict": {"level": "stable"}, "years": []},
    )
    old = datetime(2026, 1, 1)
    row.computed_at = old
    db_session.commit()

    row2 = svc._upsert_persistence(db_session, rec.id, "failed", error="TQ 取数失败")

    assert row2.status == "failed"
    assert row2.error == "TQ 取数失败"
    assert json.loads(row2.payload_json)["verdict"]["level"] == "stable"
    assert row2.computed_at > old


def test_upsert_crisis_alpha_failed_keeps_last_payload(db_session):
    """一次取数抖动（failed）不得清空已算好的整章分析，前端回退展示旧结果。"""
    rec, _ = _seed_record(db_session)
    row = svc._upsert_crisis_alpha(
        db_session, rec.id, "000905.SH", "中证500", "completed",
        payload={"quadrant": {"alpha_ratio": 0.4}},
    )
    old = datetime(2026, 1, 1)
    row.computed_at = old
    db_session.commit()

    row2 = svc._upsert_crisis_alpha(
        db_session, rec.id, "000905.SH", "中证500", "failed",
        error="主基准指数无数据：TQ 返回空数据")

    assert row2.status == "failed"
    assert json.loads(row2.payload_json)["quadrant"]["alpha_ratio"] == 0.4
    assert row2.computed_at > old


def test_upsert_market_regime_failed_keeps_last_payload(db_session):
    """市场状态块同口径：failed 未带 payload 时保留上次成功结果。"""
    rec, _ = _seed_record(db_session)
    svc._upsert_market_regime(
        db_session, rec.id, "000905.SH", "中证500", "completed",
        payload={"meta": {"n_weeks_labeled": 12}})

    row2 = svc._upsert_market_regime(
        db_session, rec.id, "000905.SH", "中证500", "failed", error="boom")

    assert row2.status == "failed"
    assert json.loads(row2.payload_json)["meta"]["n_weeks_labeled"] == 12


def test_pool_pit_marker_from_snapshot():
    """列表页 PIT 标记：开/关/未记录三态，不能把老记录误标成「关」。"""
    assert svc.pool_pit_from_snapshot(None) is None
    assert svc.pool_pit_from_snapshot(json.dumps({})) is None
    on = svc.pool_pit_from_snapshot(json.dumps({
        "pool_timeline": {"enabled": True, "interval_count": 12,
                          "source": "run_override", "digest": "abcdef"},
    }))
    assert on == {"enabled": True, "interval_count": 12,
                  "source": "run_override", "digest": "abcdef",
                  "coverage_from": None, "coverage_open": False, "quality": None}
    # 覆盖区间口径（快照里带了就透出，列表页/详情页据此提示「从哪天起才真正生效」）
    covered = svc.pool_pit_from_snapshot({"pool_timeline": {
        "enabled": True, "coverage_from": "2024-04-30",
        "coverage_open": True, "quality": "in_date_only"}})
    assert covered["coverage_from"] == "2024-04-30"
    assert covered["coverage_open"] is True
    assert covered["quality"] == "in_date_only"
    off = svc.pool_pit_from_snapshot({"pool_timeline": {"enabled": False}})
    assert off["enabled"] is False
    assert off["interval_count"] == 0


def test_serialize_record_includes_pool_pit(db_session):
    """记录列表序列化要带 PIT 标记（派生自 params_snapshot）。"""
    rec, _ = _seed_record(db_session)
    rec.params_snapshot = json.dumps({
        "pool_timeline": {"enabled": True, "interval_count": 3,
                          "source": "portfolio"},
    })
    db_session.commit()

    out = svc._serialize_record(rec)

    assert out["pool_pit"]["enabled"] is True
    assert out["pool_pit"]["interval_count"] == 3
    assert out["pool_pit"]["source"] == "portfolio"


def test_serialize_record_includes_exit_mode(db_session):
    """E-14：列表/下拉要直接显示回测口径（否则选完绑定才发现与会话不一致）。"""
    rec, _ = _seed_record(db_session)
    rec.params_snapshot = json.dumps({"exit_mode": "hybrid", "time_stop_bars": 20})
    db_session.commit()
    out = svc._serialize_record(rec)
    assert out["exit_mode"] == "hybrid"
    assert out["time_stop_bars"] == 20


def test_serialize_record_old_snapshot_defaults_to_live(db_session):
    """旧快照缺键/非法值 → live + None（历史行为），不制造假口径。"""
    rec, _ = _seed_record(db_session)
    rec.params_snapshot = json.dumps({"initial_capital": "100000"})
    db_session.commit()
    out = svc._serialize_record(rec)
    assert out["exit_mode"] == "live" and out["time_stop_bars"] is None

    rec.params_snapshot = json.dumps({"exit_mode": "bogus", "time_stop_bars": -3})
    db_session.commit()
    out = svc._serialize_record(rec)
    assert out["exit_mode"] == "live" and out["time_stop_bars"] is None


def test_index_fetch_error_hint_distinguishes_channel_and_code():
    """错误文案必须区分「通道异常 / 返回空 / 代码不支持」，否则排查会被误导。"""
    assert "取数异常" in svc.index_fetch_error_hint(
        "000905.SH", {"errors": ["TimeoutError: gate timeout"], "got": []})
    assert "不含 000905.SH" in svc.index_fetch_error_hint(
        "000905.SH", {"errors": [], "got": ["000300.SH"]})
    assert "返回空数据" in svc.index_fetch_error_hint(
        "000905.SH", {"errors": [], "got": []})


# ---------------------------------------------------------------------------
# K2 多记录横向对比
# ---------------------------------------------------------------------------
def _seed_compare_record(db, ps, name, values, trades, params, total_return):
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name=name,
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="completed", params_snapshot=json.dumps(params),
    )
    db.add(rec)
    db.flush()
    base = float(values[0])
    for i, v in enumerate(values):
        db.add(BacktestDailySnapshot(
            backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
            snap_date=date(2026, 7, 29) + timedelta(days=i),
            total_value=Decimal(str(v)), cash=Decimal(str(v)),
            market_value=Decimal("0"),
            cumulative_return=Decimal(str(v / base - 1)),
        ))
    for code, ttype, price, qty in trades:
        db.add(BacktestTrade(
            backtest_record_id=rec.id, strategy_id=1, signal_name="s",
            signal_type="OPEN", stock_code=code, trade_type=ttype,
            price=Decimal(str(price)), quantity=qty,
            amount=Decimal(str(price)) * qty,
            commission=Decimal("5"), stamp_duty=Decimal("0"),
            transfer_fee=Decimal("0"), bar_time=datetime(2026, 7, 30, 10),
        ))
    db.add(BacktestEvaluation(
        backtest_record_id=rec.id, target_type="portfolio", target_id=ps.id,
        total_return=Decimal(str(total_return)), max_drawdown=Decimal("-0.05"),
        total_trades=len(trades), annual_turnover=Decimal("2.0"),
    ))
    db.commit()
    return rec


def test_compare_records_curves_metrics_and_diffs(db_session):
    """K2：曲线首日归一可叠加；指标表/参数 diff/成交 diff 同源只读汇总。"""
    ps, _ = _seed(db_session)
    a = _seed_compare_record(
        db_session, ps, "A", [100000, 110000, 120000],
        [("000001.SZ", "BUY", 10, 1000)],
        {"dividend_mode": "front", "slippage": 0}, 0.2,
    )
    b = _seed_compare_record(
        db_session, ps, "B", [50000, 49000, 52000],
        [("000001.SZ", "SELL", 10, 1000)],
        {"dividend_mode": "back", "slippage": 0.001}, 0.04,
    )

    payload, err = svc.compare_records(db_session, [a.id, b.id])

    assert err is None
    assert [it["record"]["id"] for it in payload["records"]] == [a.id, b.id]
    # 首日归一到 1.0：初始资金不同的记录可直接叠加
    assert payload["records"][0]["curve"][0]["index_value"] == pytest.approx(1.0)
    assert payload["records"][0]["curve"][2]["index_value"] == pytest.approx(1.2)
    assert payload["records"][1]["curve"][0]["index_value"] == pytest.approx(1.0)

    ret_row = next(r for r in payload["metric_rows"] if r["key"] == "total_return")
    assert ret_row["values"] == [pytest.approx(0.2), pytest.approx(0.04)]
    assert ret_row["differs"] is True

    div_row = next(r for r in payload["param_rows"] if r["key"] == "dividend_mode")
    assert div_row["values"] == ["front", "back"]
    assert div_row["differs"] is True

    stock_row = next(
        r for r in payload["stock_rows"] if r["stock_code"] == "000001.SZ")
    assert stock_row["values"] == [pytest.approx(10000.0), pytest.approx(-10000.0)]
    assert payload["trade_totals"][0]["buy_count"] == 1
    assert payload["trade_totals"][1]["sell_count"] == 1


def test_compare_records_nested_params_are_diffed(db_session):
    """K2：嵌套 JSON/数组参数也必须进 diff，不能只比顶层标量。"""
    ps, _ = _seed(db_session)
    a = _seed_compare_record(
        db_session, ps, "A", [100000, 101000], [],
        {
            "dividend_mode": "front",
            "price_caliber": {"backtest_adjust": "front", "aligned_with_live": True},
            "strategies": [{"id": 11, "formula_id": 3, "max_positions": 10}],
            "stock_pool_codes": {"1": ["000001.SZ", "000002.SZ"]},
        }, 0.01,
    )
    b = _seed_compare_record(
        db_session, ps, "B", [100000, 99000], [],
        {
            "dividend_mode": "front",
            "price_caliber": {"backtest_adjust": "back", "aligned_with_live": False},
            "strategies": [{"id": 11, "formula_id": 3, "max_positions": 20}],
            "stock_pool_codes": {"1": ["000001.SZ"]},
        }, -0.01,
    )

    payload, err = svc.compare_records(db_session, [a.id, b.id])
    assert err is None
    rows = {r["key"]: r for r in payload["param_rows"]}

    assert rows["price_caliber.backtest_adjust"]["values"] == ["front", "back"]
    assert rows["price_caliber.backtest_adjust"]["differs"] is True
    assert rows["strategies[11].max_positions"]["values"] == [10, 20]
    assert rows["strategies[11].max_positions"]["differs"] is True
    # 数组按完整 JSON 判 diff，展示值只截断不丢「不一致」结论
    assert rows["stock_pool_codes.1"]["values"] == ["000001.SZ, 000002.SZ", "000001.SZ"]
    assert rows["stock_pool_codes.1"]["differs"] is True
    # 顶层标量仍保持原类型
    assert rows["dividend_mode"]["values"] == ["front", "front"]
    assert rows["dividend_mode"]["differs"] is False


def test_compare_records_validates_ids(db_session):
    """K2：少于 2 条 / 记录不存在 都在 service 层给出明确错误（路由转 400/404）。"""
    ps, _ = _seed(db_session)
    a = _seed_compare_record(
        db_session, ps, "A", [100000, 101000], [], {}, 0.01)

    payload, err = svc.compare_records(db_session, [a.id])
    assert payload is None and "至少" in err

    payload, err = svc.compare_records(db_session, [a.id, a.id])
    assert payload is None and "至少" in err

    payload, err = svc.compare_records(db_session, [a.id, a.id + 999])
    assert payload is None and "不存在" in err


# ---------------------------------------------------------------------------
# K5 成本与单笔仓位
# ---------------------------------------------------------------------------
def _cc_snap(day, value, positions=None):
    return SimpleNamespace(
        snap_date=day, total_value=Decimal(str(value)),
        positions_json=json.dumps(positions) if positions is not None else None,
    )


def _cc_trade(ttype, price, qty, *, cost=5.0, day=date(2026, 7, 29), ref_price=None):
    return SimpleNamespace(
        stock_code="000001.SZ", trade_type=ttype, price=Decimal(str(price)),
        quantity=qty, amount=Decimal(str(price)) * qty,
        commission=Decimal(str(cost)), stamp_duty=Decimal("0"),
        transfer_fee=Decimal("0"), bar_time=datetime.combine(day, datetime.min.time()),
        ref_price=None if ref_price is None else Decimal(str(ref_price)),
    )


def test_cost_capacity_explicit_cost_drag_and_capacity():
    """K5：显性成本、成本拖累占比、单笔仓位集中度按 trades+snapshots 现算。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000,
                 [{"stock_code": "000001.SZ", "quantity": 1000, "market_value": "10000"}]),
        _cc_snap(date(2026, 7, 30), 110000),
    ]
    trades = [_cc_trade("BUY", 10.1, 1000, cost=5.0)]

    out = svc.build_cost_capacity(snaps, trades, {"slippage": 0.001})

    ex = out["explicit"]
    assert ex["total_cost"] == pytest.approx(5.0)
    assert ex["turnover"] == pytest.approx(10100.0)
    assert ex["cost_bps"] == pytest.approx(round(5.0 / 10100 * 10000, 2))
    # 净收益 10000 + 成本 5 → 毛利 10005
    assert ex["gross_profit"] == pytest.approx(10005.0)
    assert ex["cost_drag_ratio"] == pytest.approx(5.0 / 10005, rel=1e-3)

    sl = out["slippage"]
    # 成交价 10.1 vs 同日隐含收盘 10.0 → 买高 1% = 100bps；配置 10bps
    assert sl["realized_deviation_bps"] == pytest.approx(100.0)
    assert sl["configured_bps"] == pytest.approx(10.0)
    assert sl["excess_bps"] == pytest.approx(90.0)
    assert sl["excess_cost_amount"] == pytest.approx(90.9)
    assert sl["matched_trades"] == 1

    cap = out["capacity"]
    assert cap["max_trade_amount"] == pytest.approx(10100.0)
    assert cap["max_trade_pct_equity"] == pytest.approx(0.101)
    assert cap["large_trade_count"] == 1
    assert cap["large_trade_amount_ratio"] == pytest.approx(1.0)
    assert cap["pressure_level"] == "高"


# ---------------------------------------------------------------------------
# 口径已过期（派生字段，不写库）
# ---------------------------------------------------------------------------
def _rec_with_snapshot(snapshot):
    return BacktestRecord(
        portfolio_strategy_id=1, name="caliber_demo",
        start_date=date(2026, 7, 29), end_date=date(2026, 7, 31),
        status="completed",
        params_snapshot=(json.dumps(snapshot) if snapshot is not None else None),
    )


def test_caliber_stale_fresh_exact_snapshot_is_not_stale():
    rec = _rec_with_snapshot({
        "dividend_mode": "exact",
        "price_caliber": {"version": "v2", "backtest_adjust": "exact"},
    })
    assert svc._caliber_stale(rec) == (False, None)
    out = svc._serialize_record(rec)
    assert out["caliber_stale"] is False
    assert out["caliber_stale_reason"] is None


def test_caliber_stale_flags_non_exact_and_missing_version():
    rec = _rec_with_snapshot({
        "dividend_mode": "front",
        "price_caliber": {"backtest_adjust": "front"},
    })
    stale, reason = svc._caliber_stale(rec)
    assert stale is True
    assert "front" in reason and "price_caliber_version" in reason

    out = svc._serialize_record(rec)
    assert out["caliber_stale"] is True
    assert out["caliber_stale_reason"] == reason


def test_caliber_stale_flags_missing_or_broken_snapshot():
    assert svc._caliber_stale(_rec_with_snapshot(None))[0] is True
    broken = _rec_with_snapshot({"x": 1})
    broken.params_snapshot = "{not-json"
    stale, reason = svc._caliber_stale(broken)
    assert stale is True and "无法解析" in reason


def test_compare_records_warns_stale_caliber_not_comparable(db_session):
    ps, _ = _seed(db_session)
    fresh = _seed_compare_record(
        db_session, ps, "fresh", [100, 110], [],
        {"dividend_mode": "exact", "price_caliber": {"version": "v2"}}, 0.1)
    old = _seed_compare_record(
        db_session, ps, "old", [100, 105], [],
        {"dividend_mode": "front"}, 0.05)
    db_session.commit()

    payload, err = svc.compare_records(db_session, [fresh.id, old.id])
    assert err is None
    assert any("口径已过期" in w and "不可与其他记录直接比较" in w
               for w in payload["warnings"])


# ---------------------------------------------------------------------------
# B1：1w/1mon 末根周期完整性复核
# ---------------------------------------------------------------------------
def _week_df(days):
    return pl.DataFrame({
        "datetime": [datetime.combine(d, datetime.min.time()) for d in days],
        "Close": [1.0] * len(days),
    })


def test_partial_period_tail_marks_incomplete_week():
    klines = {"600000.SH": {"1w": _week_df(
        [date(2026, 7, 27), date(2026, 7, 28), date(2026, 7, 29)])}}
    warnings = svc._mark_partial_period_tails(klines)
    assert warnings and "区间末端周期未完成" in warnings[0]
    assert klines["600000.SH"]["1w"]["partial_period"].to_list() == [
        False, False, True]


def test_partial_period_tail_week_complete_not_marked():
    klines = {"600000.SH": {"1w": _week_df(
        [date(2026, 7, 27), date(2026, 7, 31)])}}
    assert svc._mark_partial_period_tails(klines) == []
    assert "partial_period" not in klines["600000.SH"]["1w"].columns


def test_cost_capacity_without_slippage_param_and_empty():
    """K5：params 缺滑点时不臆造超额；无 trades/snapshots 返回 None。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000),
        _cc_snap(date(2026, 7, 30), 100000),
    ]
    out = svc.build_cost_capacity(snaps, [_cc_trade("SELL", 10.0, 1000)], {})
    assert out["slippage"]["configured_bps"] is None
    assert out["slippage"]["excess_bps"] is None
    # 无持仓快照 → 无法反推收盘价，无匹配成交
    assert out["slippage"]["matched_trades"] == 0
    assert out["slippage"]["realized_deviation_bps"] is None
    # 卖出方向不影响容量口径
    assert out["capacity"]["max_trade_pct_equity"] == pytest.approx(0.1)

    assert svc.build_cost_capacity([], [], {}) is None


def test_cost_capacity_ref_price_buy_sell_same_source():
    """有 ref_price：买卖同源（滑点前开盘价），实现滑点可与配置滑点直接相减。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000),
        _cc_snap(date(2026, 7, 30), 100000),
    ]
    trades = [
        _cc_trade("BUY", 10.1, 1000, ref_price=10.0),
        # 卖出 9.9：对己不利方向与买入相反 → sign 取反后同样记 +100bps
        _cc_trade("SELL", 9.9, 1000, ref_price=10.0),
    ]

    sl = svc.build_cost_capacity(snaps, trades, {"slippage": 0.001})["slippage"]

    assert sl["source"] == "ref_price"
    assert sl["comparable_to_configured"] is True
    assert sl["realized_slippage_bps"] == pytest.approx(100.0)
    assert sl["configured_bps"] == pytest.approx(10.0)
    assert sl["excess_bps"] == pytest.approx(90.0)
    assert sl["matched_trades"] == 2
    assert sl["coverage_ratio"] == pytest.approx(1.0)
    assert sl["ref_price_missing"] == 0
    # 兼容字段仍与实现滑点同值（老前端兜底不改变数值）
    assert sl["realized_deviation_bps"] == pytest.approx(100.0)


def test_cost_capacity_without_ref_price_falls_back_and_flags():
    """ref_price 全缺失：回退快照隐含收盘价，标记不可与配置滑点比较。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000,
                 [{"stock_code": "000001.SZ", "quantity": 1000, "market_value": "10000"}]),
        _cc_snap(date(2026, 7, 30), 100000),
    ]
    out = svc.build_cost_capacity(
        snaps, [_cc_trade("BUY", 10.1, 1000)], {"slippage": 0.001})

    sl = out["slippage"]
    assert sl["source"] == "implied_close"
    assert sl["comparable_to_configured"] is False
    # 真实滑点字段为空，只有偏离口径可读
    assert sl["realized_slippage_bps"] is None
    assert sl["realized_deviation_bps"] == pytest.approx(100.0)
    assert sl["matched_trades"] == 1


def test_cost_capacity_mixed_records_exclude_missing_ref():
    """混合记录不混算：只用有 ref_price 的样本，缺失笔数单列并给覆盖率。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000,
                 [{"stock_code": "000001.SZ", "quantity": 1000, "market_value": "10000"}]),
        _cc_snap(date(2026, 7, 30), 100000),
    ]
    trades = [
        _cc_trade("BUY", 10.1, 1000, ref_price=10.0),
        # 无参考价且隐含收盘价明显不同（10.2）：若混算会把 100bps 稀释成 -49bps
        _cc_trade("BUY", 10.2, 1000),
    ]

    sl = svc.build_cost_capacity(snaps, trades, {"slippage": 0.001})["slippage"]

    assert sl["source"] == "ref_price"
    assert sl["matched_trades"] == 1
    assert sl["ref_price_missing"] == 1
    assert sl["coverage_ratio"] == pytest.approx(0.5)
    assert sl["matched_amount"] == pytest.approx(10100.0)
    # 只算有参考价的那笔：+1% = 100bps，未被无参考价样本稀释
    assert sl["realized_slippage_bps"] == pytest.approx(100.0)


def test_cost_capacity_drag_uses_initial_capital_even_single_snapshot():
    """成本拖累占比净收益基数改用 initial_capital：首日成交只有 1 条快照也可算。"""
    snaps = [_cc_snap(date(2026, 7, 29), 101000)]
    trades = [_cc_trade("BUY", 10.1, 1000, cost=5.0)]

    ex = svc.build_cost_capacity(
        snaps, trades, {"initial_capital": "100000"})["explicit"]

    assert ex["net_profit_basis"] == "initial_capital"
    assert ex["initial_capital"] == pytest.approx(100000.0)
    assert ex["total_withdraw"] == pytest.approx(0.0)
    # 净收益 = 101000 − 100000 = 1000（旧逻辑 1 条快照 → None）
    assert ex["net_profit"] == pytest.approx(1000.0)
    assert ex["gross_profit"] == pytest.approx(1005.0)
    assert ex["cost_drag_ratio"] == pytest.approx(round(5.0 / 1005.0, 4))


def test_cost_capacity_drag_falls_back_without_initial_capital():
    """旧记录缺 initial_capital：保持「末条快照 − 首条快照」，单条快照仍为空。"""
    snaps = [_cc_snap(date(2026, 7, 29), 101000)]
    ex = svc.build_cost_capacity(
        snaps, [_cc_trade("BUY", 10.1, 1000, cost=5.0)], {})["explicit"]

    assert ex["net_profit_basis"] == "first_snapshot"
    assert ex["net_profit"] is None
    assert ex["cost_drag_ratio"] is None


def test_cost_capacity_re_adds_equity_cap_distribute_withdraw():
    """equity_cap distribute 出金回加：出金前总资产 − 当日快照 = 出金额，
    净收益 = 期末总资产 − 初始本金 + 累计出金；非 distribute 事件不计入。"""
    day1, day2 = date(2026, 7, 29), date(2026, 7, 30)
    snaps = [_cc_snap(day1, 100000), _cc_snap(day2, 101000)]
    decisions = [
        # 出金前总资产 106000，日终扣 5000 后快照 101000
        SimpleNamespace(
            gate="equity_cap", action="distribute",
            bar_time=datetime.combine(day2, datetime.min.time()),
            actual_value=106000.0, param_value=100000.0),
        # 同闸门但未出金（现金不足）不计入
        SimpleNamespace(
            gate="equity_cap", action="skip",
            bar_time=datetime.combine(day1, datetime.min.time()),
            actual_value=100000.0, param_value=100000.0),
    ]
    trades = [_cc_trade("BUY", 10.1, 1000, cost=5.0, day=day2)]

    ex = svc.build_cost_capacity(
        snaps, trades,
        {"initial_capital": 100000, "equity_cap_mode": "distribute"},
        decisions=decisions)["explicit"]

    assert ex["total_withdraw"] == pytest.approx(5000.0)
    assert ex["withdraw_events"] == 1
    # 净收益 = 101000 − 100000 + 5000 = 6000
    assert ex["net_profit"] == pytest.approx(6000.0)
    assert ex["gross_profit"] == pytest.approx(6005.0)
    assert ex["cost_drag_ratio"] == pytest.approx(round(5.0 / 6005.0, 4))


def test_cost_capacity_slippage_is_amount_weighted_and_declared():
    """成本栏实现滑点 = 成交额加权（按金额占比加权，非逐笔等权）并标注 weighting。"""
    snaps = [
        _cc_snap(date(2026, 7, 29), 100000),
        _cc_snap(date(2026, 7, 30), 100000),
    ]
    trades = [
        _cc_trade("BUY", 10.10, 100, ref_price=10.0),   # 100bps，成交额 1010
        _cc_trade("SELL", 9.99, 1000, ref_price=10.0),  # 10bps，成交额 9990
    ]
    sl = svc.build_cost_capacity(
        snaps, trades, {"slippage": 0.001})["slippage"]

    assert sl["weighting"] == "amount_weighted"
    # (100×1010 + 10×9990) / 11000 ≈ 18.2636bps；逐笔等权会是 55bps（输出四舍五入 2 位）
    assert sl["realized_slippage_bps"] == pytest.approx(
        round((0.01 * 1010 + 0.001 * 9990) / 11000 * 10000, 2))


def test_capital_caliber_caps_denominator_after_nav_reaches_capacity():
    """P1：有效名额取双闸严格值；封顶后按固定 C 计算日收益与回撤。"""
    days = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6),
            date(2025, 1, 7), date(2025, 1, 8)]
    values = [8_000_000, 10_000_000, 14_000_000, 7_000_000, 16_000_000]
    snaps = [SimpleNamespace(snap_date=d, total_value=v, market_value=v / 2)
             for d, v in zip(days, values)]
    params = {"max_holdings": 30,
              "strategies": [{"max_positions": 20, "max_order_amount": 600000}]}
    out = svc.build_capital_caliber(snaps, [], params)
    assert out["portfolio_max_holdings"] == 30
    assert out["max_holdings"] == 20
    assert out["capacity"] == 12_000_000
    assert out["seg_start"] == "2025-01-06"
    assert [p["capacity_nav"] for p in out["series"]] == [
        8_000_000, 10_000_000, 12_000_000, 5_000_000, 14_000_000]
    # NAV 从 14M 回撤到 7M = 50%；固定 12M 的峰谷差 7M = 58.33%。
    assert out["nav"]["max_drawdown"] == pytest.approx(0.5, abs=1e-4)
    assert out["capacity_metrics"]["max_drawdown"] == pytest.approx(
        7 / 12, abs=1e-4)
    # 固定本金不复利：2 天收益 2/12，按实际日历跨度简单年化。
    assert out["capacity_metrics"]["annual_return"] == pytest.approx(30.4375)
    metrics = out["capacity_metrics"]
    assert metrics["sharpe_ratio"] == pytest.approx(
        (metrics["annual_return"] - 0.02) / metrics["volatility"], abs=0.001)
    assert out["capacity_metrics"]["total_return"] == pytest.approx(2 / 12, abs=1e-6)
    assert out["capacity_metrics"]["absolute_pnl"] == 2_000_000
    assert out["yearly"][0]["capacity_pnl"] == 2_000_000
    assert out["yearly"][0]["capacity_return"] == pytest.approx(2 / 12)


def test_signal_funnel_aggregates_competition_and_keeps_counterfactuals():
    decisions = [
        {"gate": "open_slot_allocation", "requested_qty": 6, "final_qty": 4},
        {"gate": "open_slot_allocation", "requested_qty": 3, "final_qty": 1},
        {"gate": "max_holdings", "action": "block"},
        {"gate": "max_positions_full", "action": "block"},
        {"gate": "open_qty_too_small", "action": "block"},
    ]
    trades = [SimpleNamespace(trade_type="BUY", signal_type="OPEN")] * 4
    cf = {"overall": {"5": {"n": 2, "mean": 0.03}}}
    out = svc.build_signal_funnel(decisions, trades, cf)
    assert out["candidates"] == 9
    assert out["allocated"] == 5
    assert out["slot_rejected"] == 2
    assert out["open_fills"] == 4
    assert out["allocation_rate"] == pytest.approx(5 / 9)
    assert out["fill_rate"] == pytest.approx(0.8)
    assert out["counterfactuals"] is cf
    assert out["blocked_by_gate"][0]["count"] == 1


def test_fixed_capital_drawdown_uses_capacity_after_equity_grows():
    """E 从 12M 增至 18M 后跌回 12M：固定本金回撤 50%，不是 6/18。"""
    days = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
    snaps = [SimpleNamespace(snap_date=d, total_value=v, market_value=0)
             for d, v in zip(days, [14_000_000, 20_000_000, 14_000_000])]
    params = {"max_holdings": 20,
              "strategies": [{"max_positions": 20, "max_order_amount": 600000}]}
    out = svc.build_capital_caliber(snaps, [], params)
    assert [p["capacity_nav"] for p in out["series"]] == [
        12_000_000, 18_000_000, 12_000_000]
    assert out["capacity_metrics"]["max_drawdown"] == pytest.approx(0.5)
    assert out["yearly"][0]["capacity_max_drawdown"] == pytest.approx(0.5)


def test_capital_caliber_requires_frozen_position_and_amount_caps():
    snap = SimpleNamespace(snap_date=date(2025, 1, 2), total_value=1,
                           market_value=0)
    assert svc.build_capital_caliber([snap, snap], [], {}) is None
    assert svc.build_capital_caliber(
        [snap, snap], [], {"max_holdings": 20, "strategies": []}) is None


def test_capital_caliber_multi_strategy_capacity_sums_per_strategy_caps():
    """多策略容量 = Σ(仓位上限×该策略单仓上限)，不是「名额×最小单仓」。

    A 10 仓×60 万 + B 10 仓×30 万：真实可部署 900 万；旧口径给 600 万，
    会把容量年化虚高 50%。
    """
    days = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
    snaps = [SimpleNamespace(snap_date=d, total_value=v, market_value=0)
             for d, v in zip(days, [10_000_000, 12_000_000, 13_000_000])]
    params = {"max_holdings": 30, "strategies": [
        {"max_positions": 10, "max_order_amount": 600_000},
        {"max_positions": 10, "max_order_amount": 300_000},
    ]}
    out = svc.build_capital_caliber(snaps, [], params)
    assert out["max_holdings"] == 20
    assert out["strategy_capacity"] == 9_000_000
    assert out["capacity"] == 9_000_000
    assert "策略级可部署" in out["capacity_note"]

    # 组合名额上限小于策略合计时，用「名额 × 最大单仓」封顶
    params["max_holdings"] = 10
    out2 = svc.build_capital_caliber(snaps, [], params)
    assert out2["capacity"] == 6_000_000


def test_capital_caliber_nav_column_uses_same_window_as_capacity():
    """净值口径必须取切换日之后：全期与同区间的年化差距不能被抹平。"""
    days = [date(2024, 1, 2), date(2024, 1, 3),
            date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
    values = [1_000_000, 2_000_000, 12_000_000, 13_000_000, 24_000_000]
    snaps = [SimpleNamespace(snap_date=d, total_value=v, market_value=0)
             for d, v in zip(days, values)]
    params = {"max_holdings": 20,
              "strategies": [{"max_positions": 20, "max_order_amount": 600_000}]}
    out = svc.build_capital_caliber(snaps, [], params)
    assert out["seg_start"] == "2025-01-02"
    # 全期：100 万 → 2400 万 = +2300%
    assert out["nav_full"]["total_return"] == pytest.approx(23.0, abs=1e-6)
    # 同区间：1200 万 → 2400 万 = +100%
    assert out["nav"]["total_return"] == pytest.approx(1.0, abs=1e-6)
    assert out["nav_scope"] == "since_seg_start"
    assert out["version"] == "capital_caliber_v3"


def test_capital_caliber_yearly_utilization_null_before_cap_active():
    """封顶前不计算容量利用率：此前资金随净值缩放，除以固定容量是伪低值。"""
    days = [date(2024, 12, 30), date(2024, 12, 31),
            date(2025, 1, 2), date(2025, 1, 3)]
    values = [1_000_000, 1_100_000, 12_000_000, 12_500_000]
    snaps = [SimpleNamespace(snap_date=d, total_value=v, market_value=v / 4)
             for d, v in zip(days, values)]
    params = {"max_holdings": 20,
              "strategies": [{"max_positions": 20, "max_order_amount": 600_000}]}
    out = svc.build_capital_caliber(snaps, [], params)
    by_year = {row["year"]: row for row in out["yearly"]}
    assert by_year[2024]["avg_capacity_utilization"] is None
    assert by_year[2024]["capacity_return"] is None
    assert by_year[2025]["avg_capacity_utilization"] is not None
    # 2025 不是跨切换日的年份（切换日就是 2025-01-02），不标部分
    assert by_year[2025]["capacity_partial"] is False


def test_signal_funnel_counts_single_candidate_bars_so_fill_rate_stays_below_one():
    """单候选 bar 也落事件后，allocated 与 open_fills 同口径，比率不再 >100%。"""
    decisions = [
        {"gate": "open_slot_allocation", "requested_qty": 6, "final_qty": 4,
         "param_name": "open_rank_mode"},
        {"gate": "open_slot_allocation", "requested_qty": 3, "final_qty": 1,
         "param_name": "open_rank_mode"},
        {"gate": "open_slot_allocation", "requested_qty": 1, "final_qty": 1,
         "param_name": "open_rank_mode"},
    ]
    trades = [SimpleNamespace(trade_type="BUY", signal_type="OPEN")] * 4
    out = svc.build_signal_funnel(decisions, trades, None)
    assert out["scope"] == "all_open_bars"
    assert out["candidates"] == 10
    assert out["allocated"] == 6
    assert out["open_fills"] == 4
    assert out["fill_rate"] == pytest.approx(4 / 6)
    assert out["fill_rate_scope_mismatch"] is False
    assert out["version"] == "signal_funnel_v2"


def test_execution_audit_does_not_count_price_limit_allow_as_defer():
    from core.engine.backtest_engine import build_execution_audit
    decisions = [
        {"gate": "price_limit", "action": "allow"},
        {"gate": "price_limit", "action": "defer"},
        {"gate": "no_market_data", "action": "defer"},
    ]
    out = build_execution_audit(decisions, [], {"buy_orders": 2}, {})
    assert out["price_limit_defer"] == 1
    assert out["price_limit_allow"] == 1
    assert out["defer_events"] == 2
    assert out["version"] == "execution_audit_v3"


def test_execution_audit_deduplicates_approval_and_fill_cap_events():
    from core.engine.backtest_engine import build_execution_audit
    base = {"bar_time": "2026-01-02 09:30", "portfolio_id": 1,
            "strategy_id": 2, "stock_code": "000001.SZ",
            "param_name": "max_order_amount", "param_value": 30000}
    decisions = [
        {**base, "gate": "order_amount_cap", "action": "shrink",
         "requested_qty": 4000, "final_qty": 3000},
        {**base, "gate": "order_amount_cap", "action": "shrink",
         "requested_qty": 3000, "final_qty": 2300},
        {**base, "gate": "single_open_budget_guard", "action": "reject",
         "param_name": "single_open_budget", "param_value": 20000},
        {**base, "gate": "single_open_budget_guard", "action": "shrink",
         "param_name": "single_open_budget", "param_value": 20000},
    ]
    out = build_execution_audit(decisions, [], {"buy_orders": 1}, {})
    assert out["amount_cap_hits"] == 1
    assert out["amount_cap_hit_rate"] == 1.0
    assert out["single_open_budget_hits"] == 1
    assert out["single_open_budget_hit_rate"] == 1.0


def test_drawdown_episode_has_recovery_and_fifo_realized_attribution():
    days = [datetime(2025, 1, i) for i in (2, 3, 6, 7)]
    snaps = [SimpleNamespace(snap_date=d.date(), total_value=v)
             for d, v in zip(days, [100, 120, 90, 120])]
    trades = [
        SimpleNamespace(bar_time=days[0], stock_code="600000.SH", strategy_id=1,
                        trade_type="BUY", quantity=100, amount=10000,
                        commission=0, stamp_duty=0, transfer_fee=0),
        SimpleNamespace(bar_time=days[2], stock_code="600000.SH", strategy_id=1,
                        trade_type="SELL", quantity=100, amount=9000,
                        commission=0, stamp_duty=0, transfer_fee=0),
    ]
    out = svc.build_drawdown_episodes(snaps, trades)
    assert len(out) == 1
    assert out[0]["depth"] == pytest.approx(0.25)
    assert out[0]["recovery_date"] == "2025-01-07"
    assert out[0]["contributors"][0]["key"] == "600000.SH"
    assert out[0]["contributors"][0]["realized_pnl"] == -1000
    assert out[0]["attribution_basis"] == "trade_fifo_realized_only"
    assert out[0]["attribution_applicable"] is True


def test_drawdown_episode_marks_attribution_not_applicable_without_sells():
    """2~3 天的急跌回撤里没有卖出成交，不给 −26 元的伪贡献。"""
    days = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
    snaps = [SimpleNamespace(snap_date=d, total_value=v)
             for d, v in zip(days, [10_000_000, 9_500_000, 10_100_000])]
    trades = [SimpleNamespace(bar_time=datetime(2024, 12, 20),
                              stock_code="600000.SH", strategy_id=1,
                              trade_type="BUY", quantity=100, amount=10000,
                              commission=0, stamp_duty=0, transfer_fee=0)]
    out = svc.build_drawdown_episodes(snaps, trades)
    assert len(out) == 1
    assert out[0]["attribution_applicable"] is False
    assert out[0]["sell_count"] == 0
    assert out[0]["contributors"] == []
    assert out[0]["strategy_contributors"] == []


def test_reconciliation_passes_and_flags_nav_identity_error():
    days = [date(2025, 1, 2), date(2025, 1, 3)]
    snaps = [
        SimpleNamespace(snap_date=days[0], total_value=10000, cash=9000,
                        market_value=1000, daily_return=None, cumulative_return=0),
        SimpleNamespace(snap_date=days[1], total_value=10100, cash=9000,
                        market_value=1100, daily_return=0.01, cumulative_return=0.01),
    ]
    trades = [SimpleNamespace(
        bar_time=datetime(2025, 1, 2), trade_type="BUY", quantity=100,
        price=10, amount=1000, commission=0, stamp_duty=0, transfer_fee=0)]
    params = {"initial_capital": 10000, "corporate_actions": {"enabled": False}}
    evaluations = {"total_return": 0.01, "max_drawdown": 0}
    out = svc.build_reconciliation(snaps, trades, params, evaluations)
    assert out["status"] == "ok"
    assert all(c["passed"] is not False for c in out["checks"])
    snaps[1].total_value = 10101
    bad = svc.build_reconciliation(snaps, trades, params, evaluations)
    assert bad["status"] == "error"
    assert next(c for c in bad["checks"] if c["key"] == "nav_identity")["passed"] is False


def test_reconciliation_cumulative_uses_initial_capital_including_first_day():
    """首日有盈亏时，落库与勾稽均从初始本金起算。"""
    raw = [
        {"snap_date": date(2024, 1, 2), "total_value": 110, "cash": 100, "market_value": 10},
        {"snap_date": date(2024, 1, 3), "total_value": 121, "cash": 100, "market_value": 21},
    ]
    valued = svc._with_returns(raw, 100)
    assert valued[0]["daily_return"] == pytest.approx(0.1)
    assert valued[0]["cumulative_return"] == pytest.approx(0.1)
    assert valued[1]["cumulative_return"] == pytest.approx(0.21)
    stored = [SimpleNamespace(**s) for s in valued]
    out = svc.build_reconciliation(stored, [], {"initial_capital": 100})
    check = next(c for c in out["checks"] if c["key"] == "cumulative_return")
    assert check["passed"] is True
    assert check["max_error"] <= check["tolerance"]
    assert out["status"] == "ok"


def test_aggregate_run_group_carries_each_portfolio_forward():
    """成员缺口日前值携带，合计收益按初始总资金而不是首个合计日末。"""
    per = {
        1: {"snapshots": [
            {"snap_date": date(2024, 1, 2), "total_value": 80},
            {"snap_date": date(2024, 1, 3), "total_value": 90},
        ]},
        2: {"snapshots": [
            {"snap_date": date(2024, 1, 2), "total_value": 100},
            # 次日缺快照：必须携带 100，不能把组合净值从 180 错降到 90。
        ]},
    }
    out = svc.aggregate_run_group(per, Decimal("200"))
    assert [Decimal(r["total_value"]) for r in out["series"]] == [Decimal("180"), Decimal("190")]
    assert out["final_value"] == "190"
    assert out["total_return"] == -0.05


def test_aggregate_run_group_includes_member_nav_curves():
    """聚合结果含成员对齐全局日期轴的曲线与初始资金，供前端多曲线叠加。"""
    per = {
        1: {"snapshots": [
            {"snap_date": date(2024, 1, 2), "total_value": 90},
            {"snap_date": date(2024, 1, 3), "total_value": 100},
        ]},
        2: {"snapshots": [
            {"snap_date": date(2024, 1, 3), "total_value": 210},
        ]},
    }
    out = svc.aggregate_run_group(
        per, Decimal("300"), {1: Decimal("100"), 2: Decimal("200")})
    by_id = {p["portfolio_strategy_id"]: p for p in out["portfolios"]}
    p1, p2 = by_id[1], by_id[2]
    assert p1["initial_capital"] == "100"
    assert [r["total_value"] for r in p1["series"]] == ["90", "100"]
    # 成员 2 首日无快照 → null；次日有值 210（不回填首日 0 以免曲线失真）
    assert p2["initial_capital"] == "200"
    assert [r["date"] for r in p2["series"]] == ["2024-01-02", "2024-01-03"]
    assert [r["total_value"] for r in p2["series"]] == [None, "210"]
    # 合计曲线仍按缺口日前值携带，不受成员曲线 null 影响
    assert [Decimal(r["total_value"]) for r in out["series"]] == [
        Decimal("90"), Decimal("310")]


def test_aggregate_run_group_member_initial_fallback():
    """未显式给成员初始资金时退回首个快照市值，避免前端归一除 0。"""
    per = {1: {"snapshots": [
        {"snap_date": date(2024, 1, 2), "total_value": 80},
    ]}}
    out = svc.aggregate_run_group(per, Decimal("80"))
    assert out["portfolios"][0]["initial_capital"] == "80"


def test_build_pool_pit_snapshot_marks_override_and_coverage():
    """共享 PIT 快照构造：source/覆盖起点/区间开放/成分完整度与单组合同口径。"""
    class _Q:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *a, **k):
            return self

        def distinct(self):
            return self

        def all(self):
            return self.rows

    class _DB:
        def __init__(self, rows):
            self.rows = rows
            self.columns = None

        def query(self, *a, **k):
            self.columns = a
            return _Q(self.rows)

    class _TL:
        coverage_from = date(2024, 4, 30)
        coverage_open = True

        def __len__(self):
            return 3

        def digest(self):
            return "abc"

    ps = SimpleNamespace(stock_pool_id=1)
    _db = _DB([("pit_complete", None), ("pit_complete", None),
               ("pit_complete", None)])
    snap = svc.build_pool_pit_snapshot(
        _db, ps, SimpleNamespace(pool_pit_enabled=True),
        True, _TL(), {"000001.SZ", "000002.SZ"})
    # 判定只读 quality 列（2026-12-24；note 仅在 quality 为 NULL 时回退）
    assert _db.columns[0] is StockPoolMembership.quality
    assert snap["enabled"] is True
    assert snap["source"] == "run_override"
    assert snap["digest"] == "abc"
    assert snap["interval_count"] == 3
    assert snap["coverage_from"] == "2024-04-30"
    assert snap["coverage_open"] is True
    assert snap["quality"] == "complete"
    assert snap["quality_counts"] == {"complete": 3}
    assert snap["signal_universe_count"] == 2

    off = svc.build_pool_pit_snapshot(
        _DB([]), ps, SimpleNamespace(pool_pit_enabled=None),
        False, None, None)
    assert off["enabled"] is False
    assert off["source"] == "portfolio"
    assert off["interval_count"] == 0
    assert off["coverage_from"] is None
    assert off["coverage_open"] is False
    assert off["quality"] is None
    assert off["quality_counts"] == {}
    assert off["signal_universe_count"] == 0


def test_build_pool_pit_snapshot_quality_branches(db_session):
    """口径四态 + 存量回退 + 混合池多数表决。

    - quality 列优先（pit_complete 归一成 complete）
    - quality 为 NULL 时回退 note：month_end_snapshot / pit_complete / in_date_only
      —— 月末快照反推是已知口径，不能算 unknown
    - quality 与 note 都给不出线索才 unknown
    - 混合池按「期次最多的口径」定标签，并列时取更不确定的一方
    """
    ps, _ = _seed(db_session)

    class _TL:
        coverage_from = date(2024, 1, 1)
        coverage_open = True

        def __len__(self):
            return 3

        def digest(self):
            return "abc"

    req = SimpleNamespace(pool_pit_enabled=True)

    def _seed_rows(specs):
        """specs: [(code, quality, note)]，覆盖式重建三行区间。"""
        db_session.query(StockPoolMembership).delete()
        db_session.commit()
        db_session.add_all([
            StockPoolMembership(
                pool_id=ps.stock_pool_id, stock_code=code,
                effective_from=date(2024, 1, 1), effective_to=None,
                source="index_history", quality=quality, note=note)
            for code, quality, note in specs])
        db_session.commit()

    def _snap():
        return svc.build_pool_pit_snapshot(db_session, ps, req, True, _TL(), set())

    codes = ("000001.SZ", "600000.SH", "300750.SZ")

    # 1) 存量行现状：quality 全 NULL、note=month_end_snapshot → 月末快照（非 unknown）
    _seed_rows([(c, None, "month_end_snapshot") for c in codes])
    snap = _snap()
    assert snap["quality"] == "month_end_snapshot"
    assert snap["quality_counts"] == {"month_end_snapshot": 3}

    # 2) 存量行 note=pit_complete → complete（回退读 note 兼容）
    _seed_rows([(c, None, "pit_complete") for c in codes])
    snap = _snap()
    assert snap["quality"] == "complete"
    assert snap["quality_counts"] == {"complete": 3}

    # 3) quality 与 note 都为空 → unknown
    _seed_rows([(c, None, None) for c in codes])
    snap = _snap()
    assert snap["quality"] == "unknown"
    assert snap["quality_counts"] == {"unknown": 3}

    # 4) quality 列优先于 note（月末快照的池重新导入成 in_date_only）
    _seed_rows([(c, "in_date_only", "month_end_snapshot") for c in codes])
    snap = _snap()
    assert snap["quality"] == "in_date_only"

    # 5) 混合池按期次多数：2 月末快照 + 1 完整 → month_end_snapshot
    _seed_rows([("000001.SZ", None, "month_end_snapshot"),
                ("600000.SH", None, "month_end_snapshot"),
                ("300750.SZ", "pit_complete", None)])
    snap = _snap()
    assert snap["quality"] == "month_end_snapshot"
    assert snap["quality_counts"] == {"month_end_snapshot": 2, "complete": 1}

    # 6) 并列（1:1:1）取更不确定的一方：unknown
    _seed_rows([("000001.SZ", None, "month_end_snapshot"),
                ("600000.SH", "pit_complete", None),
                ("300750.SZ", None, None)])
    snap = _snap()
    assert snap["quality"] == "unknown"
    assert snap["quality_counts"] == {
        "month_end_snapshot": 1, "complete": 1, "unknown": 1}

    # 7) TQ 同步推算口径（2026-12-25 新值）：单独标注，不并进 unknown，
    #    也不与月末快照混同（构造数据；真实库无此值，老池结论不变）
    _seed_rows([(c, "tq_snapshot", "TQ指数同步，生效日 2026-12-25")
                for c in codes])
    snap = _snap()
    assert snap["quality"] == "tq_snapshot"
    assert snap["quality_counts"] == {"tq_snapshot": 3}




def test_multi_request_accepts_pit_and_extra_options():
    """多组合请求模型补齐 PIT 三态与行业/随机滑点覆盖，不再被 pydantic 丢弃。"""
    from core.api.backtest import MultiBacktestRequest, _validate_multi_request

    req = MultiBacktestRequest(
        portfolio_strategy_ids=[1, 2],
        start_date=date(2024, 1, 1),
        end_date=date(2024, 6, 1),
        pool_pit_enabled=True,
        industry_settings={"enabled": True},
        stochastic_slippage_bps=5,
        stochastic_seed=7,
    )
    assert req.pool_pit_enabled is True
    assert req.industry_settings == {"enabled": True}
    assert req.stochastic_slippage_bps == 5
    assert req.stochastic_seed == 7
    assert _validate_multi_request(req) is None


def test_reconciliation_deducts_corporate_dividend_cash():
    """分红现金不走成交明细（2026-12-08）：按 corporate_action 事件逐笔抵扣后无差额。"""
    days = [date(2025, 1, 2), date(2025, 1, 3)]
    snaps = [
        SimpleNamespace(snap_date=days[0], total_value=100000.0, cash=100000.0,
                        market_value=0.0, daily_return=None, cumulative_return=0.0),
        SimpleNamespace(snap_date=days[1], total_value=100573.0, cash=100573.0,
                        market_value=0.0, daily_return=0.00573,
                        cumulative_return=0.00573),
    ]
    decisions = [{
        "gate": "corporate_action", "action": "apply",
        "param_name": "cash_dividend", "param_value": 573.0,
        "bar_time": "2025-01-03T00:00:00",
    }]
    out = svc.build_reconciliation(
        snaps, [], {"initial_capital": 100000.0}, None, None, decisions)
    check = next(c for c in out["checks"] if c["key"] == "cash_flow")
    assert check["max_error"] == pytest.approx(0.0)
    assert check["passed"] is True
    assert "逐笔抵扣现金分红 573.00 元" in check["note"]
    # 旧记录形态（无事件数值）仍如实报差额，不被静默吞掉
    legacy = svc.build_reconciliation(snaps, [], {"initial_capital": 100000.0})
    legacy_check = next(c for c in legacy["checks"] if c["key"] == "cash_flow")
    assert legacy_check["max_error"] == pytest.approx(573.0)


def test_reconciliation_trade_amount_allows_price_storage_rounding():
    """Numeric(10,3) 价格与未舍入成交额之间的末位差异不是错账。"""
    days = [date(2025, 1, 2), date(2025, 1, 3)]
    snaps = [SimpleNamespace(snap_date=d, total_value=1000000, cash=1000000,
                             market_value=0, daily_return=None, cumulative_return=0)
             for d in days]
    trade = SimpleNamespace(
        bar_time=datetime(2025, 1, 2), trade_type="BUY", quantity=257500,
        price=Decimal("2.336"), amount=Decimal("601641.11"),
        commission=0, stamp_duty=0, transfer_fee=0)
    out = svc.build_reconciliation(snaps, [trade], {"initial_capital": 1000000})
    check = next(c for c in out["checks"] if c["key"] == "trade_amount")
    assert check["max_error"] == pytest.approx(121.11)
    assert check["passed"] is True
    trade.amount = Decimal("601741.11")
    bad = svc.build_reconciliation(snaps, [trade], {"initial_capital": 1000000})
    assert next(c for c in bad["checks"] if c["key"] == "trade_amount")["passed"] is False


def test_reconciliation_trade_amount_checks_each_trade_threshold():
    """大单误差在自身阈值内，也不能掩盖小单超过自身阈值。"""
    snaps = [
        SimpleNamespace(snap_date=date(2026, 1, 5), total_value=10000, cash=10000,
                        market_value=0, daily_return=None, cumulative_return=None),
        SimpleNamespace(snap_date=date(2026, 1, 6), total_value=10000, cash=10000,
                        market_value=0, daily_return=None, cumulative_return=None),
    ]
    large = SimpleNamespace(
        bar_time=datetime(2026, 1, 5), trade_type="BUY", quantity=257500,
        price=10, amount=Decimal("2575121.11"), commission=0, stamp_duty=0, transfer_fee=0)
    small = SimpleNamespace(
        bar_time=datetime(2026, 1, 5), trade_type="BUY", quantity=100,
        price=10, amount=Decimal("1000.06"), commission=0, stamp_duty=0, transfer_fee=0)

    out = svc.build_reconciliation(snaps, [large, small], {"initial_capital": 10000})
    check = next(c for c in out["checks"] if c["key"] == "trade_amount")
    assert check["max_error"] == pytest.approx(121.11)
    assert check["tolerance_label"] == "逐笔：0.005 + 0.0005 × 数量"
    assert check["passed"] is False
    assert "超阈 1 笔" in check["note"]


def test_reconciliation_cumulative_cash_catches_repeated_small_drift():
    """逐日误差均低于 0.05 时，累计现金检查仍须发现同向漂移。"""
    snaps = [
        SimpleNamespace(
            snap_date=date(2026, 1, 1) + timedelta(days=i),
            total_value=10000 - 0.01 * i, cash=10000 - 0.01 * i,
            market_value=0, daily_return=None, cumulative_return=None)
        for i in range(101)
    ]
    out = svc.build_reconciliation(snaps, [], {"initial_capital": 10000})
    daily = next(c for c in out["checks"] if c["key"] == "cash_flow")
    cumulative = next(c for c in out["checks"] if c["key"] == "cash_cumulative")
    assert daily["passed"] is True
    assert cumulative["passed"] is False
    assert cumulative["max_error"] == pytest.approx(1.0)
    assert out["status"] == "error"


def test_reconciliation_external_cash_gap_marks_material_review():
    def run(last_cash):
        snaps = [
            SimpleNamespace(snap_date=date(2026, 1, 5), total_value=2000000,
                            cash=2000000, market_value=0, daily_return=None,
                            cumulative_return=None),
            SimpleNamespace(snap_date=date(2026, 1, 6), total_value=last_cash,
                            cash=last_cash, market_value=0, daily_return=None,
                            cumulative_return=None),
        ]
        return svc.build_reconciliation(
            snaps, [], {"initial_capital": 2000000,
                        "corporate_actions": {"enabled": True}})

    small = run(1999999.91)
    small_cash = next(c for c in small["checks"] if c["key"] == "cash_flow")
    assert small_cash["passed"] is False
    assert small_cash["severity"] == "info"
    assert small["status"] == "warning"

    large = run(1973721.70)
    for key in ("cash_flow", "cash_cumulative"):
        check = next(c for c in large["checks"] if c["key"] == key)
        assert check["max_error"] == pytest.approx(26278.30)
        assert check["passed"] is False
        assert check["severity"] == "warning"
    assert large["status"] == "warning"


def test_reconciliation_duplicate_strategy_day_is_not_double_counted():
    snaps = [SimpleNamespace(
        snap_date=date(2026, 1, 5), total_value=500, cash=500, market_value=0,
        daily_return=None, cumulative_return=None)]
    strategies = [{
        "strategy_id": 1,
        "curve": [
            {"snap_date": "2026-01-05", "total_value": 500},
            {"snap_date": "2026-01-05", "total_value": 500},
        ],
    }]
    out = svc.build_reconciliation(
        snaps, [], {"initial_capital": 500}, strategy_snapshots=strategies)
    check = next(c for c in out["checks"] if c["key"] == "strategy_sum")
    assert check["max_error"] == 0
    assert check["passed"] is False
    assert "1 条重复快照" in check["note"]


# ---------------------------------------------------------------------------
# 组合级流动性口径（2026-12-05）：run 级 > 组合级 > 旧行为默认
# ---------------------------------------------------------------------------
def test_resolve_liquidity_caliber_priority():
    """run 显式覆盖组合默认；组合默认优先于旧行为；缺失/非法一律回落默认。"""
    class _Ps:
        def __init__(self, lc):
            self.liquidity_caliber = lc

    # 无组合、无 run → 旧行为默认
    assert svc.resolve_liquidity_caliber(_Req()) == ("same_day_bar", "default")
    # 组合级默认（NULL/空串/非法都当未配置）
    assert svc.resolve_liquidity_caliber(_Req(), _Ps("prev5d_avg")) == (
        "prev5d_avg", "portfolio")
    assert svc.resolve_liquidity_caliber(_Req(), _Ps(None)) == (
        "same_day_bar", "default")
    assert svc.resolve_liquidity_caliber(_Req(), _Ps("bad")) == (
        "same_day_bar", "default")
    # run 级显式优先于组合级
    assert svc.resolve_liquidity_caliber(
        _Req(liquidity_caliber="same_day_bar"), _Ps("prev5d_avg")) == (
        "same_day_bar", "run")
    assert svc.resolve_liquidity_caliber(
        _Req(liquidity_caliber="prev5d_avg"), _Ps("same_day_bar")) == (
        "prev5d_avg", "run")
    # run 非法值不算显式，回落组合级
    assert svc.resolve_liquidity_caliber(
        _Req(liquidity_caliber="bad"), _Ps("prev5d_avg")) == (
        "prev5d_avg", "portfolio")


def test_snapshot_records_caliber_source(db_session, monkeypatch):
    """组合级口径生效时，快照里的口径与来源都要反映组合配置。"""
    ps, _ = _seed(db_session)
    ps.liquidity_caliber = "prev5d_avg"
    db_session.commit()
    monkeypatch.setattr(svc, "build_klines", lambda ps, start, end, db=None, dividend_mode="front", **kw: _mock_klines())
    monkeypatch.setattr(svc, "build_signal_cache", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "build_benchmark_data", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "safe_compute_crisis_alpha", lambda *a, **kw: None)
    monkeypatch.setattr(svc.BacktestEngine, "run", lambda self, portfolio, **kw: dict(_NO_TRADES_RESULT))
    svc.run_backtest(db_session, ps, _Req())
    rec = db_session.query(svc.BacktestRecord).order_by(
        svc.BacktestRecord.id.desc()).first()
    data = json.loads(rec.params_snapshot)
    assert data["liquidity_caliber"] == "prev5d_avg"
    assert data["liquidity_caliber_source"] == "portfolio"


# ---------------------------------------------------------------------------
# 组合级滑点分母口径（2026-12-05）：run 级 > 组合级 > 旧行为默认
# ---------------------------------------------------------------------------
def test_resolve_slippage_caliber_priority():
    class _Ps:
        def __init__(self, sc):
            self.slippage_caliber = sc

    assert svc.resolve_slippage_caliber(_Req()) == ("same_day_bar", "default")
    assert svc.resolve_slippage_caliber(_Req(), _Ps("prev5d_avg")) == (
        "prev5d_avg", "portfolio")
    assert svc.resolve_slippage_caliber(_Req(), _Ps(None)) == (
        "same_day_bar", "default")
    assert svc.resolve_slippage_caliber(_Req(), _Ps("bad")) == (
        "same_day_bar", "default")
    assert svc.resolve_slippage_caliber(
        _Req(slippage_caliber="same_day_bar"), _Ps("prev5d_avg")) == (
        "same_day_bar", "run")
    assert svc.resolve_slippage_caliber(
        _Req(slippage_caliber="bad"), _Ps("prev5d_avg")) == (
        "prev5d_avg", "portfolio")


def test_slippage_caliber_opt_in_reaches_engine_and_snapshot(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    captured = {}

    def _fake_run(self, portfolio, **kw):
        captured.update(kw)
        return dict(_NO_TRADES_RESULT)

    _patch_data_layer(monkeypatch)
    monkeypatch.setattr(svc.BacktestEngine, "run", _fake_run)
    rid = svc.run_backtest(
        db_session, ps, _req(name="snap_slip_prev5d",
                             slippage_caliber="prev5d_avg"))["record_id"]
    data = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert data["slippage_caliber"] == "prev5d_avg"
    assert data["slippage_caliber_source"] == "run"
    assert (captured.get("run_options") or {}).get("slippage_caliber") == "prev5d_avg"
    # 与流动性口径彼此独立：显式滑点口径不改动成交量闸门口径
    assert data["liquidity_caliber"] == "same_day_bar"


def test_slippage_caliber_from_portfolio_reaches_snapshot(db_session, monkeypatch):
    ps, _ = _seed(db_session)
    ps.slippage_caliber = "prev5d_avg"
    db_session.commit()
    _patch_data_layer(monkeypatch, _NO_TRADES_RESULT)
    rid = svc.run_backtest(db_session, ps, _req(name="snap_slip_portfolio"))["record_id"]
    data = json.loads(db_session.get(BacktestRecord, rid).params_snapshot)
    assert data["slippage_caliber"] == "prev5d_avg"
    assert data["slippage_caliber_source"] == "portfolio"


# ===========================================================================
# 回测退出模式（exit_mode）参数快照 + 退出原因正交统计
# ===========================================================================
def test_build_params_snapshot_records_exit_mode_and_time_stop():
    ps = SimpleNamespace(
        id=1, stock_pool_id=1, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        market_gate_enabled=False,
    )
    snap = json.loads(svc.build_params_snapshot(
        ps, exit_mode="hybrid", time_stop_bars=20,
    ))
    assert snap["exit_mode"] == "hybrid"
    assert snap["time_stop_bars"] == 20

    snap_default = json.loads(svc.build_params_snapshot(ps))
    assert snap_default["exit_mode"] == "live"
    assert snap_default["time_stop_bars"] is None


def test_build_params_snapshot_sanitizes_invalid_exit_mode():
    ps = SimpleNamespace(
        id=1, stock_pool_id=1, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        market_gate_enabled=False,
    )
    snap = json.loads(svc.build_params_snapshot(ps, exit_mode="bogus", time_stop_bars=-3))
    assert snap["exit_mode"] == "live"
    assert snap["time_stop_bars"] is None


def test_run_backtest_rejects_illegal_exit_mode_without_writing_record(db_session):
    """回测侧非法 exit_mode 与实盘一致：入口处拒绝（路由层 400），不落 running 记录。"""
    ps, _ = _seed(db_session)
    with pytest.raises(ValueError) as err:
        svc.run_backtest(db_session, ps, _req(exit_mode="bogus"))
    assert "exit_mode" in str(err.value)
    assert db_session.query(BacktestRecord).count() == 0


def test_run_backtest_rejects_hybrid_without_time_stop_bars(db_session):
    """signal/hybrid 缺 time_stop_bars 不再静默退化成纯公式退出。"""
    ps, _ = _seed(db_session)
    for mode in ("signal", "hybrid"):
        with pytest.raises(ValueError) as err:
            svc.run_backtest(db_session, ps, _req(exit_mode=mode))
        assert "time_stop_bars" in str(err.value)
    with pytest.raises(ValueError):
        svc.run_backtest(db_session, ps, _req(exit_mode="hybrid", time_stop_bars=0))
    assert db_session.query(BacktestRecord).count() == 0


def test_run_backtest_rejects_participation_with_non_exact_dividend(db_session):
    """参与率 × 非 exact 复权：入口拒绝（路由层 400），不落 running 记录。

    参与率切片价来自原始分钟文件（不复权），prev_close 来自复权 K 线 →
    front/back/dual 下脏根过滤/涨跌停/冲击成本全部错配，必须显式拒绝。
    """
    ps, _ = _seed(db_session)
    ps.daily_participation_enabled = True
    db_session.commit()
    for mode in ("front", "back", "dual"):
        with pytest.raises(ValueError) as err:
            svc.run_backtest(db_session, ps, _req(dividend_mode=mode))
        assert "exact" in str(err.value) and "参与率" in str(err.value)
    assert db_session.query(BacktestRecord).count() == 0


def test_run_backtest_allows_participation_with_exact(db_session, monkeypatch):
    """参与率 + exact（默认复权）不触发互斥拒绝，主链继续走到取数。"""
    ps, _ = _seed(db_session)
    ps.daily_participation_enabled = True
    db_session.commit()
    called = {}

    class _Reached(RuntimeError):
        pass

    def _stop(*args, **kwargs):
        called["hit"] = True
        raise _Reached()

    monkeypatch.setattr(svc, "build_klines", _stop)
    monkeypatch.setattr(svc, "resolve_minute_root", lambda: None)
    with pytest.raises(_Reached):
        svc.run_backtest(db_session, ps, _req(dividend_mode="exact"))
    assert called.get("hit") is True


def _exit_trade(sid, code, tt, name, price, qty, dt, commission=Decimal("0"),
                amount=None):
    return SimpleNamespace(
        strategy_id=sid, stock_code=code, trade_type=tt, signal_name=name,
        price=Decimal(str(price)), quantity=qty, bar_time=dt,
        amount=None if amount is None else Decimal(str(amount)),
        commission=Decimal(str(commission)), stamp_duty=Decimal("0"),
        transfer_fee=Decimal("0"),
    )


def test_exit_reason_stats_groups_by_sell_signal_fifo():
    """2 买 2 卖：一笔试探仓 trailing_stop 平，一笔主仓 stop_loss 平；
    统计按 signal_name 分组，笔数/收益/持仓天数各自正确。"""
    d0 = datetime(2026, 1, 5)
    d1 = datetime(2026, 1, 8)   # 3 天后
    d2 = datetime(2026, 1, 12)  # 7 天后
    trades = [
        _exit_trade(1, "000001.SZ", "BUY", "动量1号", 10, 1000, d0),
        _exit_trade(1, "000001.SZ", "SELL", "trailing_stop", 11, 400, d1),
        _exit_trade(1, "000001.SZ", "SELL", "stop_loss", 9, 600, d2),
    ]
    stats = svc.build_exit_reason_stats(trades)
    assert stats["version"] == "exit_reason_v1"
    assert stats["total_closed_lots"] == 2
    by_reason = {r["reason"]: r for r in stats["reasons"]}
    assert set(by_reason) == {"trailing_stop", "stop_loss"}
    assert by_reason["trailing_stop"]["closed_lots"] == 1
    assert by_reason["trailing_stop"]["avg_return"] > 0
    assert by_reason["trailing_stop"]["avg_holding_days"] == 3.0
    assert by_reason["stop_loss"]["closed_lots"] == 1
    assert by_reason["stop_loss"]["avg_return"] < 0
    assert by_reason["stop_loss"]["avg_holding_days"] == 7.0


def test_exit_reason_stats_empty_trades():
    stats = svc.build_exit_reason_stats([])
    assert stats["total_closed_lots"] == 0
    assert stats["reasons"] == []


def test_exit_reason_stats_includes_time_stop_and_formula_close():
    d0 = datetime(2026, 2, 2)
    d1 = datetime(2026, 2, 10)
    trades = [
        _exit_trade(1, "000002.SZ", "BUY", "动量2号", 20, 1000, d0),
        _exit_trade(1, "000002.SZ", "SELL", "time_stop", 21, 500, d1),
        _exit_trade(1, "000002.SZ", "SELL", "动量2号", 19, 500, d1),
    ]
    stats = svc.build_exit_reason_stats(trades)
    names = {r["reason"] for r in stats["reasons"]}
    assert "time_stop" in names and "动量2号" in names


def test_exit_reason_stats_merged_fields_and_fifo_split():
    """合并表单口径：一笔 SELL 跨两批买入 → 成交笔数 1、FIFO 平仓批次 2；
    触发次数来自决策闸门事件，占比与合计同源。"""
    d0 = datetime(2026, 3, 2)
    d1 = datetime(2026, 3, 6)
    d2 = datetime(2026, 3, 10)
    trades = [
        _exit_trade(1, "000003.SZ", "BUY", "动量1号", 10, 400, d0),
        _exit_trade(1, "000003.SZ", "BUY", "动量1号", 11, 600, d1),
        _exit_trade(1, "000003.SZ", "SELL", "trailing_stop", 12, 1000, d2),
    ]
    decisions = [
        SimpleNamespace(gate="trailing_stop"),
        SimpleNamespace(gate="trailing_stop"),
        SimpleNamespace(gate="stop_loss"),
    ]
    stats = svc.build_exit_reason_stats(trades, decisions)
    r = stats["reasons"][0]
    assert r["reason"] == "trailing_stop"
    assert r["trigger_events"] == 2
    assert r["sell_fills"] == 1
    assert r["closed_lots"] == 2
    assert r["share_of_realized_pnl"] == 1.0
    assert stats["total_trigger_events"] == 3
    assert stats["all_gate_events"] == 3
    assert stats["total_sell_fills"] == 1
    assert stats["total_closed_lots"] == 2
    assert stats["total_realized_pnl"] == round(r["realized_pnl"], 2)
    assert stats["total_avg_holding_days"] == r["avg_holding_days"]


def test_exit_reason_stats_uses_trade_amount_not_quantized_price():
    """价格超过 3 位小数时，已实现净利按成交金额复算，不用被量化的 3 位单价。

    backtest_trades.price 是 NUMERIC(10,3)：45.08031 读回即 45.080、46.12345
    读回即 46.123；若继续用「量化单价 × 股数」，本笔会少算 0.14 元（1100+ 笔
    累计可达数百元）。amount 是成交时按未量化价格 × 股数一次取整到分的成交额。
    """
    d0 = datetime(2026, 4, 1)
    d1 = datetime(2026, 4, 9)
    buy_amt = Decimal("45080.31")    # 45.08031 × 1000，成交时一次取整到分
    sell_amt = Decimal("46123.45")   # 46.12345 × 1000
    trades = [
        _exit_trade(1, "600000.SH", "BUY", "动量1号", "45.080", 1000, d0,
                    commission="5.00", amount=buy_amt),
        _exit_trade(1, "600000.SH", "SELL", "take_profit", "46.123", 1000, d1,
                    commission="5.00", amount=sell_amt),
    ]
    stats = svc.build_exit_reason_stats(trades)
    # 逐笔复算：卖出净额 − 买入成本（含两端费用）
    expected = (sell_amt - Decimal("5.00")) - (buy_amt + Decimal("5.00"))
    assert Decimal(str(stats["total_realized_pnl"])) == expected
    assert stats["reasons"][0]["realized_pnl"] == float(expected)
    # 量化单价口径会低估 —— 确认没有走回老路径
    quantized = (Decimal("46.123") - Decimal("45.080")) * 1000 - Decimal("10.00")
    assert Decimal(str(stats["total_realized_pnl"])) != quantized
    # 收益率分母 = 买入成本额（金额 + 买入费用）
    assert stats["reasons"][0]["avg_return"] == round(
        float(expected / (buy_amt + Decimal("5.00"))), 6)


def test_exit_reason_stats_total_trigger_only_exit_gates():
    """合计行触发次数只累加四个出货方向，可逐行相加；全部闸门事件单列。"""
    d0 = datetime(2026, 5, 6)
    d1 = datetime(2026, 5, 12)
    trades = [
        _exit_trade(1, "000004.SZ", "BUY", "动量1号", 10, 1000, d0),
        _exit_trade(1, "000004.SZ", "SELL", "stop_loss", 9, 100, d1),
        _exit_trade(1, "000004.SZ", "SELL", "take_profit", 11, 100, d1),
        _exit_trade(1, "000004.SZ", "SELL", "trailing_stop", 9, 200, d1),
        _exit_trade(1, "000004.SZ", "SELL", "time_stop", 10, 300, d1),
    ]
    decisions = (
        [SimpleNamespace(gate="stop_loss")] * 2
        + [SimpleNamespace(gate="take_profit")] * 3
        + [SimpleNamespace(gate="trailing_stop")] * 4
        + [SimpleNamespace(gate="time_stop")] * 5
        + [SimpleNamespace(gate="volume_gate")] * 10
        + [SimpleNamespace(gate="intercept")] * 5
    )
    stats = svc.build_exit_reason_stats(trades, decisions)
    rows = sum(r["trigger_events"] for r in stats["reasons"])
    assert rows == 2 + 3 + 4 + 5
    # 合计行 = 各出货方向之和（不含 volume_gate / intercept 等拦截类事件）
    assert stats["total_trigger_events"] == rows == 14
    # 全部闸门事件总数单列，等于 backtest_decision_events 全部事件数
    assert stats["all_gate_events"] == len(decisions) == 29
    assert stats["all_gate_events"] - stats["total_trigger_events"] == 15

# ---------------------------------------------------------------------------
# XB-1：来源=外部文件的公式（engine=external）回测不计算 + 明确标注
# ---------------------------------------------------------------------------
def test_build_signal_cache_skips_external_formula_without_tq(db_session, monkeypatch):
    """engine=external → 不调用 TQ、不产生信号，只在诊断里记「未参与回测」。"""
    ps, strat = _seed_strat(db_session)
    formula = db_session.get(Formula, strat.formula_id)
    formula.engine = "external"
    db_session.commit()

    class _FakeTQ:
        def __init__(self):
            self.calls = 0

        def compute(self, **kw):
            self.calls += 1
            return {"ErrorId": 0}

    fake = _FakeTQ()
    monkeypatch.setattr(svc, "TQFormula", lambda: fake)

    diagnostics = {}
    cache = svc.build_signal_cache(ps, _mock_klines(), db_session, diagnostics=diagnostics)

    assert cache == {}
    assert fake.calls == 0, "来源=外部文件的公式不得调用通达信计算"
    assert diagnostics["external_skipped"] == {strat.id: formula.name}
    # 不产生「零信号 / 输出线缺失」等空信号噪音
    warnings = svc.build_signal_warnings(db_session, [strat], cache, diagnostics)
    assert len(warnings) == 1
    assert "未参与回测" in warnings[0]
    assert "外部文件" in warnings[0]


def test_build_signal_cache_external_minute_strategy_keeps_skip_note(
        db_session, monkeypatch):
    """XB-2：1m 不再取数后，external 策略仍出现在诊断与 warnings 里（不静默消失）。"""
    ps, strat = _seed_strat(db_session, period="1m")
    formula = db_session.get(Formula, strat.formula_id)
    formula.engine = "external"
    db_session.commit()

    class _FakeTQ:
        def __init__(self):
            self.calls = 0

        def compute(self, **kw):
            self.calls += 1
            return {"ErrorId": 0}

    fake = _FakeTQ()
    monkeypatch.setattr(svc, "TQFormula", lambda: fake)

    diagnostics = {}
    # 取数周期已排除 1m —— 这里只喂日线 klines，模拟改动后的真实取数结果
    cache = svc.build_signal_cache(
        ps, _mock_klines(), db_session, diagnostics=diagnostics)

    assert fake.calls == 0
    assert diagnostics["external_skipped"] == {strat.id: formula.name}
    warnings = svc.build_signal_warnings(db_session, [strat], cache, diagnostics)
    assert len(warnings) == 1
    assert "未参与回测" in warnings[0]


def test_build_signal_cache_default_engine_path_unchanged(db_session, monkeypatch):
    """关闭时（engine=tq，未配置绑定）与改动前一致：照常调用 TQ、无外部标注。"""
    ps, strat = _seed_strat(db_session)

    class _FakeTQ:
        def __init__(self):
            self.calls = 0

        def compute(self, **kw):
            self.calls += 1
            return {"ErrorId": 0, "000001.SZ": {"open_sig": [
                {"Date": "20260729", "Value": "1.00"}]}}

    fake = _FakeTQ()
    monkeypatch.setattr(svc, "TQFormula", lambda: fake)

    diagnostics = {}
    cache = svc.build_signal_cache(ps, _mock_klines(), db_session, diagnostics=diagnostics)

    assert fake.calls == 1
    assert diagnostics.get("external_skipped") == {}
    assert all("未参与回测" not in w for w in svc.build_signal_warnings(
        db_session, [strat], cache, diagnostics))


def test_build_signal_warnings_external_note_absent_when_no_binding(db_session):
    """未配置绑定（诊断无 external_skipped）→ 不产生外部文件标注。"""
    ps, strat = _seed_strat(db_session)
    diagnostics = {"errors": {}, "output_lines": {}}
    assert svc.build_signal_warnings(db_session, [strat], {}, diagnostics) == []


def test_resolve_participation_zero_volume_policy_default_and_override():
    """缺分钟切片处置默认 fallback_open（逐位旧行为）；run 级显式覆盖、非法回落。"""
    from types import SimpleNamespace

    req = SimpleNamespace()
    ps = SimpleNamespace()
    assert svc.resolve_participation(req, ps)["zero_volume_policy"] == "fallback_open"
    ps.participation_zero_volume_policy = "reject"
    assert svc.resolve_participation(req, ps)["zero_volume_policy"] == "reject"
    req.participation_zero_volume_policy = "fallback_open"
    assert svc.resolve_participation(req, ps)["zero_volume_policy"] == "fallback_open"
    req.participation_zero_volume_policy = "bogus"
    assert svc.resolve_participation(req, ps)["zero_volume_policy"] == "fallback_open"
