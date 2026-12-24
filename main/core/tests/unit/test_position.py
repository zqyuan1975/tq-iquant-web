from decimal import Decimal
from datetime import datetime

from core.engine.position import Position, is_convertible_bond, lot_size_for
from core.engine.event import TradeEvent
from tq_iquant_shared.constants import TradeType


def test_is_convertible_bond_prefixes():
    """沪深北可转债代码识别（实证自 TDX 板块32：沪11/深12/北81）。"""
    # 沪市可转债：110/111/113/118
    assert is_convertible_bond("111024.SH") is True
    assert is_convertible_bond("113709.SH") is True
    assert is_convertible_bond("118064.SH") is True
    # 深市可转债：123/127/128
    assert is_convertible_bond("123273.SZ") is True
    assert is_convertible_bond("127096.SZ") is True
    # 北交所定向可转债：810
    assert is_convertible_bond("810011.BJ") is True
    # 普通股票 / 指数 / 基金一律 False
    assert is_convertible_bond("600000.SH") is False
    assert is_convertible_bond("000001.SZ") is False
    assert is_convertible_bond("920072.BJ") is False
    assert is_convertible_bond("000300.SH") is False
    assert is_convertible_bond("510300.SH") is False


def test_position_buy_cost_includes_fees():
    """买入费用（佣金+过户费）摊入持仓成本：与实盘柜台合并均价同口径。"""
    pos = Position("600000.SH")
    pos.buy(1000, Decimal("10"), fees=Decimal("7"))
    assert pos.avg_cost == Decimal("10.007")
    # 最高价仍按成交价（费用不进价格序列）
    assert pos.highest_price == Decimal("10")


def test_position_sell_pnl_deducts_fees():
    """卖出盈亏扣佣金+印花税+过户费。"""
    pos = Position("600000.SH")
    pos.buy(1000, Decimal("10"))
    pnl, amount = pos.sell(1000, Decimal("11"), fees=Decimal("11.5"))
    assert amount == Decimal("11000")
    assert pnl == Decimal("988.5")


def test_lot_size_for():
    """转债 10 张取整开关：关=全部100（原行为）；开=转债10/股票100。"""
    assert lot_size_for("111024.SH", False) == 100
    assert lot_size_for("111024.SH", True) == 10
    assert lot_size_for("600000.SH", True) == 100
    assert lot_size_for("810011.BJ", True) == 10


def test_position_same_day_sellable_t0():
    """可转债 T+0 回转（可选，默认关）：开启后当日买入当日可卖、可卖量含当日份额。"""
    buy_day = datetime(2026, 7, 30, 9, 35)
    # 默认 T+1：当日不可卖
    pos = Position("111024.SH")
    pos.apply_trade(_trade(TradeType.BUY, "200", 100, buy_day))
    assert pos.available_shares_on(buy_day.date()) == 0
    assert pos.can_sell_on(buy_day.date()) is False
    # T+0：当日全部可卖
    bond = Position("111024.SH", same_day_sellable=True)
    bond.apply_trade(_trade(TradeType.BUY, "200", 100, buy_day))
    assert bond.available_shares_on(buy_day.date()) == 100
    assert bond.can_sell_on(buy_day.date()) is True
    # 无持仓仍不可卖
    empty = Position("111024.SH", same_day_sellable=True)
    assert empty.can_sell_on(buy_day.date()) is False


def test_buy_sell():
    pos = Position("000001.SZ")
    pos.buy(1000, Decimal("10"))
    assert pos.quantity == 1000
    assert pos.avg_cost == Decimal("10")
    pnl, amount = pos.sell(500, Decimal("12"))
    assert pnl > 0
    assert pos.quantity == 500


def test_avg_cost():
    pos = Position("000001.SZ")
    pos.buy(1000, Decimal("10"))
    pos.buy(500, Decimal("12"))
    assert pos.avg_cost == Decimal("10.66666666666666666666666667")


def _trade(trade_type, price, quantity, trade_time):
    return TradeEvent(
        strategy_id=1,
        portfolio_id=1,
        stock_code="000001.SZ",
        trade_type=trade_type,
        price=Decimal(price),
        quantity=quantity,
        amount=Decimal(price) * quantity,
        commission=Decimal("0"),
        stamp_duty=Decimal("0"),
        trade_time=trade_time,
    )


def test_apply_trade_buy_updates_quantity_avg_cost_highest():
    pos = Position("000001.SZ")
    t = datetime(2026, 7, 30, 9, 30)
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, t))
    assert pos.quantity == 1000
    assert pos.avg_cost == Decimal("10")
    assert pos.highest_price == Decimal("10")
    assert pos.buy_time == t


def test_apply_trade_buy_weighted_avg_cost_and_highest():
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    pos.apply_trade(_trade(TradeType.BUY, "12", 500, datetime(2026, 7, 30, 10, 0)))
    assert pos.quantity == 1500
    assert pos.avg_cost == Decimal("10.66666666666666666666666667")
    assert pos.highest_price == Decimal("12")


def test_apply_trade_sell_reduces_quantity():
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    pos.apply_trade(_trade(TradeType.SELL, "12", 400, datetime(2026, 7, 30, 14, 0)))
    assert pos.quantity == 600


def test_full_close_resets_highest_price_on_reentry():
    """全平后再建仓，最高价应重置为新的建仓价，不得沿用旧持仓的高点。"""
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "50", 1000, datetime(2026, 7, 29, 9, 30)))
    assert pos.highest_price == Decimal("50")
    pos.apply_trade(_trade(TradeType.SELL, "45", 1000, datetime(2026, 7, 30, 9, 30)))
    assert pos.quantity == 0
    pos.apply_trade(_trade(TradeType.BUY, "40", 1000, datetime(2026, 8, 3, 9, 30)))
    assert pos.highest_price == Decimal("40")


def test_update_high_raises_only():
    """移动止损的持仓最高价只升不降。"""
    pos = Position("000001.SZ")
    pos.buy(1000, Decimal("10"))
    assert pos.highest_price == Decimal("10")
    pos.update_high(Decimal("12"))
    assert pos.highest_price == Decimal("12")
    pos.update_high(Decimal("11"))
    assert pos.highest_price == Decimal("12")


def test_buy_time_records_first_buy_only():
    pos = Position("000001.SZ")
    first = datetime(2026, 7, 29, 9, 30)
    second = datetime(2026, 7, 30, 9, 30)
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, first))
    pos.apply_trade(_trade(TradeType.BUY, "11", 500, second))
    assert pos.buy_time == first


def test_can_sell_t_plus_one():
    """T+1: 当天买入不可卖，昨天及之前买入可卖。"""
    pos = Position("000001.SZ")
    buy_day = datetime(2026, 7, 29, 9, 30)
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, buy_day))
    # 同一交易日卖出 → 不可卖
    assert pos.can_sell_on(buy_day.date()) is False
    # 下一交易日 → 可卖
    assert pos.can_sell_on(datetime(2026, 7, 30).date()) is True


def test_full_close_then_rebuy_same_day_not_sellable():
    """全平后同日再建仓：buy_time 重置为新买入时点 → 当日不可卖（T+1 语义）。

    回归：sell() 全平原先不清 buy_time，同日再建仓后 can_sell_on(当日) 误返回 True。
    """
    pos = Position("000001.SZ")
    t1 = datetime(2026, 7, 29, 9, 30)
    t2 = datetime(2026, 7, 30, 9, 30)
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, t1))
    pos.apply_trade(_trade(TradeType.SELL, "11", 1000, t2))
    assert pos.quantity == 0
    assert pos.buy_time is None  # 全平清空
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, t2))
    assert pos.buy_time == t2  # 重新建仓取新时点
    assert pos.can_sell_on(t2.date()) is False
    assert pos.available_shares_on(t2.date()) == 0


# ---------------- 首次建仓日 first_buy_date（时间止损口径，2026-12-24）---------
def test_apply_trade_sets_first_buy_date_once():
    """首次建仓日只由真实成交写入，加仓不改。"""
    from datetime import date as _date
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 29, 9, 30)))
    assert pos.first_buy_date == _date(2026, 7, 29)
    pos.apply_trade(_trade(TradeType.BUY, "11", 500, datetime(2026, 7, 31, 9, 30)))
    assert pos.first_buy_date == _date(2026, 7, 29)


def test_mirror_bridge_keeps_first_buy_date():
    """账户快照镜像只重建 T+1 桶与 buy_time，不改首次建仓日（时间止损口径）。"""
    from datetime import date as _date
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 29, 9, 30)))
    for day in (30, 31):
        pos.mirror_bridge(1000, 1000, Decimal("10.5"),
                          _date(2026, 7, day))
        assert pos.first_buy_date == _date(2026, 7, 29)
        assert pos.buy_time == datetime(2026, 7, day - 1)  # T+1 桶仍是镜像口径
        assert pos.available_shares_on(_date(2026, 7, day)) == 1000


def test_full_close_and_counter_zero_reset_first_buy_date():
    """全平（sell）与柜台无仓（mirror_bridge(0)）都清零首次建仓日。"""
    from datetime import date as _date
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 29, 9, 30)))
    assert pos.first_buy_date == _date(2026, 7, 29)
    pos.apply_trade(_trade(TradeType.SELL, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    assert pos.first_buy_date is None

    pos2 = Position("000001.SZ")
    pos2.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 29, 9, 30)))
    pos2.mirror_bridge(0, 0, None, _date(2026, 7, 30))
    assert pos2.first_buy_date is None


def test_partial_sell_keeps_first_buy_date_and_rebuy_does_not_rewrite():
    """部分平仓不清首次建仓日；随后加仓/再买入也不改写（仍按最初建仓日计时）。"""
    from datetime import date as _date
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 29, 9, 30)))
    pos.apply_trade(_trade(TradeType.SELL, "10.5", 400, datetime(2026, 7, 30, 9, 30)))
    assert pos.quantity == 600
    assert pos.first_buy_date == _date(2026, 7, 29)
    # 加仓（及此后任意买入）都不改写首次建仓日
    pos.apply_trade(_trade(TradeType.BUY, "11", 200, datetime(2026, 7, 31, 9, 30)))
    assert pos.quantity == 800
    assert pos.first_buy_date == _date(2026, 7, 29)


# ---------------- apply_reverse（切片5 G6 拒单/撤单反向修正）----------------

def test_apply_reverse_buy_reduces_quantity():
    """买入被撤：减持仓（原 apply_trade 加了 quantity）。"""
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    assert pos.quantity == 1000
    pos.apply_reverse(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    assert pos.quantity == 0
    assert pos.avg_cost == Decimal("0")  # 全平后均价重置


def test_apply_reverse_buy_partial_keeps_avg_cost():
    """买入被撤部分：持仓减少但非全平，均价保持原买入成本。"""
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    pos.apply_reverse(_trade(TradeType.BUY, "10", 400, datetime(2026, 7, 30, 9, 30)))
    assert pos.quantity == 600
    assert pos.avg_cost == Decimal("10")  # 均价不变


def test_apply_reverse_sell_adds_quantity_back():
    """卖出被撤：加持仓（原 apply_trade 减了 quantity），均价不变。"""
    pos = Position("000001.SZ")
    pos.apply_trade(_trade(TradeType.BUY, "10", 1000, datetime(2026, 7, 30, 9, 30)))
    pos.apply_trade(_trade(TradeType.SELL, "12", 400, datetime(2026, 7, 30, 14, 0)))
    assert pos.quantity == 600
    pos.apply_reverse(_trade(TradeType.SELL, "12", 400, datetime(2026, 7, 30, 14, 0)))
    assert pos.quantity == 1000
    assert pos.avg_cost == Decimal("10")  # 回补不改变成本
