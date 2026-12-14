"""PIT 信号域回归测试（2026-12-14 架构缺陷修复）。

缺陷：PIT 开启时取数层用 _pool_stocks(include_historical=True) 取到了历史全域
行情（当时在池、现已调出的票），但信号层两处仍只用【当前成分】：
  1. build_signal_cache 用 _pool_stock_set() 算公式 → 历史成分不产生信号；
  2. assemble_portfolio 注入 ctx.stock_pool=当前成分 → get_signal 二次过滤。
结果：当日历史成分 100 只里，当前已调出的 93 只有行情却永不产生信号，
PIT 闸门只能拦当前成分 -> 可交易域退化为「当前∩历史」的小交集，长期空仓。

本测试锁定不变量：PIT 开启时信号域 = 历史全域（当日历史成分能进公式、能通过
get_signal）；PIT 关闭时行为逐字不变（仍只用当前成分）。
"""
from datetime import date, datetime
from decimal import Decimal

import polars as pl
import pytest

import core.api.backtest as bt_api
from core.engine.portfolio_builder import assemble_portfolio
from core.engine.strategy_context import StrategyContext
from core.models import (
    Base, Formula, FormulaSignal, PortfolioStrategy, StockPool,
    StockPoolMembership, StockPoolStock, Strategy,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _seed(db):
    """池中当前 2 只，历史另有 1 只已调出（memberships 有区间、当前表无）。"""
    pool = StockPool(code="GROWTH", name="growth")
    db.add(pool); db.flush()
    for c in ("000001.SZ", "600519.SH"):
        db.add(StockPoolStock(pool_id=pool.id, stock_code=c))
    # 历史成分：300750.SZ 曾在池、现已调出（有闭区间），当前成分表里没有
    db.add(StockPoolMembership(
        pool_id=pool.id, stock_code="300750.SZ",
        effective_from=date(2024, 1, 1), effective_to=date(2024, 12, 31),
        source="index_history", note="pit_complete"))
    db.flush()
    formula = Formula(name="OPEN_FORMULA", content="REF(CLOSE,1)")
    db.add(formula); db.flush()
    db.add(FormulaSignal(
        formula_id=formula.id, signal_name="open_sig",
        signal_type="OPEN", trigger_value=1))
    db.flush()
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool.id, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        pool_pit_enabled=True,
    )
    db.add(ps); db.flush()
    strat = Strategy(
        portfolio_id=ps.id, name="s1", formula_id=formula.id, period="1d",
        role="master", capital_ratio=Decimal("1.0"), max_positions=10,
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"), stock_pool_id=pool.id,
    )
    db.add(strat); db.commit()
    return ps, strat, formula, pool.id


def _klines(codes):
    out = {}
    for c in codes:
        out[c] = {"1d": pl.DataFrame({
            "datetime": [datetime(2024, 6, 3), datetime(2024, 6, 4)],
            "Open": [Decimal("10"), Decimal("10.2")],
            "High": [Decimal("10.3"), Decimal("10.5")],
            "Low": [Decimal("9.9"), Decimal("9.8")],
            "Close": [Decimal("10.2"), Decimal("9.0")],
            "Volume": [1000, 1000],
        })}
    return out


def test_build_signal_cache_default_excludes_historical(db, monkeypatch):
    """基线：不传 signal_universe 时仍只用当前成分（PIT 关闭路径零变化）。"""
    ps, strat, formula, pool_id = _seed(db)
    captured = {}

    def fake_compute(self, formula_name, formula_arg, stocks, period, count,
                     dividend_type, start_time="", end_time="",
                     return_count=-1, return_date=True):
        captured["stocks"] = list(stocks)
        return {}

    monkeypatch.setattr(bt_api.TQFormula, "compute", fake_compute)
    codes = ["000001.SZ", "600519.SH", "300750.SZ"]
    bt_api.build_signal_cache(ps, _klines(codes), db)

    assert set(captured["stocks"]) == {"000001.SZ", "600519.SH"}
    assert "300750.SZ" not in captured["stocks"]


def test_build_signal_cache_with_universe_includes_historical(db, monkeypatch):
    """PIT 开启：传 signal_universe=历史全域后，已调出的历史成分也进公式。"""
    ps, strat, formula, pool_id = _seed(db)
    captured = {}

    def fake_compute(self, formula_name, formula_arg, stocks, period, count,
                     dividend_type, start_time="", end_time="",
                     return_count=-1, return_date=True):
        captured["stocks"] = list(stocks)
        return {}

    monkeypatch.setattr(bt_api.TQFormula, "compute", fake_compute)
    universe = {"000001.SZ", "600519.SH", "300750.SZ"}
    bt_api.build_signal_cache(ps, _klines(sorted(universe)), db,
                              signal_universe=universe)

    assert set(captured["stocks"]) == universe
    assert "300750.SZ" in captured["stocks"]


def test_assemble_portfolio_default_stock_pool_is_current_only(db):
    """基线：不传 signal_universe 时 ctx.stock_pool 只有当前成分。"""
    ps, strat, formula, pool_id = _seed(db)
    port = assemble_portfolio(ps, [strat], db)
    ctx = port.strategies[0]
    assert ctx.stock_pool == {"000001.SZ", "600519.SH"}
    assert "300750.SZ" not in ctx.stock_pool


def test_assemble_portfolio_with_universe_expands_stock_pool(db):
    """PIT 开启：传 signal_universe 后 ctx.stock_pool 放宽到历史全域。"""
    ps, strat, formula, pool_id = _seed(db)
    universe = {"000001.SZ", "600519.SH", "300750.SZ"}
    port = assemble_portfolio(ps, [strat], db, signal_universe=universe)
    ctx = port.strategies[0]
    assert ctx.stock_pool == universe
    assert "300750.SZ" in ctx.stock_pool


def test_get_signal_emits_for_historical_constituent(db):
    """端到端：放宽 stock_pool 后，get_signal 能为当日历史成分产生信号。"""
    ps, strat, formula, pool_id = _seed(db)
    universe = {"000001.SZ", "600519.SH", "300750.SZ"}
    port = assemble_portfolio(ps, [strat], db, signal_universe=universe)
    ctx = port.strategies[0]
    from tq_iquant_shared.constants import SignalType
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN,
         "trigger_value": 1}]

    from core.engine.event import BarEvent
    bar = BarEvent(
        stocks={c: {"close": Decimal("10")} for c in universe},
        bar_time=datetime(2024, 6, 3), period="1d")
    cache = {(strat.id, "300750.SZ", datetime(2024, 6, 3)):
             [{"name": "open_sig", "value": 1}]}
    signals = ctx.get_signal(bar, signal_cache=cache)
    codes = {s.stock_code for s in signals}
    assert "300750.SZ" in codes


def test_get_signal_blocks_historical_when_no_universe(db):
    """反证：不放宽 stock_pool 时，历史成分即使有信号也被 get_signal 过滤。"""
    ps, strat, formula, pool_id = _seed(db)
    port = assemble_portfolio(ps, [strat], db)
    ctx = port.strategies[0]
    from tq_iquant_shared.constants import SignalType
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN,
         "trigger_value": 1}]

    from core.engine.event import BarEvent
    bar = BarEvent(
        stocks={c: {"close": Decimal("10")} for c in
                ["000001.SZ", "600519.SH", "300750.SZ"]},
        bar_time=datetime(2024, 6, 3), period="1d")
    cache = {(strat.id, "300750.SZ", datetime(2024, 6, 3)):
             [{"name": "open_sig", "value": 1}]}
    signals = ctx.get_signal(bar, signal_cache=cache)
    assert "300750.SZ" not in {s.stock_code for s in signals}
