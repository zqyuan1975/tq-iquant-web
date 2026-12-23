"""外部/人工成交回写组合现金（问题 E，2026-12-23）。

背景：外部/人工成交过去只留痕（持仓由桥快照镜面覆盖），现金完全不回写——
买入不扣、卖出不入，实测虚拟账面比柜台高 6.7 万~20 万，资金闸与净值/回撤都失真。

本文件锁定：
- 买入扣「成交额 + 佣金（+ 印花税）」、卖出加「成交额 − 费用」；
- 幂等：同一批 /deals 反复轮询只入账一次；分笔成交量增加只补增量；
- 重启：接缝水位之前的成交已含在接缝现金里（不重复入账），水位之后补回，
  且 recover 用 seed 回填「已入账量」，本会话后到的分笔仍只补增量；
- 持仓仍然不动（数量/成本以桥快照镜面为准）；
- cash_diff 对账告警保持不动（二次校验）。
"""
from datetime import datetime
from decimal import Decimal

from core.tests.unit.test_live_engine import (
    _db_factory,
    _make_dispatcher,
    _make_engine,
    _mock_orders_deals,
    _portfolio_single,
    _Recorder,
)

STOCK = "600000.SH"
INITIAL = Decimal("100000")

_DEAL_BUY_100 = {
    "order_ref": "ext-buy-1", "trade_id": "T-BUY-1",
    "instrument": "600000", "exchange": "SH",
    "direction": 48, "offset_flag": 48, "side": "BUY",
    "price": 11.83, "volume": 100, "amount": 1183.0,
    "commission": 5.0, "trade_time": "093100", "trade_date": "20260825",
}


def _deals_engine(deals, factory, port):
    rec = _Recorder()
    _mock_orders_deals(rec, orders=[], deals=deals)
    disp, _ = _make_dispatcher(rec)
    return _make_engine(disp, factory, port)


def test_external_buy_deducts_cash_once_across_polls():
    """外部买入：现金扣「成交额 + 佣金」，重复轮询不重复扣。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    deals = [dict(_DEAL_BUY_100)]
    engine = _deals_engine(deals, factory, port)
    assert port.account.cash == INITIAL

    engine._poll_deals()
    engine._poll_deals()
    engine._poll_deals()

    assert port.account.cash == INITIAL - Decimal("1188")   # 1183 + 5


def test_external_sell_credits_cash_net_of_fees():
    """外部卖出：现金加「成交额 − 佣金 − 印花税」，持仓不动。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    # 印花税按组合费率口径补记（与普通成交 apply_trade 同源）
    port.cost_params = {"stamp_duty_rate": Decimal("0.0005")}
    deals = [{
        "order_ref": "ext-sell-1", "trade_id": "T-SELL-1",
        "instrument": "600000", "exchange": "SH",
        "direction": 49, "offset_flag": 49, "side": "SELL",
        "price": 12.0, "volume": 100, "amount": 1200.0,
        "commission": 5.0,
        "trade_time": "093200", "trade_date": "20260825",
    }]
    engine = _deals_engine(deals, factory, port)

    engine._poll_deals()

    # 1200 − 5（佣金）− 0.6（印花税 1200×0.0005）
    assert port.account.cash == INITIAL + Decimal("1194.4")
    assert STOCK not in port.strategies[0].positions        # 持仓仍由镜面覆盖


def test_external_partial_fill_only_writes_back_increment():
    """分笔成交：成交量从 100 增到 300 → 只补 200 股的现金增量。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    deals = [dict(_DEAL_BUY_100)]
    engine = _deals_engine(deals, factory, port)
    engine._poll_deals()
    assert port.account.cash == INITIAL - Decimal("1188")

    deals.append({
        "order_ref": "ext-buy-1", "trade_id": "T-BUY-1",
        "instrument": "600000", "exchange": "SH",
        "direction": 48, "offset_flag": 48, "side": "BUY",
        "price": 11.83, "volume": 200, "amount": 2366.0,
        "commission": 10.0, "trade_time": "093500", "trade_date": "20260825",
    })
    engine._poll_deals()

    # 增量 200 股：2366 + 10
    assert port.account.cash == INITIAL - Decimal("1188") - Decimal("2376")


def test_restart_replays_external_cash_by_seed_watermark():
    """重启：现金按水位重放（只补一次），随后分笔增量仍只算增量。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    deals = [dict(_DEAL_BUY_100)]
    engine = _deals_engine(deals, factory, port)
    engine._poll_deals()
    assert port.account.cash == INITIAL - Decimal("1188")

    # 模拟重启：新引擎 + 新组合账本（现金回到初始），走 recover 重放
    port2, _ = _portfolio_single()
    engine2 = _deals_engine(deals, factory, port2)
    db = factory()
    engine2.recover(db)
    db.close()
    assert port2.account.cash == INITIAL - Decimal("1188")   # 重放一次，不重复

    # 重启后同一外部委托分笔增加 → 只补 200 股增量
    deals.append({
        "order_ref": "ext-buy-1", "trade_id": "T-BUY-1",
        "instrument": "600000", "exchange": "SH",
        "direction": 48, "offset_flag": 48, "side": "BUY",
        "price": 11.83, "volume": 200, "amount": 2366.0,
        "commission": 10.0, "trade_time": "093500", "trade_date": "20260825",
    })
    engine2._poll_deals()
    assert port2.account.cash == INITIAL - Decimal("1188") - Decimal("2376")


def test_external_cash_writeback_keeps_positions_untouched():
    """现金回写不碰虚拟持仓（数量/成本仍由桥快照镜面覆盖）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    deals = [dict(_DEAL_BUY_100)]
    engine = _deals_engine(deals, factory, port)

    engine._poll_deals()

    assert STOCK not in port.strategies[0].positions


def test_cash_diff_alarm_still_reported_after_writeback():
    """回写后仍保留 cash_diff 二次校验（不回写就取消对账）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine = _deals_engine([dict(_DEAL_BUY_100)], factory, port)
    engine._poll_deals()

    risks = []
    engine._emit = lambda kind, payload: risks.append((kind, payload))
    # 柜台可用比虚拟账本高 5000（> 1000 阈值）→ 仍应给出 cash_diff 告警
    engine._note_cash_diff(port.account.cash + Decimal("5000"))
    assert any(p.get("rule") == "cash_diff" for _k, p in risks)
