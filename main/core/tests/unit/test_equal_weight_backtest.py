# -*- coding: utf-8 -*-
"""回测侧四阶段回款时序与多组合拒绝（等权模式，默认关）。

阶段口径：09:15 用昨日现金分配并报单 → 09:25 卖出撮合回款 → 09:30 回款到账
再放一批 → 09:30–09:40 全尺寸 105% / 尾段 80%，未达门槛过点不补。
"""

from datetime import datetime
from decimal import Decimal

import polars as pl
import pytest

from core.engine.backtest_engine import BacktestEngine
from core.engine.decision import DecisionRecorder
from core.engine.event import OrderEvent
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from tq_iquant_shared.constants import SignalType, TradeType

DAY = datetime(2026, 7, 30)
PERIOD = "1d"


def _mk(eqw=True, cash=Decimal("10000")):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=cash, risk_manager=pm)
    port.account.cash = cash
    port.price_limit_check_enabled = False
    ctx = StrategyContext(
        strategy_id=1, period=PERIOD, capital_ratio=Decimal("1"),
        max_positions=1, single_open_ratio=Decimal("0.05"),
        unlimited_equal_weight_enabled=eqw,
        single_position_cap_pct=Decimal("0.5"),
        equal_weight_min_position_amount=Decimal("2000"),
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.1"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    port.max_holdings = 1
    return port, ctx


def _buy(code, price=Decimal("10")):
    o = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=code,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        signal_name="open_sig", quantity=100, price=price,
        bar_time=DAY, period=PERIOD)
    o._eqw_candidate = True
    o._eqw_lot = 100
    o._eqw_price = price
    return o


def _sell(code, price=Decimal("10")):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=code,
        trade_type=TradeType.SELL, signal_type=SignalType.CLOSE,
        signal_name="close", quantity=1000, price=price,
        bar_time=DAY, period=PERIOD)


def _price_index(codes):
    return {(DAY, PERIOD): {
        c: {"open": Decimal("10"), "high": Decimal("10.5"),
            "low": Decimal("9.5"), "close": Decimal("10"),
            "volume": 1_000_000}
        for c in codes}}


def _prepare(port, orders, rec):
    return BacktestEngine()._eqw_prepare_pending(
        port, orders, t=DAY, period=PERIOD,
        price_index=_price_index([o.stock_code for o in orders]),
        prev_close_by_day={}, stock_names={}, first_bar_date={},
        run_first_date=None, rule_cache={}, truncation_warned=set(),
        recorder=rec)


def test_stage1_uses_yesterday_cash_before_sell_proceeds():
    """阶段一：09:15 用昨日现金报单，卖单排在买之后撮合（回款不参与阶段一）。"""
    port, _ctx = _mk(cash=Decimal("10000"))
    a, b, s = _buy("600000.SH"), _buy("600001.SH"), _sell("600002.SH")
    rec = DecisionRecorder()
    ordered = _prepare(port, [s, a, b], rec)
    # 卖单被重排到阶段一报单之后、延迟补放之前
    assert [o.stock_code for o in ordered] == [
        "600000.SH", "600001.SH", "600002.SH"]
    assert getattr(a, "_eqw_stage", None) == 1
    assert getattr(b, "_eqw_stage", None) == 1
    assert a.quantity == 400 and b.quantity == 400
    # 等权目标 = min(10000/2, 50%×10000) = 5000
    assert a._eqw_target_amount == Decimal("5000")
    gates = [e.gate for e in rec.drain()]
    assert "equal_weight_batch" in gates


def test_stage3_uses_sell_proceeds_after_backfill():
    """阶段三：昨日现金不足时不报；卖出回款到账后按新可用再分配。"""
    port, _ctx = _mk(cash=Decimal("1500"))
    a, b, s = _buy("600000.SH"), _buy("600001.SH"), _sell("600002.SH")
    rec = DecisionRecorder()
    ordered = _prepare(port, [s, a, b], rec)
    assert [o.stock_code for o in ordered] == [
        "600002.SH", "600000.SH", "600001.SH"]
    assert getattr(a, "_eqw_stage", None) == 3
    assert getattr(b, "_eqw_stage", None) == 3
    reasons = [e.gate for e in rec.drain()]
    assert "equal_weight_below_lot" in reasons

    # 09:25 卖出撮合回款（卖 1000 股 @10 = 10000）→ 09:30 起按新现金补放
    port.account.cash = Decimal("1500") + Decimal("10000")
    rec2 = DecisionRecorder()
    BacktestEngine()._eqw_plan_release(port, [a, b], DAY, rec2)
    assert a._eqw_plan_qty == 500 and b._eqw_plan_qty == 500
    gates = [e.gate for e in rec2.drain()]
    assert "equal_weight_release" in gates


def test_release_hard_cutoff_marks_deadline_and_stops_next_bar():
    """阶段四：未达 80% 门槛 / 低于最小金额 → 过点不补（当日不再重排）。"""
    port, _ctx = _mk(cash=Decimal("3000"))
    a, b = _buy("600000.SH"), _buy("600001.SH")
    rec = DecisionRecorder()
    # 3 只候选目标=1000 < 最小金额 2000 → 全部延迟
    ordered = _prepare(port, [a, b], rec)
    assert all(getattr(o, "_eqw_stage", None) == 3 for o in ordered)
    rec2 = DecisionRecorder()
    BacktestEngine()._eqw_plan_release(port, [a, b], DAY, rec2)
    assert all(getattr(o, "_eqw_plan_qty", None) == 0 for o in (a, b))
    assert all(getattr(o, "_eqw_deadline_day", None) == DAY.date()
               for o in (a, b))
    # 同一交易日下一根 bar：不再重新分配（保持跳过）
    rec3 = DecisionRecorder()
    ordered2 = _prepare(port, [a, b], rec3)
    assert all(getattr(o, "_eqw_stage", None) == 3 for o in ordered2)
    assert "equal_weight_release" not in [e.gate for e in rec3.drain()]


def test_duplicate_code_is_merged_and_dropped_not_released():
    """同码多信号只留一单：重复单不参与补放、不进入次日顺延（避免重复建仓）。"""
    port, _ctx = _mk(cash=Decimal("10000"))
    a, dup, b = _buy("600000.SH"), _buy("600000.SH"), _buy("600001.SH")
    rec = DecisionRecorder()
    ordered = _prepare(port, [a, dup, b], rec)
    codes = [o.stock_code for o in ordered]
    assert codes.count("600000.SH") == 1
    assert codes == ["600000.SH", "600001.SH"]
    assert all(o is not dup for o in ordered)
    assert getattr(dup, "_eqw_dropped", False) is True
    # 重复单即使出现在补放列表也不会被成交
    rec2 = DecisionRecorder()
    BacktestEngine()._eqw_plan_release(port, [dup], DAY, rec2)
    assert getattr(dup, "_eqw_plan_qty", None) is None


def test_release_batch_records_sell_proceeds_attribution():
    """补放汇总事件：记录本 bar 卖出回款与回款后成交笔数/金额。"""
    port, _ctx = _mk(cash=Decimal("1500"))
    a, b, s = _buy("600000.SH"), _buy("600001.SH"), _sell("600002.SH")
    rec = DecisionRecorder()
    _prepare(port, [s, a, b], rec)
    port.account.cash = Decimal("1500") + Decimal("10000")
    rec2 = DecisionRecorder()
    BacktestEngine()._eqw_plan_release(
        port, [a, b], DAY, rec2, sell_proceeds=Decimal("10000"))
    evs = [e for e in rec2.drain() if e.gate == "equal_weight_release_batch"]
    assert len(evs) == 1
    assert evs[0].final_qty == 2
    assert float(evs[0].param_value) == 10000.0
    assert float(evs[0].actual_value) == 10000.0


def test_order_amount_cap_shrinks_equal_weight_qty_and_leaves_cash():
    """等权定量后再套单笔上限：整手削量、余量留现金、逐笔留痕。"""
    port, ctx = _mk(cash=Decimal("10000"))
    ctx.max_order_amount = Decimal("3000")
    a, b = _buy("600000.SH"), _buy("600001.SH")
    rec = DecisionRecorder()
    _prepare(port, [a, b], rec)
    # 等权目标 5000，费用感知复核后 400 股；上限 3000 → 300 股
    assert (a.quantity, b.quantity) == (300, 300)
    evs = [e for e in rec.drain() if e.gate == "order_amount_cap"]
    assert len(evs) == 2
    assert all(e.requested_qty == 400 and e.final_qty == 300 for e in evs)
    # 削掉金额 = (400-300)×10 ×2 笔 = 2000
    assert round(sum(float(e.actual_value) for e in evs), 2) == 2000.0


def test_multi_portfolio_run_rejects_equal_weight_mode():
    """多组合共享现金池与实盘分账不一致 → 显式报错，不静默共用。"""
    port1, _ = _mk()
    port2, _ = _mk()
    rows = [(DAY, Decimal("10"), Decimal("10.5"), Decimal("9.5"),
             Decimal("10"), 1000)]
    df = pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "Open": [r[1] for r in rows], "High": [r[2] for r in rows],
        "Low": [r[3] for r in rows], "Close": [r[4] for r in rows],
        "Volume": [r[5] for r in rows],
    })
    klines = {"600000.SH": {"1d": df}}
    with pytest.raises(ValueError, match="单组合"):
        BacktestEngine().run_multi(
            [port1, port2], klines=klines, signal_cache={})


# ---- 默认关闭等价性（2026-12-23）：等权开关 off 时输出与改动前逐位一致 ----
# 实盘侧已有 test_allocate_batch_buys_equal_weight_off_keeps_legacy_80pct /
# test_eqw_cap_alert_switch_off_no_side_effects，这里补回测输出级断言：
# 属性缺省（=默认 False）与显式 False 两次全链路回测的成交/快照/决策事件必须完全相同。
_EQW_CODE = "600000.SH"
_EQW_ROWS = [
    (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"),
     Decimal("10.2"), 20000),
    (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.4"), Decimal("10.0"),
     Decimal("10.1"), 20000),
    (datetime(2026, 7, 31), Decimal("10.1"), Decimal("10.3"), Decimal("10.0"),
     Decimal("10.2"), 20000),
]


def _eqw_klines():
    return {_EQW_CODE: {"1d": pl.DataFrame({
        "datetime": [r[0] for r in _EQW_ROWS],
        "Open": [r[1] for r in _EQW_ROWS],
        "High": [r[2] for r in _EQW_ROWS],
        "Low": [r[3] for r in _EQW_ROWS],
        "Close": [r[4] for r in _EQW_ROWS],
        "Volume": [r[5] for r in _EQW_ROWS],
    })}}


def _eqw_signals():
    cache = {}
    for i, row in enumerate(_EQW_ROWS):
        cache[(1, _EQW_CODE, row[0])] = [
            {"name": "open_sig", "value": 1 if i == 0 else -1}]
    return cache


def _eqw_port(*, sent: bool):
    """sent=False：构造参数不带该开关（走 ctor 默认）；True：显式传 False。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"),
                              daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    kwargs = dict(strategy_id=1, period="1d", capital_ratio=Decimal("0.6"),
                  max_positions=5)
    if sent:
        kwargs["unlimited_equal_weight_enabled"] = False
    ctx = StrategyContext(**kwargs)
    ctx.formula_signals = [{"signal_name": "open_sig",
                            "signal_type": SignalType.OPEN, "trigger_value": 1}]
    ctx.strategy_risk = StrategyRiskManager(stop_loss_ratio=Decimal("0.9"),
                                            take_profit_ratio=Decimal("0.9"),
                                            trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    return port


def _run_eqw(port):
    return BacktestEngine().run(port, klines=_eqw_klines(),
                                signal_cache=_eqw_signals(), run_options={})


def _trade_key(t):
    return (t.stock_code, getattr(t.trade_type, "value", t.trade_type),
            str(t.price), int(t.quantity), t.trade_time)


def test_default_off_is_bit_identical_backtest_output():
    """等权开关关闭（默认）= 显式 False：成交序列/结果快照/决策事件逐位一致。"""
    res_default = _run_eqw(_eqw_port(sent=False))
    res_explicit = _run_eqw(_eqw_port(sent=True))

    # 有成交才有意义（否则空对空不能证明等价）
    assert len(res_default["trades"]) >= 1
    assert ([_trade_key(t) for t in res_default["trades"]]
            == [_trade_key(t) for t in res_explicit["trades"]])
    assert res_default["snapshots"] == res_explicit["snapshots"]
    assert res_default["decisions"] == res_explicit["decisions"]
    # 关闭态不产生任何等权/超仓专属决策事件
    gates = [d.get("gate") or "" for d in res_default["decisions"]]
    assert not [g for g in gates if "equal_weight" in g]
    assert not [g for g in gates if g == "single_position_over_cap"]
