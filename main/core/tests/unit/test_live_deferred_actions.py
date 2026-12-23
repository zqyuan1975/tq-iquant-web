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
from core.engine.live.order_machine import _ORDER_STATUS_CANCELED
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


def test_awaiting_fund_order_expires_after_due_window():
    """问题 J：等待资金释放的买单也纳入常规过期，逾期清标记并取消（不再滞留）。"""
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
    target._awaiting_fund_release = True      # 资金补放路径没跑过（晚启动）

    bar = BarEvent(bar_time=datetime(2026, 8, 6, 9, 31), period="1m")
    released = engine._release_signal_bar_deferred(port, bar)

    assert released == []
    assert target not in engine._signal_bar_deferred
    assert target._awaiting_fund_release is False
    db.expire_all()
    kept = db.query(LiveOrder).filter(LiveOrder.id == row.id).first()
    assert kept.status == "canceled"
    events = [e for e in engine._recorder.drain()
              if e.gate == "fund_release_deadline" and e.action == "expire"]
    assert events and "过期" in (events[0].message or "")
    db.close()


def test_awaiting_fund_order_kept_within_due_window():
    """到期日当天仍保留等待（不误杀），并继续走资金补放路径。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._refresh_release_price = lambda order: None
    engine._started_at = None
    engine._calendar.is_fail_open = lambda _d: False
    db = factory()
    row = _deferred_row(db)
    target = _queue_order(engine, row)
    target._awaiting_fund_release = True

    bar = BarEvent(bar_time=datetime(2026, 8, 5, 9, 31), period="1m")
    released = engine._release_signal_bar_deferred(port, bar)

    assert released == []
    assert target in engine._signal_bar_deferred
    assert target._awaiting_fund_release is True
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


def test_deferred_buy_queued_as_fund_waiting_when_cash_short():
    """资金不足不再丢弃：整笔入队标「待资金释放后放行」+ 可读事件。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("2000")
    db = factory()

    order = _buy_order(600)
    _submit_deferred(engine, db, port, order)

    assert len(engine._signal_bar_deferred) == 1
    assert order._awaiting_fund_release is True
    row = db.query(LiveOrder).one()
    assert row.status == "deferred" and row.quantity == 600
    assert "awaiting_fund_release:" in (row.error_message or "")
    events = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "awaiting_fund_release").all()
    assert len(events) == 1
    assert "待资金释放后放行" in (events[0].message or "")
    assert "差" in (events[0].message or "")
    db.close()


def test_deferred_buy_waits_instead_of_shrink():
    """可用不足目标时不再缩量（保持与回测单仓一致），整笔等回款。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("5000")
    db = factory()

    order = _buy_order(600)
    _submit_deferred(engine, db, port, order)

    assert order.quantity == 600
    assert order.target_quantity == 600
    assert order._awaiting_fund_release is True
    row = db.query(LiveOrder).one()
    assert row.status == "deferred" and row.quantity == 600
    db.close()


def test_deferred_buys_all_queue_with_fund_waiting():
    """同轮多笔买单资金不足时全部入队（等回款），不互相挤掉、不缩量。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._buy_available_cash = lambda *_a, **_k: Decimal("5500")
    db = factory()

    first = _buy_order(600)
    second = _buy_order(600)
    # 同键幂等去重只针对完全相同的逻辑单；这里用不同代码代表两只不同信号票
    second.stock_code = "600001.SH"
    _submit_deferred(engine, db, port, first)
    _submit_deferred(engine, db, port, second)

    rows = db.query(LiveOrder).all()
    assert len(rows) == 2 and all(r.quantity == 600 for r in rows)
    assert len(engine._signal_bar_deferred) == 2
    assert first._awaiting_fund_release and second._awaiting_fund_release
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "awaiting_fund_release").all()
    assert len(evs) == 2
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


# ---- 跨信号日风控卖单去重（2026-12-07 网络故障滞留单）----

def _risk_sell_order(code, day, strategy_id=1, signal_type=SignalType.TRAILING_STOP):
    return OrderEvent(
        strategy_id=strategy_id, portfolio_id=1, stock_code=code,
        trade_type=TradeType.SELL, signal_type=signal_type,
        quantity=100, price=Decimal("10"),
        bar_time=datetime.combine(day, datetime.min.time()),
        signal_name="trailing_stop",
    )


def _risk_deferred_row(db, code, day, strategy_id=1,
                       signal_type="trailing_stop"):
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=strategy_id,
        stock_code=code, trade_type="sell", order_type="limit",
        price=Decimal("10"), quantity=100, status="deferred",
        bar_time=datetime.combine(day, datetime.min.time()),
        signal_type=signal_type, signal_name=signal_type,
    )
    db.add(row)
    db.commit()
    return row


def test_risk_duplicate_supersedes_older_signal_day():
    """同(组合,策略,代码)风控卖单跨日重复：旧单撤销并写审计，新单保留。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    day_old, day_new = date(2026, 12, 4), date(2026, 12, 7)

    old_row = _risk_deferred_row(db, "600000.SH", day_old)
    old = _risk_sell_order("600000.SH", day_old)
    old.signal_bar_date = day_old
    old._deferred_row_id = old_row.id
    engine._signal_bar_deferred.append(old)
    new = _risk_sell_order("600000.SH", day_new)
    new.signal_bar_date = day_new

    assert engine._supersede_stale_risk_deferred(port, new, db) == 1
    engine._drain_decisions(db, port)
    db.commit()

    assert old not in engine._signal_bar_deferred
    row = db.get(LiveOrder, old_row.id)
    assert row.status == _ORDER_STATUS_CANCELED
    assert "跨信号日风控单去重" in (row.error_message or "")
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "risk_duplicate_superseded").all()
    assert len(evs) == 1
    assert "重复报单" in (evs[0].message or "")
    db.close()


def test_risk_duplicate_keeps_other_strategy_and_non_risk_sells():
    """不同策略各自持仓、非风控 CLOSE 卖单都是合法单，不得跨日合并。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    day_old, day_new = date(2026, 12, 4), date(2026, 12, 7)

    other = _risk_sell_order("600000.SH", day_old, strategy_id=2)
    other.signal_bar_date = day_old
    engine._signal_bar_deferred.append(other)
    close = _risk_sell_order("600001.SH", day_old,
                             signal_type=SignalType.CLOSE)
    close.signal_bar_date = day_old
    engine._signal_bar_deferred.append(close)
    new = _risk_sell_order("600000.SH", day_new)
    new.signal_bar_date = day_new

    assert engine._supersede_stale_risk_deferred(port, new, db) == 0
    assert other in engine._signal_bar_deferred
    assert close in engine._signal_bar_deferred
    db.close()


def test_risk_duplicate_sweeps_db_row_without_memory_queue():
    """重启/recover 场景：旧 deferred 行在库但内存队列未恢复，也要撤销。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    old_row = _risk_deferred_row(db, "600000.SH", date(2026, 12, 4))
    new = _risk_sell_order("600000.SH", date(2026, 12, 7))
    new.signal_bar_date = date(2026, 12, 7)

    assert engine._supersede_stale_risk_deferred(port, new, db) == 1
    db.commit()
    assert db.get(LiveOrder, old_row.id).status == _ORDER_STATUS_CANCELED
    db.close()


# ---- 卖出回款后买单补放（2026-12-08）----

def _waiting_buy(engine, db, code, qty=600):
    order = _buy_order(qty)
    order.stock_code = code
    order.signal_bar_date = date(2026, 8, 4)
    order._awaiting_fund_release = True
    engine._signal_bar_deferred.append(order)
    return order


def _stub_release_clock(monkeypatch, engine, hm=(9, 35), cash=Decimal("7000")):
    monkeypatch.setattr(
        "core.engine.live_engine.now_shanghai",
        lambda: datetime(2026, 8, 5, hm[0], hm[1]))
    engine._calendar.is_trading_day = lambda _d: True
    engine._buy_available_cash = lambda *_a, **_k: cash
    engine._day_open_price = lambda _code: Decimal("9.3")

    def _fresh(order):
        order.price = Decimal("9.3")
        return "quote"

    engine._refresh_submit_price = _fresh
    engine._submit_one_order = lambda *_a, **_k: None


def test_fund_release_releases_one_by_signal_order(monkeypatch):
    """每轮只补一只：按信号顺序（bar_time + seq）放行，其余继续等回款。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine)
    first = _waiting_buy(engine, db, "600000.SH")
    second = _waiting_buy(engine, db, "600001.SH")
    second.bar_time = first.bar_time + timedelta(minutes=1)

    engine._release_fund_waiting_orders()

    assert first not in engine._signal_bar_deferred
    assert first._awaiting_fund_release is False
    assert second in engine._signal_bar_deferred
    assert second._awaiting_fund_release is True
    ev = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release").one()
    assert ev.action == "release" and "卖出回款后补放" in (ev.message or "")
    db.close()


def test_fund_release_requires_five_percent_buffer(monkeypatch):
    """全尺寸档（09:35 前）：目标份额 6000，可用 6299 不放行，6300（+5%）放行。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 34), cash=Decimal("6299"))
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()
    assert order in engine._signal_bar_deferred

    engine._buy_available_cash = lambda *_a, **_k: Decimal("6300")
    engine._release_fund_waiting_orders()
    assert order not in engine._signal_bar_deferred
    db.close()


def test_fund_release_deadline_hands_back_to_regular_path(monkeypatch):
    """09:40 后：可用不足 80% 目标的单清标记 + 写审计，交回原有过期/顺延机制。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 41), cash=Decimal("100"))
    first = _waiting_buy(engine, db, "600000.SH")
    second = _waiting_buy(engine, db, "600001.SH")

    engine._release_fund_waiting_orders()

    assert first._awaiting_fund_release is False
    assert second._awaiting_fund_release is False
    assert len(engine._signal_bar_deferred) == 2
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_deadline").all()
    assert len(evs) == 2
    assert engine._fund_release_deadline_done_date == date(2026, 8, 5)
    db.close()


def test_fund_release_shrinks_only_after_0935(monkeypatch):
    """09:35 前只等全尺寸；进入尾段后可用 ≥80% 目标才缩量到整手。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 34), cash=Decimal("5000"))
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()
    assert order in engine._signal_bar_deferred
    assert order._awaiting_fund_release is True

    _stub_release_clock(monkeypatch, engine, hm=(9, 36), cash=Decimal("5000"))
    engine._release_fund_waiting_orders()

    assert order not in engine._signal_bar_deferred
    assert order._awaiting_fund_release is False
    # 5000 / 9.3 = 537.6 → 整手 500 股（目标 600 股）
    assert order.quantity == 500
    ev = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_shrink").one()
    assert ev.action == "release"
    assert ev.requested_qty == 600 and ev.final_qty == 500
    db.close()


def test_fund_release_final_sweep_prefers_full_then_shrink(monkeypatch):
    """09:40 前的终局档：先按信号顺序放全尺寸，剩余资金再对后续单缩量，不重复占用。

    2026-12-23（问题 G）：终局档从「过点后的第一次 tick」改为「截止前最后一分钟」，
    过 09:40 一律不补报（见 test_fund_release_after_deadline_does_not_submit）。
    """
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 39), cash=Decimal("11000"))
    first = _waiting_buy(engine, db, "600000.SH")
    second = _waiting_buy(engine, db, "600001.SH")
    second.bar_time = first.bar_time + timedelta(minutes=1)

    engine._release_fund_waiting_orders()

    assert first not in engine._signal_bar_deferred
    assert second not in engine._signal_bar_deferred
    assert first.quantity == 600          # 11000 ≥ 6000×1.05，全尺寸
    assert second.quantity == 500         # 余 5420 ≥ 4800，缩量到整手
    deadline_evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_deadline").all()
    assert deadline_evs == []
    assert engine._fund_release_final_done_date == date(2026, 8, 5)
    assert engine._fund_release_deadline_done_date is None   # 未到截止点
    db.close()


def test_fund_release_after_deadline_does_not_submit(monkeypatch):
    """09:41 起（哪怕资金充足）一律不补报，只把单交回常规 deferred（问题 G）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 41), cash=Decimal("100000"))
    first = _waiting_buy(engine, db, "600000.SH")
    second = _waiting_buy(engine, db, "600001.SH")
    second.bar_time = first.bar_time + timedelta(minutes=1)

    engine._release_fund_waiting_orders()

    assert first in engine._signal_bar_deferred
    assert second in engine._signal_bar_deferred
    assert first._awaiting_fund_release is False   # 标记已清，交回常规机制
    assert first.quantity == 600                   # 未缩量、未重报
    assert engine._fund_release_deadline_done_date == date(2026, 8, 5)
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_deadline").all()
    assert len(evs) == 2 and "09:40" in (evs[0].message or "")
    db.close()


def test_fund_release_shrink_can_be_disabled(monkeypatch):
    """严格口径：关掉缩量后，尾段仍只认 1.05 全尺寸，不足则继续等。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._fund_release_shrink_enabled = False
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 36), cash=Decimal("5000"))
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()

    assert order in engine._signal_bar_deferred
    assert order._awaiting_fund_release is True
    assert db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_shrink").all() == []
    db.close()


def test_blocked_release_requeues_and_does_not_count_spent(monkeypatch):
    """提交闸拦下（blocked）→ 回队且不占本轮资金（问题 I，2026-12-23）。

    旧实现「先出队再提交」，blocked 不回队 → 单丢失，spent 仍记账，同轮后续单
    被误判为资金已占用而缩量/放弃。这里用「第二只是否拿到全尺寸」区分：
    修复后 A 被拦不占额度 → B 仍按全尺寸 600 报；修复前 B 只会缩量到 500。
    """
    from core.engine.live_engine import _SUBMIT_BLOCKED, _SUBMIT_SUBMITTED

    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 39), cash=Decimal("11000"))
    first = _waiting_buy(engine, db, "600000.SH")
    second = _waiting_buy(engine, db, "600001.SH")
    second.bar_time = first.bar_time + timedelta(minutes=1)

    calls = []

    def _submit(_db, _port, order, *_a, **_k):
        calls.append(order.stock_code)
        if order.stock_code == "600000.SH":
            order._submit_outcome = _SUBMIT_BLOCKED
            order._submit_reason = "资金/T+1/仓位审批未通过"
        else:
            order._submit_outcome = _SUBMIT_SUBMITTED

    engine._submit_one_order = _submit
    engine._release_fund_waiting_orders()

    # A：被拦 → 回队、恢复原量、标记恢复，且未占用资金
    assert first in engine._signal_bar_deferred
    assert first._awaiting_fund_release is True
    assert first.quantity == 600
    # B：拿到的仍是全尺寸 600（A 没占额度）
    assert second not in engine._signal_bar_deferred
    assert second.quantity == 600
    assert calls == ["600000.SH", "600001.SH"]
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release",
        LiveDecisionEvent.action == "block").all()
    assert evs and "已回队" in (evs[0].message or "")
    db.close()


def test_deferred_submit_not_double_queued(monkeypatch):
    """提交链转 deferred（自己已回队）→ 不再重复入队。"""
    from core.engine.live_engine import _SUBMIT_DEFERRED

    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine, hm=(9, 31), cash=Decimal("11000"))
    order = _waiting_buy(engine, db, "600000.SH")

    def _submit(_db, _port, target, *_a, **_k):
        target._submit_outcome = _SUBMIT_DEFERRED
        engine._signal_bar_deferred.append(target)      # 模拟提交链自身回队

    engine._submit_one_order = _submit
    engine._release_fund_waiting_orders()

    assert [o for o in engine._signal_bar_deferred if o is order] == [order]
    assert order._awaiting_fund_release is False
    db.close()


def test_fund_release_uses_latest_price_with_slippage_cap(monkeypatch):
    """默认最新价口径：报单价 = 最新价 +1 跳，且不高于开盘价×1.05。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine)

    def _latest(order):
        order.price = Decimal("9.5")
        return "quote"

    engine._refresh_submit_price = _latest
    captured = {}

    def _submit(_db, _port, order, *_a, **_k):
        captured["price"] = order.price
        captured["qty"] = order.quantity

    engine._submit_one_order = _submit
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()

    assert order not in engine._signal_bar_deferred
    assert captured["price"] == Decimal("9.51")   # 9.50 + 1 跳
    assert captured["qty"] == 600
    ev = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release").one()
    assert "最新价" in (ev.message or "")
    db.close()


def test_fund_release_skips_when_latest_exceeds_slippage_cap(monkeypatch):
    """最新价较开盘涨幅超 5%：不追价，保持待放行，写触帽审计。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine)

    def _latest(order):
        order.price = Decimal("9.9")     # 开盘 9.3 × 1.05 = 9.765
        return "quote"

    engine._refresh_submit_price = _latest
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()

    assert order in engine._signal_bar_deferred
    assert order._awaiting_fund_release is True
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release_price_cap").all()
    assert len(evs) == 1 and "不追价" in (evs[0].message or "")
    db.close()


def test_fund_release_skips_without_fresh_quote(monkeypatch):
    """无当日新鲜盘口：本轮跳过，不退回开盘价。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    db = factory()
    _stub_release_clock(monkeypatch, engine)
    engine._refresh_submit_price = lambda _order: "signal"
    order = _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()

    assert order in engine._signal_bar_deferred
    evs = db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "fund_release",
        LiveDecisionEvent.action == "skip").all()
    assert len(evs) == 1 and "新鲜盘口" in (evs[0].message or "")
    db.close()


def test_fund_release_price_mode_open_keeps_old_behavior(monkeypatch):
    """mode=open：退回开盘价限价口径，不调用实时价刷新。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._fund_release_price_mode = "open"
    db = factory()
    _stub_release_clock(monkeypatch, engine)

    def _boom(_order):
        raise AssertionError("open 模式不得调用实时价刷新")

    engine._refresh_submit_price = _boom
    captured = {}

    def _submit(_db, _port, order, *_a, **_k):
        captured["price"] = order.price

    engine._submit_one_order = _submit
    _waiting_buy(engine, db, "600000.SH")

    engine._release_fund_waiting_orders()

    assert captured["price"] == Decimal("9.3")
    db.close()
