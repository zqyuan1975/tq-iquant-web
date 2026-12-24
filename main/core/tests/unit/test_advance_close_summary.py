"""P1-4（2026-12-24）：提前轮可观测性与闭环。

三件事：
1. 15:05 落一条 ``advance_close_summary``（judged/ordered/filled/canceled/
   skipped/supplemented/reversed 计数），同日幂等，只读聚合既有台账；
2. 提前轮每笔真实委托提交后补一条 ``advance_close_order`` 事件（message 内嵌
   ``order_id=``），让「判定价 → 信号 → 委托」可追溯；
3. 会话列表 ``advance_close_today`` 只读聚合（是否启用 / 今日是否执行 / 各项计数），
   供详情页状态条使用。
"""
from datetime import datetime, time
from decimal import Decimal
from types import SimpleNamespace

from core.engine.event import BarEvent
from core.engine.live.daily_closer import DailyCloser
from core.engine.live.timing import today_shanghai
from core.engine.live_engine import LiveEngine
from core.models import (
    Base, LiveDecisionEvent, LiveOrder,
)
from core.tests.unit.test_live_engine import _db_factory
from tq_iquant_shared.constants import SignalType, TradeType

# 台账的「当日」口径由生产代码用 today_shanghai() 取（_advance_close_today 等），
# 硬编码日期跨日必失败 → 用例跟随同一口径。
_TODAY = today_shanghai()
_DAILY_TIME = datetime.combine(_TODAY, time(15, 0))
_NOW = datetime.combine(_TODAY, time(15, 6))


class _Cal:
    def is_trading_day(self, d):  # noqa: ARG002
        return True


def _closer(factory, emitted):
    ctx = SimpleNamespace(
        session_id=1, portfolios=[], db_session_factory=factory,
        clock=lambda: _NOW,
    )
    return DailyCloser(
        ctx=ctx, market_data=None, breaker=None, orders=None,
        on_bar=lambda *a, **k: None,
        calendar_provider=lambda: _Cal(),
        emit=lambda kind, payload: emitted.append((kind, payload)),
        set_bridge_offline=lambda: None,
        advance_close_enabled=True,
    )


def _ev(factory, gate, *, code="600000.SH", message="", action="judge"):
    db = factory()
    db.add(LiveDecisionEvent(
        live_session_id=1, gate=gate, layer="signal", action=action,
        portfolio_id=1, strategy_id=1, stock_code=code,
        bar_time=_DAILY_TIME, param_name="advance_close", message=message))
    db.commit()
    db.close()


def _order(factory, oid=101, status="filled"):
    db = factory()
    db.add(LiveOrder(
        id=oid, live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="600000.SH", trade_type="buy", order_type="limit",
        price=Decimal("9.35"), quantity=1000, filled_quantity=1000,
        status=status, signal_type="OPEN", signal_name="open_sig",
        bar_time=_DAILY_TIME))
    db.commit()
    db.close()


def test_summary_event_counts_and_idempotent():
    factory, _ = _db_factory()
    emitted = []
    closer = _closer(factory, emitted)
    # 2 条判定、1 条委托（指向已成交 order 101）、1 条跳过、1 条反转复核
    _ev(factory, "advance_close_judgement", code="600000.SH")
    _ev(factory, "advance_close_judgement", code="600001.SH")
    _ev(factory, "advance_close_order",
        message="order_id=101 qty=1000 judge=9.35 exec=9.36 signal=OPEN/open_sig")
    _ev(factory, "advance_close_skipped", action="skip",
        message="14:50 提前轮次跳过（exec_price_missing）")
    _ev(factory, "advance_close_recheck", action="recheck",
        message="judge=9.35 final_close=9.2 reversed=True disposition=none")
    _order(factory, 101, status="filled")

    closer._record_advance_summary(_TODAY, _DAILY_TIME, supplemented=1)

    db = factory()
    row = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "advance_close_summary").one()
    db.close()
    assert row.action == "summary"
    assert "judged=2" in row.message
    assert "ordered=1" in row.message
    assert "filled=1" in row.message
    assert "canceled=0" in row.message
    assert "skipped=1" in row.message
    assert "supplemented=1" in row.message
    assert "reversed=1" in row.message
    assert row.param_value == Decimal("1") or float(row.param_value) == 1.0
    # SSE：一条 risk 汇总（工作台实时可见）
    kinds = [k for k, _ in emitted]
    assert kinds == ["risk"]
    payload = emitted[0][1]
    assert payload["gate"] == "advance_close_summary"
    assert payload["judged"] == 2 and payload["ordered"] == 1
    assert payload["reversed"] == 1 and payload["supplemented"] == 1

    # 同日幂等：第二次不再写新行
    closer._record_advance_summary(_TODAY, _DAILY_TIME, supplemented=1)
    db = factory()
    assert db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "advance_close_summary").count() == 1
    db.close()


def test_summary_counts_canceled_orders():
    factory, _ = _db_factory()
    closer = _closer(factory, [])
    _ev(factory, "advance_close_order",
        message="order_id=202 qty=500 judge=9.3 exec=9.31 signal=OPEN/x")
    _order(factory, 202, status="canceled")

    closer._record_advance_summary(_TODAY, _DAILY_TIME)

    db = factory()
    row = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "advance_close_summary").one()
    db.close()
    assert "canceled=1" in row.message
    assert "filled=0" in row.message


def test_engine_records_order_trace_with_order_id():
    """提交后补一条 advance_close_order 事件（message 内嵌 order_id）。"""
    factory, _ = _db_factory()
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1, db_session_factory=factory)
    eng._engine_key = "tdx"
    db = factory()
    order = SimpleNamespace(
        strategy_id=1, stock_code="600000.SH", quantity=1000,
        signal_type=SignalType.OPEN, signal_name="open_sig",
        _live_order_id=None)
    bar = BarEvent(
        stocks={"600000.SH": {"open": Decimal("9.3"), "high": Decimal("9.4"),
                              "low": Decimal("9.2"), "close": Decimal("9.35"),
                              "volume": 500}},
        bar_time=_DAILY_TIME, period="1d", advance_close=True,
        exec_prices={"600000.SH": Decimal("9.36")},
    )
    # 未真正落库的订单不产生 trace（_live_order_id 为空）
    eng._record_advance_close_orders(SimpleNamespace(portfolio_id=1), bar, db, [order])
    assert db.query(LiveDecisionEvent).count() == 0

    order._live_order_id = 101
    eng._record_advance_close_orders(SimpleNamespace(portfolio_id=1), bar, db, [order])
    row = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "advance_close_order").one()
    db.close()
    assert "order_id=101" in row.message
    assert "judge=9.35" in row.message
    assert "exec=9.36" in row.message
    assert row.action == "submit"
    assert float(row.param_value) == 9.35
    assert float(row.actual_value) == 9.36


def test_service_advance_close_today_aggregates():
    """会话列表只读聚合：判定/委托/成交/撤单/跳过/翻转 + 今日是否已执行。"""
    from core.services.live_service import _advance_close_today

    factory, _ = _db_factory()
    db = factory()
    session = SimpleNamespace(
        id=1, advance_close_enabled=True, advance_close_time="14:52",
        advance_close_done_date=_TODAY.isoformat())
    _ev(factory, "advance_close_judgement", code="600000.SH")
    _ev(factory, "advance_close_order",
        message="order_id=101 qty=1000 judge=9.35 exec=9.36 signal=OPEN/open_sig")
    _ev(factory, "advance_close_skipped", action="skip", code="600002.SH")
    _ev(factory, "advance_close_recheck", action="recheck",
        message="reversed=True disposition=none")
    _order(factory, 101, status="filled")

    out = _advance_close_today(db, [session])
    db.close()

    assert out[1]["enabled"] is True
    assert out[1]["time"] == "14:52"
    assert out[1]["done"] is True
    assert out[1]["judged"] == 1
    assert out[1]["ordered"] == 1
    assert out[1]["filled"] == 1
    assert out[1]["canceled"] == 0
    assert out[1]["skipped"] == 1
    assert out[1]["reversed"] == 1
