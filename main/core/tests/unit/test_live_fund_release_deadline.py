"""资金释放补放的 09:40 硬截止（问题 G，2026-12-23）。

旧实现把「hm >= 截止点」当**终局档**：过 09:40 的第一次 tick 仍会按最新价补全尺寸
或缩量报单——通道停摆到下午恢复时等于「按下午价追买」，与回测 next-open 口径脱钩。

本文件锁定：
- 09:40 及以后一律不补报：只清「待资金释放」标记，把单交回常规 deferred 语义；
- 终局档只在 09:40 前的最后一分钟窗口内执行一次（幂等）；
- 截止点之前/之后都不重复补报同一单。
"""
from datetime import date, datetime
from decimal import Decimal

from core.engine.event import OrderEvent
from core.models import LiveDecisionEvent
from core.tests.unit.test_live_engine import (
    _calendar_engine,
    _db_factory,
    _make_dispatcher,
    _portfolio_single,
    _Recorder,
)
from tq_iquant_shared.constants import SignalType, TradeType

STOCK = "600000.SH"
DAY = date(2026, 8, 25)
SIGNAL_DAY = date(2026, 8, 24)


def _engine(factory, port, disp, now):
    engine = _calendar_engine(factory, port, disp, [DAY], STOCK)
    engine._fund_release_price_mode = "open"
    engine._day_open_price = lambda code: Decimal("9.0")
    engine._fund_release_deadline_done_date = None
    engine._fund_release_final_done_date = None
    return engine


def _awaiting_order(engine, qty=600):
    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=STOCK,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=qty, price=Decimal("9.0"),
        bar_time=datetime(2026, 8, 25, 9, 31),
        signal_name="open_sig", signal_bar_date=SIGNAL_DAY,
    )
    order._awaiting_fund_release = True
    engine._signal_bar_deferred.append(order)
    return order


def test_after_deadline_hands_back_without_submitting(monkeypatch):
    """14:00 才恢复也不补报：不报单、清标记、单仍在 deferred 队列。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    monkeypatch.setattr("core.engine.live_engine.now_shanghai",
                        lambda: datetime(2026, 8, 25, 14, 0))
    engine = _engine(factory, port, disp, None)
    order = _awaiting_order(engine)

    engine._release_fund_waiting_orders()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert order._awaiting_fund_release is False
    assert order in engine._signal_bar_deferred
    assert engine._fund_release_deadline_done_date == DAY
    db = factory()
    events = db.query(LiveDecisionEvent).filter_by(
        gate="fund_release_deadline").all()
    db.close()
    assert events and "09:40" in (events[0].message or "")


def test_final_sweep_submits_before_deadline(monkeypatch):
    """09:39（截止前最后一分钟）终局档仍按全尺寸补报一次。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    monkeypatch.setattr("core.engine.live_engine.now_shanghai",
                        lambda: datetime(2026, 8, 25, 9, 39))
    engine = _engine(factory, port, disp, None)
    order = _awaiting_order(engine)

    engine._release_fund_waiting_orders()

    assert any(r.url.path == "/order" for r in rec.requests)
    assert order._awaiting_fund_release is False
    assert engine._fund_release_final_done_date == DAY
    assert engine._fund_release_deadline_done_date is None   # 未到截止点


def test_final_sweep_is_idempotent_within_window(monkeypatch):
    """同一分钟再次轮询不重复扫（终局档只执行一次）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    monkeypatch.setattr("core.engine.live_engine.now_shanghai",
                        lambda: datetime(2026, 8, 25, 9, 39))
    engine = _engine(factory, port, disp, None)
    _awaiting_order(engine)
    engine._release_fund_waiting_orders()
    assert len([r for r in rec.requests if r.url.path == "/order"]) == 1
    assert engine._fund_release_final_done_date == DAY

    # 再轮询一次：终局档已用过 → 不重复扫、不重复报
    engine._release_fund_waiting_orders()
    assert len([r for r in rec.requests if r.url.path == "/order"]) == 1


def test_no_release_before_window_start(monkeypatch):
    """09:29 之前不进入补放（窗口未开）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    monkeypatch.setattr("core.engine.live_engine.now_shanghai",
                        lambda: datetime(2026, 8, 25, 9, 29))
    engine = _engine(factory, port, disp, None)
    order = _awaiting_order(engine)

    engine._release_fund_waiting_orders()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert order._awaiting_fund_release is True
