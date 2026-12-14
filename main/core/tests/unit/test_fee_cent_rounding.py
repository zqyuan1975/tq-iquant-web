"""成交金额/费用入账精度回归（2026-12-14）。

``backtest_trades`` 的 amount / commission / stamp_duty / transfer_fee 都是
Numeric(..., 2)；此前引擎按未舍入 Decimal 扣现金、落库才到分，勾稽自检的
cash_flow / cash_cumulative 因此出现逐日与累计残差。成交生成端就按同一份
「到分」数值入账，现金扣减与交易明细逐字段同值。
"""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from core.engine.account import Account
from core.engine.event import OrderEvent
from core.engine.execution_engine import (
    FEE_ROUNDING_VERSION,
    ExecutionEngine,
    ShadowDispatcher,
    SimulatedDispatcher,
    SimulatedT1Checker,
)
from core.engine.position import Position
from core.services.backtest_service import build_reconciliation
from tq_iquant_shared.constants import SignalType, TradeType

CENT = Decimal("0.01")
_BAR_TIME = datetime(2026, 7, 30, 15, 0)
_CODE = "000001.SZ"


def _cent(value):
    """模拟交易明细列 Numeric(...,2) 的落库结果（ROUND_HALF_EVEN）。"""
    return Decimal(value).quantize(CENT)


def _order(trade_type=TradeType.BUY, quantity=333, price="10.1234",
           bar_time=None):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=_CODE,
        trade_type=trade_type, signal_type=SignalType.OPEN,
        quantity=quantity, price=Decimal(price),
        bar_time=bar_time or _BAR_TIME,
    )


def _dispatcher():
    """费率刻意取能产生两位以上小数的组合，确保舍入真实发生。"""
    return SimulatedDispatcher(
        open_prices={_CODE: Decimal("10.1234")},
        min_commission=Decimal("0"),
        buy_commission_rate=Decimal("0.00025"),
        sell_commission_rate=Decimal("0.00025"),
        stamp_duty_rate=Decimal("0.0005"),
        transfer_fee_rate=Decimal("0.00001"),
    )


def test_dispatcher_amount_and_fees_are_cent_rounded():
    buy = _dispatcher().place_order(_order())
    # 10.1234 × 333 = 3371.0922 → 3371.09
    assert buy.amount == Decimal("3371.09")
    assert buy.commission == Decimal("0.84")
    assert buy.transfer_fee == Decimal("0.03")
    assert buy.stamp_duty == Decimal("0")

    sell = _dispatcher().place_order(_order(TradeType.SELL))
    assert sell.amount == Decimal("3371.09")
    assert sell.commission == Decimal("0.84")
    assert sell.stamp_duty == Decimal("1.69")
    assert sell.transfer_fee == Decimal("0.03")

    for trade in (buy, sell):
        for field in ("amount", "commission", "stamp_duty", "transfer_fee"):
            value = getattr(trade, field)
            assert value == _cent(value), field


def test_cash_deduction_equals_persisted_cent_values():
    """核心不变量：引擎现金变动 == 落库后的成交额 ± 落库后各项费用。"""
    initial = Decimal("100000")
    engine = ExecutionEngine(_dispatcher(), SimulatedT1Checker())
    account = Account(initial)

    buy = engine.execute(_order(), account, None)
    persisted_buy = sum(_cent(getattr(buy, f)) for f in (
        "amount", "commission", "stamp_duty", "transfer_fee"))
    assert initial - account.cash == persisted_buy

    # T+1：持仓建在 7/30，次日（7/31）可卖
    position = Position(_CODE)
    position.apply_trade(buy)
    sell = engine.execute(
        _order(TradeType.SELL, bar_time=datetime(2026, 7, 31, 15, 0)),
        account, position,
    )
    assert sell is not None
    persisted_sell = (
        _cent(sell.amount)
        - sum(_cent(getattr(sell, f)) for f in (
            "commission", "stamp_duty", "transfer_fee"))
    )
    # 卖出前现金 = initial - persisted_buy；卖出后应精确回到该值 + 净流入。
    assert account.cash == (
        initial - persisted_buy + persisted_sell
    )


def test_scaled_to_keeps_cent_precision():
    trade = _dispatcher().place_order(_order())
    scaled = trade.scaled_to(100)
    for field in ("amount", "commission", "stamp_duty", "transfer_fee"):
        value = getattr(scaled, field)
        assert value == _cent(value), field
    assert scaled.amount == _cent(scaled.price * 100)


def test_shadow_dispatcher_keeps_cent_precision():
    trade = ShadowDispatcher(None).place_order(_order())
    for field in ("amount", "commission", "stamp_duty", "transfer_fee"):
        value = getattr(trade, field)
        assert value == _cent(value), field


def test_reconciliation_cash_checks_have_zero_residual():
    """端到端：新口径下勾稽自检的逐日 / 累计现金误差都应为 0。"""
    initial = Decimal("100000")
    d = _dispatcher()
    buy = d.place_order(_order())
    sell = d.place_order(_order(
        TradeType.SELL, bar_time=datetime(2026, 7, 31, 15, 0)))

    buy_cost = buy.amount + buy.commission + buy.stamp_duty + buy.transfer_fee
    sell_net = sell.amount - sell.commission - sell.stamp_duty - sell.transfer_fee
    cash_1 = initial - buy_cost
    cash_2 = cash_1 + sell_net

    def snap(day, cash):
        return SimpleNamespace(
            snap_date=day, cash=cash, market_value=Decimal("0"),
            total_value=cash, daily_return=None, cumulative_return=None)

    snaps = [
        snap(date(2026, 7, 30), cash_1),
        snap(date(2026, 7, 31), cash_2),
        snap(date(2026, 8, 3), cash_2),
    ]
    def as_row(trade):
        """交易明细表行（有 bar_time 列；TradeEvent 对应字段是 trade_time）。"""
        return SimpleNamespace(
            bar_time=trade.trade_time, trade_type=trade.trade_type,
            price=trade.price, quantity=trade.quantity, amount=trade.amount,
            commission=trade.commission, stamp_duty=trade.stamp_duty,
            transfer_fee=trade.transfer_fee,
        )

    result = build_reconciliation(
        snaps, [as_row(buy), as_row(sell)],
        {"initial_capital": float(initial)})
    by_key = {c["key"]: c for c in result["checks"]}
    for key in ("cash_flow", "cash_cumulative"):
        assert by_key[key]["passed"] is True
        # 只剩 Decimal → float 转换噪声，不再有分以下入账残差。
        assert by_key[key]["max_error"] < 1e-9


def test_fee_rounding_version_is_stable():
    assert FEE_ROUNDING_VERSION == "fee_cent_rounding_v1"
