"""G1：待放行顺延委托的人工放行 / 放弃（2026-11-18）单元测试。"""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.bar_poller import BarPoller
from core.engine.event import BarEvent, OrderEvent
from core.engine.live_engine import LiveEngine
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import Base, LiveDecisionEvent, LiveOrder
from core.tq.utils import TDXLockTimeout
from tq_iquant_shared.constants import SignalType, TradeType

_STOCK = "600000.SH"
_SIGNAL_DAY = datetime(2026, 8, 4, 15, 0)


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionLocal, engine


def _portfolio():
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1m",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("0.1"),
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


class _StubDispatcher:
    channel = "test"
    supports_remark = False
    supports_cancel = True
    supports_backfill = False
    last_enqueued_order_id = None
    last_unconfirmed_order_id = None
    last_broker_order_id = None
    last_unconfirmed_message = None
    last_cancel_result = None

    def __init__(self, exc=None):
        self._exc = exc
        self.placed = []

    def query_calendar(self, *args, **kwargs):
        raise RuntimeError("calendar unavailable in stub")

    def query_orders(self):
        return []

    def heartbeat(self):
        return True

    def order_id(self, order):
        return ("stub" + str(order.stock_code)
                + str(order.bar_time)).ljust(32, "0")[:32]

    def place_order(self, order, price_type=None):
        self.placed.append(order)
        if self._exc is not None:
            raise self._exc
        from core.engine.event import TradeEvent
        return TradeEvent(
            strategy_id=order.strategy_id, portfolio_id=order.portfolio_id,
            stock_code=order.stock_code, trade_type=order.trade_type,
            price=order.price, quantity=order.quantity,
            amount=order.price * order.quantity,
            commission=Decimal("5"), stamp_duty=Decimal("0"),
            trade_time=order.bar_time, signal_type=order.signal_type,
            signal_name=order.signal_name,
        )

    def check_price_limit(self, code, side, price):
        return None

    def price_limit_bounds(self, code):
        return None

    def get_positions(self):
        return []

    def get_cash(self):
        return {}

    def execution_receipts(self):
        return []


def _engine(factory, port, disp):
    poller = BarPoller(disp, [_STOCK], period="1m", count=10)
    engine = LiveEngine(
        session_id=1, portfolios=[port], dispatcher=disp,
        bar_poller=poller, db_session_factory=factory,
    )
    # 固定到交易时段（人工放行按当下重走闸门；09:31 允许盘中提交）
    engine.ctx.clock = lambda: datetime(2026, 8, 5, 9, 31)
    return engine


def _order(bar_time=None):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=100, price=Decimal("9.3"),
        bar_time=bar_time or _SIGNAL_DAY, signal_name="open_sig",
    )


def _deferred_row(db, bar_time=None, status="deferred", retry=2):
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=_STOCK, trade_type="buy", order_type="limit",
        price=Decimal("9.3"), quantity=100, status=status,
        bar_time=bar_time or _SIGNAL_DAY,
        error_message="gate=x;deferred_retry:n=%d;reason=test" % retry,
        signal_type="open", signal_name="open_sig",
    )
    db.add(row)
    db.commit()
    return row


def _queue_order(engine, row):
    order = _order()
    order._deferred_row_id = row.id
    # 生产口径：入队时固化信号 bar 日（recover / 正常建单都会写）。
    order.signal_bar_date = order.bar_time.date()
    engine._signal_bar_deferred.append(order)
    return order


def test_list_deferred_orders_moves_waiting_marker_to_status_note():
    """运行中会话的待放行列表（引擎序列化，非 svc 回退路径）：

    历史 marker（waiting_first_bar:since=…）不得出现在错误列，等待说明走
    status_note；日线级给「等 T+1 开盘」且不含 00:00:00。
    """
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row = _deferred_row(db, bar_time=datetime(2026, 11, 30, 0, 0))
    row.error_message = "waiting_first_bar:since=2026-11-30T00:00"
    db.commit()

    item = engine.list_deferred_orders()[0]
    assert "waiting_first_bar" not in (item["error_message"] or "")
    assert item["error_message"] == ""
    note = item["status_note"]
    assert note["code"] == "deferred_daily_next_open"
    assert "等 T+1 开盘" in note["text"]
    assert "00:00" not in note["text"]
    assert note["date"] == "2026-11-30"
    db.close()


# ---- 列表 ----

def test_list_deferred_orders_marks_memory_and_retry():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row1 = _deferred_row(db, retry=2)
    row2 = _deferred_row(db, retry=0)
    _queue_order(engine, row1)

    items = engine.list_deferred_orders()
    by_id = {i["id"]: i for i in items}
    assert by_id[row1.id]["in_memory"] is True
    assert by_id[row1.id]["retry_count"] == 2
    assert by_id[row1.id]["signal_bar_date"] == "2026-08-04"
    assert by_id[row2.id]["in_memory"] is False
    db.close()


# ---- 放行 ----

def test_release_deferred_order_submits_and_clears_old_row():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._refresh_release_price = lambda order: None
    db = factory()
    row = _deferred_row(db)
    row_id = row.id
    target = _queue_order(engine, row)

    result = engine.release_deferred_order(row_id)
    assert result["status"] == "released"
    assert engine._signal_bar_deferred == []
    assert target in disp.placed

    db.expire_all()
    assert db.query(LiveOrder).filter(LiveOrder.id == row_id).first() is None
    rows = db.query(LiveOrder).all()
    assert len(rows) == 1
    assert rows[0].status in ("submitted", "filled")

    events = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "deferred_manual").all()
    assert [e.action for e in events] == ["release"]
    db.close()


def test_release_rejects_non_deferred_status():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row = _deferred_row(db, status="canceled")
    with pytest.raises(ValueError):
        engine.release_deferred_order(row.id)
    db.close()


def test_release_rejects_unknown_and_non_auto():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    with pytest.raises(LookupError):
        engine.release_deferred_order(999)

    db = factory()
    row = _deferred_row(db)
    engine.execution_mode = "alert"
    with pytest.raises(ValueError):
        engine.release_deferred_order(row.id)
    db.close()


def test_release_not_in_memory_rejected():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row = _deferred_row(db)
    with pytest.raises(ValueError):
        engine.release_deferred_order(row.id)
    db.close()


def test_release_submit_error_requeues_and_keeps_deferred_row():
    """发单异常被引擎判定为可重排拒单 → 释放动作回 blocked，不产生双份委托。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    disp = _StubDispatcher(exc=TDXLockTimeout("tq lock timeout"))
    engine = _engine(factory, port, disp)
    engine._refresh_release_price = lambda order: None
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)

    result = engine.release_deferred_order(row.id)

    assert result["status"] == "blocked"
    assert target in engine._signal_bar_deferred
    # 回队必须保留原信号 bar 时间：否则后续每根 bar 的跨日判定永假，静默冻结。
    assert target.bar_time == _SIGNAL_DAY
    db.expire_all()
    deferred = db.query(LiveOrder).filter(
        LiveOrder.status == "deferred").all()
    assert deferred and deferred[0].id == target._deferred_row_id
    db.close()


def test_release_submit_exception_requeues_with_original_bar_time():
    """提交链抛异常的回队分支同样要还原 bar_time。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._refresh_release_price = lambda order: None
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("submit boom")

    engine._submit_one_order = _boom
    with pytest.raises(RuntimeError):
        engine.release_deferred_order(row.id)

    assert target in engine._signal_bar_deferred
    assert target.bar_time == _SIGNAL_DAY
    db.close()


def test_release_signal_bar_uses_signal_date_even_if_bar_time_rewritten():
    """bar_time 被人工放行改写成当日时，跨日判定仍按 signal_bar_date 放行。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._refresh_release_price = lambda order: None
    engine._started_at = None
    engine._calendar.is_fail_open = lambda _d: False
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)
    # 模拟 2026-11-24 事故：内存 bar_time 已被改成当日
    target.bar_time = datetime(2026, 8, 5, 9, 25)

    bar = BarEvent(bar_time=datetime(2026, 8, 5, 9, 31), period="1m")
    released = engine._release_signal_bar_deferred(port, bar)

    assert released == [target]
    assert target.bar_time == bar.bar_time
    assert target not in engine._signal_bar_deferred
    db.close()


def test_deferred_expired_when_bar_passes_due_window():
    """原有过期判定不受影响：due 当日收到过 bar，次日首根 bar 判过期取消。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._refresh_release_price = lambda order: None
    engine._started_at = None
    engine._calendar.is_fail_open = lambda _d: False
    engine._alert_message_safe = lambda _msg: None
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)
    # due=2026-08-05 当天收到过分钟 bar → 不顺延
    engine._prev_minute_bar_date = date(2026, 8, 5)

    bar = BarEvent(bar_time=datetime(2026, 8, 6, 9, 31), period="1m")
    released = engine._release_signal_bar_deferred(port, bar)

    assert released == []
    assert target not in engine._signal_bar_deferred
    db.expire_all()
    kept = db.query(LiveOrder).filter(LiveOrder.id == row.id).first()
    assert kept.status == "canceled"
    db.close()


# ---- 放弃 ----

def test_abandon_deferred_order_marks_canceled_and_audits():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row = _deferred_row(db)
    _queue_order(engine, row)

    result = engine.abandon_deferred_order(row.id, "人工判断信号失效")
    assert result["status"] == "abandoned"
    assert engine._signal_bar_deferred == []

    db.expire_all()
    kept = db.query(LiveOrder).filter(LiveOrder.id == row.id).first()
    assert kept.status == "canceled"
    assert "人工放弃" in (kept.error_message or "")
    events = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "deferred_manual").all()
    assert any(e.action == "abandon" for e in events)
    db.close()


def test_abandon_requires_deferred_status_and_confirm_less_is_api_level():
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    row = _deferred_row(db, status="submitted")
    with pytest.raises(ValueError):
        engine.abandon_deferred_order(row.id)
    with pytest.raises(LookupError):
        engine.abandon_deferred_order(123456)
    db.close()


# ---- 顺延买单资金闸（2026-12-01）----

def _buy_order(quantity: int, price: str = "9.3") -> OrderEvent:
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=quantity, price=Decimal(price),
        bar_time=_SIGNAL_DAY, signal_name="open_sig",
    )


def _submit_deferred(engine, db, port, order):
    engine._submit_one_order(db, port, order, "1d", post_close=True)
    engine._drain_decisions(db, port)
    db.commit()


def _cash_events(db, action=None):
    q = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "insufficient_cash")
    if action:
        q = q.filter(LiveDecisionEvent.action == action)
    return q.all()


def test_deferred_buy_skipped_when_cash_below_target_share():
    """顺延单建单即过资金闸：可用 < 目标份额 80% → 整笔不排队 + 可读事件。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("2000")
    db = factory()

    _submit_deferred(engine, db, port, _buy_order(600))

    assert engine._signal_bar_deferred == []
    assert db.query(LiveOrder).count() == 0
    events = _cash_events(db, "skip")
    assert len(events) == 1
    assert "资金不足" in (events[0].message or "")
    assert "差" in (events[0].message or "")
    db.close()


def test_deferred_buy_shrinks_to_available_cash():
    """可用够 80% 门槛但不足目标 → 按可用现金缩到整手后排队。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("5000")
    db = factory()

    order = _buy_order(600)
    _submit_deferred(engine, db, port, order)

    assert order.quantity == 500
    assert order.target_quantity == 600
    row = db.query(LiveOrder).one()
    assert row.status == "deferred" and row.quantity == 500
    assert len(_cash_events(db, "shrink")) == 1
    db.close()


def test_deferred_buys_deduct_cash_sequentially():
    """同轮多笔顺延买单逐笔扣减：前一笔占用后，后一笔不足门槛即跳过。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("5500")
    db = factory()

    _submit_deferred(engine, db, port, _buy_order(600))
    _submit_deferred(engine, db, port, _buy_order(600))

    rows = db.query(LiveOrder).all()
    assert len(rows) == 1 and rows[0].quantity == 500
    assert len(engine._signal_bar_deferred) == 1
    assert len(_cash_events(db, "skip")) == 1
    db.close()


def test_release_rejected_when_current_cash_short_with_shortfall():
    """放行前按当前可用现金复核：超出即拒绝并回报缺口，单子回队不丢。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._refresh_release_price = lambda order: None
    engine._buy_available_cash = lambda *_a, **_k: Decimal("100")
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)

    result = engine.release_deferred_order(row.id)

    assert result["status"] == "blocked"
    assert result["reason"] == "insufficient_cash"
    assert result["required"] == pytest.approx(930.0)
    assert result["available"] == pytest.approx(100.0)
    assert result["shortfall"] == pytest.approx(830.0)
    assert "还差" in result["message"]
    assert target in engine._signal_bar_deferred
    db.expire_all()
    assert db.query(LiveOrder).filter(LiveOrder.id == row.id).one().status == "deferred"
    events = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "deferred_manual",
        LiveDecisionEvent.action == "block").all()
    assert events and "还差" in (events[0].message or "")
    db.close()


def test_list_deferred_orders_reports_cash_shortfall_in_release_order():
    """列表按放行顺序逐笔扣减可用现金：后面的单标出还差多少且不可达。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("1000")
    db = factory()
    row1 = _deferred_row(db)
    row2 = _deferred_row(db)
    _queue_order(engine, row1)
    _queue_order(engine, row2)

    items = {i["id"]: i for i in engine.list_deferred_orders()}
    assert items[row1.id]["required_amount"] == pytest.approx(930.0)
    assert items[row1.id]["cash_available"] == pytest.approx(1000.0)
    assert items[row1.id]["shortfall"] == 0.0
    assert items[row1.id]["reachable"] is True
    assert items[row2.id]["cash_available"] == pytest.approx(70.0)
    assert items[row2.id]["shortfall"] == pytest.approx(860.0)
    assert items[row2.id]["reachable"] is False
    db.close()
