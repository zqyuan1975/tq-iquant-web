"""随机滑点（可选增量，2026-12-09）回归测试。

设计约束：
1. 默认关闭（stochastic_slippage_bps=None/0）：撮合逐字等于原确定性路径；
2. 开启后按 seed + 订单身份派生的确定性伪随机，同 seed 同输入可复现；
3. 抖动单边不利（BUY 上浮、SELL 下浮），不制造有利成交；
4. 金额守卫缩量重撮合后做收敛复核，随机滑点下不再二次越界；
5. 快照写口径版本，禁止与确定性结果混比。
"""
from datetime import datetime
from decimal import Decimal

from core.engine.account import Account
from core.engine.decision import DecisionRecorder
from core.engine.event import OrderEvent
from core.engine.execution_engine import (
    STOCHASTIC_SLIPPAGE_VERSION,
    ExecutionEngine,
    SimulatedDispatcher,
)
from tq_iquant_shared.constants import SignalType, TradeType


def _order(quantity=1000, price="10", code="000001.SZ", bar="2026-07-30T15:00:00"):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=code,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        signal_name="t", quantity=quantity, price=Decimal(price),
        bar_time=datetime.fromisoformat(bar),
    )


def _run(open_price="10", *, bps=None, seed=20261209, order=None,
         budget=None, sell=False, limit=None):
    kwargs = {}
    if bps is not None:
        kwargs["stochastic_slippage_bps"] = Decimal(str(bps))
        kwargs["stochastic_seed"] = seed
    if limit is not None:
        kwargs["price_limits"] = {"000001.SZ": limit}
    d = SimulatedDispatcher(
        open_prices={"000001.SZ": Decimal(open_price)}, **kwargs)
    r = DecisionRecorder()
    eng = ExecutionEngine(d, __import__(
        "core.engine.execution_engine", fromlist=["SimulatedT1Checker"]
    ).SimulatedT1Checker(), recorder=r)
    o = order or _order()
    if sell:
        o.trade_type = TradeType.SELL
        o.signal_type = SignalType.CLOSE
    trade = eng.execute(o, Account(initial_capital=Decimal("1000000")), None,
                        single_open_budget=budget)
    return trade, r.drain(), d, o


def test_default_closed_matches_deterministic_price_exactly():
    """关闭时成交价 = open，逐字等于原路径（无抖动、无审计）。"""
    trade, events, d, _ = _run("10", bps=0)
    assert trade is not None
    assert trade.price == Decimal("10")
    assert d._stochastic_seq == {}
    assert events == []


def test_default_none_matches_deterministic_price_exactly():
    """参数缺省（None）同样走原路径。"""
    trade, _, d, _ = _run("10")
    assert trade.price == Decimal("10")
    assert d._stochastic_seq == {}


def test_stochastic_buy_is_adverse_and_bounded():
    """BUY 抖动单边不利：成交价 ∈ [open, open×(1+bps)]，不会有利。"""
    bps = 50  # 0.5%
    open_price = Decimal("10")
    hi = open_price * (Decimal("1") + Decimal("0.005"))
    for seed in range(8):
        trade, _, _, _ = _run("10", bps=bps, seed=seed)
        assert trade is not None
        assert open_price <= trade.price <= hi, (seed, trade.price)


def test_stochastic_sell_is_adverse_and_bounded():
    """SELL 抖动单边不利：成交价 ∈ [open×(1-bps), open]。

    直接调撮合器绕过 T1 持仓校验（此处只验证滑点价，不涉及卖出资格）。
    """
    bps = 50
    open_price = Decimal("10")
    lo = open_price * (Decimal("1") - Decimal("0.005"))
    for seed in range(8):
        d = SimulatedDispatcher(
            open_prices={"000001.SZ": open_price},
            stochastic_slippage_bps=Decimal(str(bps)),
            stochastic_seed=seed,
        )
        o = _order()
        o.trade_type = TradeType.SELL
        trade = d.place_order(o)
        assert trade is not None
        assert lo <= trade.price <= open_price, (seed, trade.price)


def test_same_seed_same_order_is_reproducible():
    """同 seed 同订单必得同成交价（可复现）。"""
    a, _, _, _ = _run("10", bps=50, seed=7)
    b, _, _, _ = _run("10", bps=50, seed=7)
    assert a.price == b.price


def test_different_seed_gives_independent_path():
    """换 seed 得到不同压力路径（8 个种子不应全相同）。"""
    prices = {_run("10", bps=50, seed=s)[0].price for s in range(8)}
    assert len(prices) > 1


def test_stochastic_respects_price_limit_clamp():
    """抖动后成交价仍受涨跌停夹取（不越板）。"""
    trade, _, _, _ = _run(
        "10", bps=500, seed=3,
        limit=(Decimal("9"), Decimal("10.2")))
    assert trade is not None
    assert trade.price <= Decimal("10.2")


def test_fill_cap_converges_under_stochastic_slippage():
    """随机滑点下金额守卫缩量后重撮合仍不越上限（收敛复核生效）。"""
    # 预算 2 万：触发线 3 万；open=20、2000 股 = 4 万 > 3 万 → 缩至 1000 股。
    # 再叠加大额抖动（bps=500=5%）时重撮合价可能二次上移，必须复核收敛。
    trade, events, _, order = _run(
        "20", bps=500, seed=11, order=_order(quantity=2000, price="10"),
        budget=Decimal("20000"))
    assert trade is not None
    assert trade.amount <= Decimal("20000"), trade.amount
    assert order.quantity == trade.quantity
    # 收敛复核若命中，会写 shrink 审计；未命中也不影响正确性（视抽样而定）


def test_fill_cap_rejects_when_convergence_impossible():
    """极小预算 + 巨幅抖动：收敛失败必须拒单，不越硬顶。"""
    trade, events, _, _ = _run(
        "20", bps=10000, seed=5, order=_order(quantity=2000, price="10"),
        budget=Decimal("100"))
    assert trade is None
    assert any(e.action == "reject" for e in events)


def test_version_constant_is_exported():
    """版本号常量固定，供快照写入与混比拦截。"""
    assert STOCHASTIC_SLIPPAGE_VERSION == "stochastic_slippage_v1"
