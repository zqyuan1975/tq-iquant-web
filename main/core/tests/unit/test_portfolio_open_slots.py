# -*- coding: utf-8 -*-
"""P0 开仓名额分配（2026-12-07）：单一入口 / 不超开 / 失败回补 / 三种口径。"""
from datetime import date, datetime
from decimal import Decimal

from core.engine.decision import DecisionRecorder
from core.engine.event import BarEvent, SignalEvent
from core.engine.industry_gate import IndustryState, IndustryTracker
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from tq_iquant_shared.constants import SignalType

DAY = datetime(2025, 6, 17, 15, 0)


def _mk(max_holdings=10, max_positions=10, mode="code_order", ind=None,
        single_open_ratio=Decimal("0.1"), positive_codes=(), eqw=False):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.9"),
                          max_positions=max_positions,
                          single_open_ratio=single_open_ratio,
                          unlimited_equal_weight_enabled=eqw)
    ctx.formula_signals = []
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.1"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    port.max_holdings = max_holdings
    port.current_industry_gate = ind
    port.configure_industry({
        "industry_rank_enabled": True,
        "industry_max_per_industry": 0,
        "open_rank_mode": mode,
    })
    return port, ctx


def _bar(codes, prices=None):
    prices = prices or {}
    return BarEvent(
        stocks={c: {"open": Decimal(str(prices.get(c, 10))),
                    "high": Decimal(str(prices.get(c, 10.6))),
                    "low": Decimal(str(prices.get(c, 9.4))),
                    "close": Decimal(str(prices.get(c, 10.5))),
                    "volume": 1000} for c in codes},
        bar_time=DAY)


def _signal(code, price_stock=True):
    return SignalEvent(strategy_id=1, stock_code=code, signal_name="sig",
                       signal_type=SignalType.OPEN, bar_time=DAY)


def _run(port, ctx, codes, prices=None):
    ctx.get_signal = lambda bar, signal_cache=None: [_signal(c) for c in codes]
    return port.on_bar(_bar(codes, prices))


def _codes(n, start=600000):
    return ["%06d.SH" % (start + i) for i in range(n)]


def test_max_holdings_not_exceeded_with_eighteen_candidates():
    """空账户 18 个同 bar 信号、上限 10 → 只能开 10 只（旧实现会开 18 只）。"""
    codes = _codes(18)
    port, ctx = _mk(max_holdings=10, max_positions=10)
    orders = _run(port, ctx, codes)
    assert len(orders) == 10
    assert len({o.stock_code for o in orders}) == 10


def test_equal_weight_mode_skips_three_position_gates():
    """等权模式：组合 max_holdings / 策略 max_positions / 趋势名额三闸全部跳过。"""
    codes = _codes(5)
    port, ctx = _mk(max_holdings=1, max_positions=1, eqw=True)
    ctx.trend_max_positions = 1
    ctx.regime_filter_enabled = True
    rec = DecisionRecorder()
    port.set_recorder(rec)
    orders = _run(port, ctx, codes)
    assert len(orders) == 5
    # 名额占位量不锁量：OPEN 只带 1 手占位量，真实数量留给执行批次
    assert {int(o.quantity) for o in orders} == {100}
    assert all(getattr(o, "_eqw_candidate", False) for o in orders)
    gates = [e.gate for e in rec.drain()]
    assert "max_holdings" not in gates
    assert "max_positions_full" not in gates
    assert "equal_weight_limits_skipped" in gates
    # 开关关闭：同一配置仍按名额三闸截断（逐位等同改动前）
    port2, ctx2 = _mk(max_holdings=1, max_positions=1, eqw=False)
    assert len(_run(port2, ctx2, codes)) == 1


def test_equal_weight_mode_blocks_add_with_trace():
    """等权模式：ADD/加仓禁用并留痕；旧仓不加、不参与 N。"""
    port, ctx = _mk(max_holdings=10, max_positions=10, eqw=True)
    from core.engine.position import Position
    ctx.positions["600000.SH"] = Position("600000.SH", lot_size=100)
    ctx.positions["600000.SH"].quantity = 1000
    ctx.positions["600000.SH"].avg_cost = Decimal("10")
    rec = DecisionRecorder()
    port.set_recorder(rec)
    ctx.get_signal = lambda bar, signal_cache=None: [SignalEvent(
        strategy_id=1, stock_code="600000.SH", signal_name="add",
        signal_type=SignalType.ADD, bar_time=DAY)]
    orders = port.on_bar(_bar(["600000.SH"]))
    assert orders == []
    assert "equal_weight_add_disabled" in [e.gate for e in rec.drain()]


def test_allocation_is_stable_across_runs():
    """同输入重跑两次，拿到的名额集合完全一致（确定性，无随机）。"""
    codes = _codes(18)
    first, ctx1 = _mk(max_holdings=10, max_positions=10)
    got1 = [o.stock_code for o in _run(first, ctx1, codes)]
    second, ctx2 = _mk(max_holdings=10, max_positions=10)
    got2 = [o.stock_code for o in _run(second, ctx2, codes)]
    assert got1 == got2


def test_max_positions_below_max_holdings_still_caps():
    """两闸取严：max_positions=6 < max_holdings=10 → 只开 6 只。"""
    codes = _codes(18)
    port, ctx = _mk(max_holdings=10, max_positions=6)
    assert len(_run(port, ctx, codes)) == 6


def test_industry_mode_prefers_leader_and_ignores_arrival_order():
    codes = ["600001.SH", "600002.SH", "600003.SH"]
    states = {}
    membership = {}
    # 600003 行业领先 50 天最强、600001 最弱
    for rank, code in enumerate(codes):
        industry = "88100%d.SH" % rank
        membership[code] = industry
        states[industry] = {date(2025, 6, 16): IndustryState(
            direction=1, strength=float(10 + rank * 40),
            bull_dur=10 + rank * 20,
            bias_z=0.0, overbought=False)}
    ind = IndustryTracker(states, membership)
    port, ctx = _mk(max_holdings=1, max_positions=1, mode="industry", ind=ind)
    orders = _run(port, ctx, codes)
    assert [o.stock_code for o in orders] == ["600003.SH"]


def test_industry_mode_falls_back_to_code_order_without_data():
    """行业数据不可用 → 前三档恒 0，退化为「信号时间→代码」，仍确定性。"""
    codes = ["600003.SH", "600001.SH", "600002.SH"]
    ind = IndustryTracker({}, {})
    port, ctx = _mk(max_holdings=1, max_positions=1, mode="industry", ind=ind)
    orders = _run(port, ctx, codes)
    assert [o.stock_code for o in orders] == ["600001.SH"]


def test_signal_strength_mode_prefers_longer_signal_over_industry():
    """signal_strength 档：个股信号天数为主序，行业强弱只对同天数候选做次级仲裁。"""
    codes = ["600001.SH", "600002.SH", "600003.SH"]
    states, membership = {}, {}
    # 行业强弱：600003 最强、600001 最弱（与信号天数相反）
    for rank, code in enumerate(codes):
        industry = "88100%d.SH" % rank
        membership[code] = industry
        states[industry] = {date(2025, 6, 16): IndustryState(
            direction=1, strength=float(10 + rank * 40),
            bull_dur=10 + rank * 20, bias_z=0.0, overbought=False)}
    ind = IndustryTracker(states, membership)
    port, ctx = _mk(max_holdings=1, max_positions=1,
                    mode="signal_strength", ind=ind)
    # 600001 信号已持续 9 天（最久），其余 0 天 → 600001 应拿名额
    port._open_signal_first_seen[(1, "600001.SH")] = date(2025, 6, 8)
    orders = _run(port, ctx, codes)
    assert [o.stock_code for o in orders] == ["600001.SH"]


def test_signal_strength_tie_broken_by_industry_then_code():
    """信号天数相同时用行业强弱仲裁；行业缺失再退化为代码升序，仍确定性。"""
    codes = ["600001.SH", "600002.SH", "600003.SH"]
    states, membership = {}, {}
    for rank, code in enumerate(codes):
        industry = "88100%d.SH" % rank
        membership[code] = industry
        states[industry] = {date(2025, 6, 16): IndustryState(
            direction=1, strength=float(10 + rank * 40),
            bull_dur=10 + rank * 20, bias_z=0.0, overbought=False)}
    ind = IndustryTracker(states, membership)
    port, ctx = _mk(max_holdings=1, max_positions=1,
                    mode="signal_strength", ind=ind)
    # 三者信号天数都相同 → 行业最强的 600003 胜出
    assert [o.stock_code for o in _run(port, ctx, codes)] == ["600003.SH"]
    # 无行业数据 → 退化为代码升序
    port2, ctx2 = _mk(max_holdings=1, max_positions=1,
                      mode="signal_strength", ind=IndustryTracker({}, {}))
    assert [o.stock_code for o in _run(port2, ctx2, codes)] == ["600001.SH"]


def test_random_mode_is_reproducible_and_seeded():
    codes = _codes(30)
    port, ctx = _mk(max_holdings=5, max_positions=5, mode="random")
    got1 = [o.stock_code for o in _run(port, ctx, codes)]
    port2, ctx2 = _mk(max_holdings=5, max_positions=5, mode="random")
    got2 = [o.stock_code for o in _run(port2, ctx2, codes)]
    assert got1 == got2 and len(got1) == 5
    # 换种子 → 抽到的组合应不同（对照臂可切换）
    port3, ctx3 = _mk(max_holdings=5, max_positions=5, mode="random")
    port3.open_rank_seed = 7
    got3 = [o.stock_code for o in _run(port3, ctx3, codes)]
    assert got3 != got1


def test_qty_too_small_does_not_consume_slot():
    """量不足一手的候选不占名额：名额回补给后面的候选（旧实现占位不回补）。"""
    codes = ["600001.SH", "600002.SH"]
    # 600001 股价 10 万 → 90000×0.1/100000 取整后 0 股（不足一手）；
    # 600002 正常价可开。上限 1 只：若不回补，600001 会白占名额 → 结果 0 单。
    prices = {"600001.SH": 100000, "600002.SH": 10.5}
    port, ctx = _mk(max_holdings=1, max_positions=1)
    orders = _run(port, ctx, codes, prices)
    assert [o.stock_code for o in orders] == ["600002.SH"]


def test_slot_allocation_event_carries_rank_and_capacity():
    codes = _codes(3)
    port, ctx = _mk(max_holdings=2, max_positions=2)
    rec = DecisionRecorder()
    port.set_recorder(rec)
    _run(port, ctx, codes)
    events = [e for e in rec.drain() if e.gate == "open_slot_allocation"]
    assert len(events) == 1
    ev = events[0]
    assert ev.param_name == "open_rank_mode"
    assert ev.param_value == 2.0        # 组合剩余容量
    assert ev.actual_value == 2.0       # 实际分配数
    assert "候选 3" in ev.message
    assert "2 单（2 只不同股票）" in ev.message  # 去重只数口径可解释
