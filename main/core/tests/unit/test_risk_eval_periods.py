"""风控评估周期集合（A：风控与信号周期解耦）单元用例。

覆盖：
  1. 默认（``risk_eval_periods=None``）→ 生效集合 = {period}，非本周期 bar 不评估
     风控、不产生任何订单（与改动前逐字一致）；
  2. 显式配置（如 ``5m``）→ 5m bar 上评估风控（产出止损卖单），公式信号仍锁周期
     （5m bar 上即使有 OPEN 信号也不下单）；
  3. 两者都开（mismatched_risk=True + 默认集合）→ 仍是风控单（旧语义不变）；
  4. 解析/归一（``parse_risk_eval_periods``）与 API 入口校验；
  5. 回测取数周期（``_strategy_periods``）：默认不扩容、配置后并入。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.api.strategies import _validate_risk_eval_periods
from core.engine.event import BarEvent, TradeEvent
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import (
    StrategyContext,
    parse_risk_eval_periods,
)
from tq_iquant_shared.constants import SignalType, TradeType

_STOCK = "600000.SH"
_BUY_TIME = datetime(2026, 7, 29, 10, 0)
_BAR_5M = datetime(2026, 8, 5, 10, 30)


def _portfolio(risk_eval_periods=None):
    """1d 策略 + 10 元成本 1000 股持仓（止损 5%）。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("0.1"),
        risk_eval_periods=risk_eval_periods,
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    pos = Position(_STOCK)
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.BUY, price=Decimal("10"), quantity=1000,
        amount=Decimal("10000"), commission=Decimal("0"),
        stamp_duty=Decimal("0"), trade_time=_BUY_TIME,
    ))
    ctx.positions[_STOCK] = pos
    port.strategies.append(ctx)
    return port, ctx


def _bar(close, period="5m", bar_time=_BAR_5M):
    return BarEvent(
        stocks={_STOCK: {
            "open": Decimal("9.6"), "high": Decimal("9.6"),
            "low": Decimal(str(close)), "close": Decimal(str(close)),
            "volume": 10000,
        }},
        bar_time=bar_time,
        period=period,
    )


# --------------------------------------------------------------------------
# 1. 默认关闭 / 旧语义
# --------------------------------------------------------------------------

def test_default_effective_set_is_strategy_period():
    _port, ctx = _portfolio()
    assert ctx.risk_eval_periods is None
    assert ctx.effective_risk_eval_periods() == frozenset({"1d"})


def test_default_does_not_evaluate_risk_on_mismatched_bar():
    """默认（跟随 period）：5m bar（非策略周期）不评估风控 → 零订单，与改动前一致。"""
    port, _ctx = _portfolio()
    orders = port.on_bar(_bar("9.0"), period="5m")
    assert orders == []
    # 价格快照仍更新（旧行为：错周期 bar 只刷新价格）
    assert port._price_snapshot.get(_STOCK) == Decimal("9.0")


def test_mismatched_risk_flag_still_works_with_default_set():
    """旧开关语义不变：mismatched_risk=True 时错周期 bar 仍只跑风控。"""
    port, _ctx = _portfolio()
    orders = port.on_bar(_bar("9.0"), period="5m", mismatched_risk=True)
    assert len(orders) == 1
    assert orders[0].trade_type == TradeType.SELL
    assert orders[0].signal_type == SignalType.STOP_LOSS


# --------------------------------------------------------------------------
# 2. 显式配置：风控在指定周期评估，信号仍锁策略周期
# --------------------------------------------------------------------------

def test_configured_period_evaluates_risk_on_that_bar():
    port, ctx = _portfolio(risk_eval_periods="5m")
    assert ctx.effective_risk_eval_periods() == frozenset({"5m"})
    orders = port.on_bar(_bar("9.0"), period="5m")
    assert len(orders) == 1
    order = orders[0]
    assert order.trade_type == TradeType.SELL
    assert order.signal_type == SignalType.STOP_LOSS
    assert order.quantity == 1000
    # 5m bar 不是日线收盘（bar_time 非 00:00）→ 不打 signal_bar_date（当日/下一 bar 成交）
    assert order.signal_bar_date is None


def test_configured_period_ignores_other_periods():
    """只配置 5m：15m bar 仍不评估风控（未被顺带放大到所有周期）。"""
    port, _ctx = _portfolio(risk_eval_periods="5m")
    assert port.on_bar(_bar("9.0", period="15m"), period="15m") == []


def test_configured_period_does_not_emit_formula_signals():
    """5m bar 只跑风控：不调用公式取信号（信号仍只在策略自身周期 bar 上计算）。"""
    port, ctx = _portfolio(risk_eval_periods="5m")
    calls = []

    def _fake_get_signal(bar, signal_cache=None, tq_compute=None):
        calls.append(bar.period)
        return []

    ctx.get_signal = _fake_get_signal
    port.on_bar(_bar("10.0"), period="5m")
    assert calls == []          # 5m（非信号周期）不取公式信号
    port.on_bar(_bar("10.0", period="1d", bar_time=datetime(2026, 8, 5, 0, 0)),
                period="1d")
    assert calls == ["1d"]      # 策略自身周期照常取信号


# --------------------------------------------------------------------------
# 3. 解析与入口校验
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (None, []),
    ("", []),
    ("   ", []),
    ("5m", ["5m"]),
    ("1m,5m", ["1m", "5m"]),
    (" 5m , 1m ,5m", ["5m", "1m"]),
    ("5m；1m", ["5m", "1m"]),
    ("5m，1m", ["5m", "1m"]),
    ("7m,5m", ["5m"]),          # 非法 token 忽略（不打断回测）
])
def test_parse_risk_eval_periods(raw, expected):
    assert parse_risk_eval_periods(raw) == expected


def test_api_rejects_unknown_period():
    assert _validate_risk_eval_periods(None) is None
    assert _validate_risk_eval_periods("") is None
    assert _validate_risk_eval_periods("1m,5m") is None
    msg = _validate_risk_eval_periods("7m")
    assert msg and "risk_eval_periods" in msg and "7m" in msg


# --------------------------------------------------------------------------
# 4. 回测取数周期（_strategy_periods）
# --------------------------------------------------------------------------

def test_strategy_periods_unchanged_when_disabled(monkeypatch):
    from core.services import backtest_service as svc
    monkeypatch.setattr(svc, "_portfolio_strategies", lambda ps, db: [
        SimpleNamespace(period="1d", risk_eval_periods=None),
        SimpleNamespace(period="1w", risk_eval_periods=None),
    ])
    assert svc._strategy_periods(object(), object()) == ["1d", "1w"]


def test_strategy_periods_includes_risk_eval_periods(monkeypatch):
    from core.services import backtest_service as svc
    monkeypatch.setattr(svc, "_portfolio_strategies", lambda ps, db: [
        SimpleNamespace(period="1d", risk_eval_periods="5m,1m"),
        SimpleNamespace(period="1d", risk_eval_periods=None),
    ])
    assert svc._strategy_periods(object(), object()) == ["1d", "5m", "1m"]


# --------------------------------------------------------------------------
# 5. 实盘 external-only 周期（XB-3）：只被外部文件驱动策略使用的周期
# --------------------------------------------------------------------------

def test_external_only_periods_live_scope():
    from types import SimpleNamespace

    from core.services.live_service import _external_only_periods

    ext = SimpleNamespace(id=1, formula_id=10, period="1m",
                          risk_eval_periods=None)
    inner = SimpleNamespace(id=2, formula_id=11, period="1d",
                            risk_eval_periods="5m")
    fm = {10: SimpleNamespace(engine="external"),
          11: SimpleNamespace(engine="tq")}
    # 外部策略 1m 无内部策略使用 → external-only
    assert _external_only_periods([ext, inner], fm) == {"1m"}
    # 内部策略也用 1m（周期或风控评估周期）→ 不再 external-only
    inner_1m = SimpleNamespace(id=3, formula_id=11, period="1m",
                               risk_eval_periods=None)
    assert _external_only_periods([ext, inner_1m], fm) == set()
    inner_risk = SimpleNamespace(id=4, formula_id=11, period="1d",
                                 risk_eval_periods="1m")
    assert _external_only_periods([ext, inner_risk], fm) == set()

def test_portfolio_external_only_helper():
    """组合全部策略外部文件驱动 → True（分钟下载只取持仓）；混合/无公式 → False。"""
    from unittest.mock import MagicMock

    from core.services.live_service import _portfolio_external_only

    def _db(engine_values):
        db = MagicMock()
        strat_q = MagicMock()
        strat_q.filter.return_value.all.return_value = [
            SimpleNamespace(formula_id=10), SimpleNamespace(formula_id=11)]
        formula_q = MagicMock()
        formula_q.filter.return_value.all.return_value = [
            SimpleNamespace(engine=e) for e in engine_values]
        db.query.side_effect = [strat_q, formula_q]
        return db

    assert _portfolio_external_only(_db(["external", "external"]), 1) is True
    assert _portfolio_external_only(_db(["external", "tq"]), 1) is False
