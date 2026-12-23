"""人工/外部成交覆盖闸（问题 A/B/D，2026-12-23）。

2026-12-15 真机：集合竞价 4 笔日线 BUY 自动确认失败进 deferred，人工在客户端
「全部发送」成交并补记为 external_deal；重启恢复 deferred 后 09:30 开盘档又放行
→ 连续竞价重复买入。既有覆盖闸只挡「全量覆盖」，本文件锁定修正后的口径：

- A：部分覆盖（人工 3000 / 本单 6000）只补差额，不全量重放；剩余不足一手或低于
  最小金额 → 放弃并记决策事件；
- B：覆盖按 (组合, 代码, 方向, 交易日) 匹配，strategy_id 降为次要条件——多策略
  共池时人工成交记到非信号策略仍要拦住，并留痕；
- D：覆盖查询异常 = 覆盖未知 → 按「已覆盖」处理（fail-closed，不重报）。

不开后端、不连通道：in-memory SQLite + MockTransport 桥。
"""
from datetime import date, datetime
from decimal import Decimal

from core.models import LiveOrder, LiveTrade
from core.tests.unit.test_live_engine import (
    _add_deferred_row,
    _breaker_engine,
    _calendar_engine,
    _db_factory,
    _make_dispatcher,
    _portfolio_single,
    _Recorder,
)

STOCK = "600000.SH"
DAY = date(2026, 8, 25)
# 信号日 = 前一交易日、执行日 = DAY（deferred 放行/重放的真实时序）
SIGNAL_DAY = date(2026, 8, 24)
BAR_TIME = datetime(2026, 8, 25, 10, 0)


def _external_trade(db, *, qty=300, side="buy", strategy_id=1, portfolio_id=1,
                    code=STOCK, when=None, tag="1"):
    """造一笔人工/外部成交（order_type=external 的 LiveOrder + 对应 LiveTrade）。"""
    when = when or datetime(2026, 8, 25, 9, 20)
    lo = LiveOrder(
        live_session_id=1, portfolio_strategy_id=portfolio_id,
        strategy_id=strategy_id, stock_code=code, trade_type=side,
        order_type="external", price=Decimal("9.0"), quantity=qty,
        filled_quantity=qty, status="filled", signal_name="external_deal",
        bar_time=when, bridge_order_id=("ext-%s" % tag)[:32],
    )
    db.add(lo)
    db.flush()
    db.add(LiveTrade(
        live_session_id=1, live_order_id=lo.id,
        portfolio_strategy_id=portfolio_id, strategy_id=strategy_id,
        stock_code=code, trade_type=side, price=Decimal("9.0"), quantity=qty,
        amount=Decimal("9.0") * Decimal(qty), commission=Decimal("5"),
        stamp_duty=Decimal("0"), trade_time=when,
    ))
    db.commit()
    return lo.id


def _buy_order(qty=300):
    from core.engine.event import OrderEvent
    from tq_iquant_shared.constants import SignalType, TradeType
    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=STOCK,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=qty, price=Decimal("9.0"), bar_time=BAR_TIME,
        signal_name="open_sig", signal_bar_date=SIGNAL_DAY,
    )
    # deferred 重放路径的等价标记：真实 2026-12-15 场景就是「重试次数 > 0」的单
    order._deferred_retry_count = 1
    return order


def _engine(factory, port, disp):
    return _calendar_engine(factory, port, disp, [SIGNAL_DAY, DAY], STOCK)


def _fix_today(monkeypatch, engine):
    """固定「今天」= 2026-08-26（上一交易日 8-25 的 deferred 行才不算陈旧）。"""
    from core.engine.trading_calendar import TradingCalendar
    monkeypatch.setattr(
        "core.engine.live_engine.now_shanghai",
        lambda: datetime(2026, 8, 26, 9, 0),
    )
    engine._calendar = TradingCalendar(
        lambda: [date(2026, 8, 24), date(2026, 8, 25), date(2026, 8, 26)]
    )


def _submitted_rows(factory):
    db = factory()
    try:
        return db.query(LiveOrder).filter(LiveOrder.order_type != "external").all()
    finally:
        db.close()


# --------------------------------------------------------------- A：全量 / 零覆盖

def test_submit_gate_blocks_when_fully_covered_by_external_trade():
    """全量覆盖：人工成交量 ≥ 本单数量 → 不再报单。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    _external_trade(db, qty=300, tag="full")
    engine._submit_one_order(db, port, _buy_order(300), "1d")
    db.close()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert _submitted_rows(factory) == []


def test_submit_gate_submits_only_remainder_when_partially_covered():
    """部分覆盖：本单 600，人工已成交 200 → 只报剩余 400（绝不全量重放）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    _external_trade(db, qty=200, tag="partial")
    order = _buy_order(600)
    engine._submit_one_order(db, port, order, "1d")
    db.close()

    assert any(r.url.path == "/order" for r in rec.requests)
    rows = _submitted_rows(factory)
    assert len(rows) == 1
    assert rows[0].quantity == 400          # 差额，不是 600
    assert order.quantity == 400


def test_submit_gate_passes_unchanged_without_cover():
    """零覆盖：无人工成交 → 按原量提交（对照基线）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    engine._submit_one_order(db, port, _buy_order(600), "1d")
    db.close()

    assert any(r.url.path == "/order" for r in rec.requests)
    rows = _submitted_rows(factory)
    assert [r.quantity for r in rows] == [600]


def test_submit_gate_gives_up_when_remainder_below_one_lot():
    """部分覆盖后剩余 50 股（不足一手）→ 放弃并留决策事件，不报单、不全量重放。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    _external_trade(db, qty=250, tag="belowlot")
    order = _buy_order(300)
    engine._submit_one_order(db, port, order, "1d")
    db.close()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert _submitted_rows(factory) == []
    events = [e for e in engine._recorder.drain()
              if e.gate == "external_covered" and e.action == "block"]
    assert events and "不足一手" in (events[0].message or "")


# ------------------------------------------------- B：按组合+代码+交易日匹配

def test_cover_matches_across_strategies_in_shared_pool():
    """多策略共池：人工成交记到策略 2，策略 1 的同逻辑单仍被拦住（并留痕）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    # 归属策略 2（与信号策略 1 不同）——旧实现按 strategy_id 过滤会漏掉
    _external_trade(db, qty=300, strategy_id=2, tag="other")
    engine._submit_one_order(db, port, _buy_order(300), "1d")
    db.close()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert _submitted_rows(factory) == []
    assert engine._external_cover_mismatch_noted      # 归属错配已留痕


def test_cover_ignores_other_portfolio():
    """不同组合的人工成交不算覆盖（分账口径保持不动）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    db = factory()
    _external_trade(db, qty=300, portfolio_id=9, strategy_id=1, tag="otherpf")
    engine._submit_one_order(db, port, _buy_order(300), "1d")
    db.close()

    assert [r.quantity for r in _submitted_rows(factory)] == [300]


# --------------------------------------------------------- D：查询异常 fail-closed

def test_cover_query_failure_returns_none_and_persists_event():
    """查询抛异常 → 返回 None（覆盖未知），并落 external_cover_query_failed 事件。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    risks = []
    engine._emit = lambda kind, payload: risks.append((kind, payload))

    class _BrokenDb:
        def query(self, *a, **k):
            raise RuntimeError("db down")

    cover = engine._external_trade_cover(
        _BrokenDb(), 1, 1, STOCK, "buy", DAY)
    assert cover is None
    assert any(p.get("rule") == "external_cover_query_failed" for _k, p in risks)


def test_submit_gate_blocks_when_cover_unknown():
    """覆盖未知（None）→ 本单不报（fail-closed），不再 fail-open 放行。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _engine(factory, port, disp)
    engine._external_trade_cover = lambda *a, **k: None
    db = factory()
    engine._submit_one_order(db, port, _buy_order(300), "1d")
    db.close()

    assert not any(r.url.path == "/order" for r in rec.requests)
    assert _submitted_rows(factory) == []


# ------------------------------------------------- 重启恢复三处口径一致（A）

def test_recover_cancels_deferred_row_fully_covered(monkeypatch):
    """重启恢复：已全量覆盖的 deferred 行置 canceled，不再进内存队列。"""
    factory, _ = _db_factory()
    engine, _ = _breaker_engine(factory)
    _fix_today(monkeypatch, engine)
    db = factory()
    _add_deferred_row(db, STOCK, datetime(2026, 8, 25, 0, 0), qty=300)
    _external_trade(db, qty=300, side="sell", tag="rcv-full")
    db.commit()
    engine.recover(db)
    db.close()

    db = factory()
    row = db.query(LiveOrder).filter(LiveOrder.order_type != "external").one()
    db.close()
    assert row.status == "canceled"
    assert "external_covered" in (row.error_message or "")
    assert engine._signal_bar_deferred == []


def test_recover_shrinks_deferred_row_partially_covered(monkeypatch):
    """重启恢复：部分覆盖只恢复剩余量（600 中已成交 200 → 恢复 400）。"""
    factory, _ = _db_factory()
    engine, _ = _breaker_engine(factory)
    _fix_today(monkeypatch, engine)
    db = factory()
    _add_deferred_row(db, STOCK, datetime(2026, 8, 25, 0, 0), qty=600)
    _external_trade(db, qty=200, side="sell", tag="rcv-partial")
    db.commit()
    engine.recover(db)
    db.close()

    assert len(engine._signal_bar_deferred) == 1
    assert engine._signal_bar_deferred[0].quantity == 400
    db = factory()
    row = db.query(LiveOrder).filter(LiveOrder.order_type != "external").one()
    db.close()
    assert row.status == "deferred"
    assert row.quantity == 400


# ------------------------------------------ C：已 submitted 的单收到外部覆盖

def _submitted_row(db, *, qty=300, filled=0, ref="P-REF-1", side="buy",
                   status=None):
    lo = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=STOCK, trade_type=side, order_type="limit",
        price=Decimal("9.0"), quantity=qty, filled_quantity=filled,
        status=status or ("partial" if filled else "submitted"),
        signal_name="open_sig", signal_type="OPEN",
        bar_time=datetime(2026, 8, 25, 9, 31), order_ref=ref,
        bridge_order_id="p" * 32,
    )
    db.add(lo)
    db.commit()
    return lo


def _engine_with_cancel(factory, port, rec, ok=True):
    disp, _ = _make_dispatcher(rec)
    disp.supports_cancel = True
    disp.cancel_calls = []
    def _cancel(ref, code):
        disp.cancel_calls.append((ref, code))
        return ok
    disp.cancel_order = _cancel
    return _engine(factory, port, disp), disp


def test_submitted_untraded_covered_order_is_canceled():
    """未成交 + 可撤 + 已覆盖 → 撤单并留痕（action=cancel）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    engine, disp = _engine_with_cancel(factory, port, rec, ok=True)
    db = factory()
    _submitted_row(db, qty=300, filled=0, ref="P-REF-9")
    _external_trade(db, qty=300, tag="c-cancel")
    n = engine._handle_submitted_external_cover(db)
    db.close()

    assert n == 1
    assert disp.cancel_calls == [("P-REF-9", STOCK)]
    db = factory()
    row = db.query(LiveOrder).filter(LiveOrder.order_ref == "P-REF-9").one()
    db.close()
    assert row.status == "canceled"
    assert "external_covered" in (row.error_message or "")
    events = [e for e in engine._recorder.drain()
              if e.gate == "external_covered" and e.action == "cancel"]
    assert events


def test_submitted_partially_filled_covered_order_marks_manual_intervention():
    """已有成交（partial）→ 不撤单，记 manual_intervention，不静默。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    engine, disp = _engine_with_cancel(factory, port, rec, ok=True)
    db = factory()
    _submitted_row(db, qty=300, filled=100, ref="P-REF-FILLED")
    _external_trade(db, qty=300, tag="c-filled")
    n = engine._handle_submitted_external_cover(db)
    db.close()

    assert n == 0
    assert disp.cancel_calls == []
    db = factory()
    row = db.query(LiveOrder).filter(LiveOrder.order_ref == "P-REF-FILLED").one()
    db.close()
    assert row.status == "partial"          # 不动在途单
    events = [e for e in engine._recorder.drain()
              if e.gate == "manual_intervention" and e.action == "notice"]
    assert events and "纳入对账" in (events[0].message or "")


def test_submitted_covered_without_ref_marks_manual_intervention():
    """无 order_ref（不可撤）→ 只记 manual_intervention。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    engine, disp = _engine_with_cancel(factory, port, rec, ok=True)
    db = factory()
    _submitted_row(db, qty=300, filled=0, ref=None)
    _external_trade(db, qty=300, tag="c-noref")
    n = engine._handle_submitted_external_cover(db)
    db.close()

    assert n == 0
    assert disp.cancel_calls == []
    events = [e for e in engine._recorder.drain()
              if e.gate == "manual_intervention"]
    assert events and "无 order_ref" in (events[0].message or "")


def test_deals_callback_reconciles_submitted_cover_end_to_end():
    """成交补记回调（record_external_deals）→ 已发出且被人工覆盖的单被撤销。"""
    from core.tests.unit.test_live_engine import _mock_orders_deals
    from core.engine.position import Position  # noqa: F401  (归属解析需要组合策略)

    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    _mock_orders_deals(rec, orders=[], deals=[{
        "order_ref": "ext-manual-1", "trade_id": "T-M-1",
        "instrument": "600000", "exchange": "SH",
        "direction": 48, "offset_flag": 48, "side": "BUY",
        "price": 9.0, "volume": 300, "amount": 2700.0, "commission": 5.0,
        "trade_time": "093100", "trade_date": "20260825",
    }])
    engine, disp = _engine_with_cancel(factory, port, rec, ok=True)
    db = factory()
    _submitted_row(db, qty=300, filled=0, ref="P-REF-E2E")
    db.close()

    engine._poll_deals()

    db = factory()
    row = db.query(LiveOrder).filter(LiveOrder.order_ref == "P-REF-E2E").one()
    db.close()
    assert row.status == "canceled"
    assert disp.cancel_calls == [("P-REF-E2E", STOCK)]


# --------------------- 端到端：竞价确认失败的 deferred 不会再被放行两次

def test_confirmed_fail_requeued_order_not_released_twice(monkeypatch):
    """竞价确认失败回队 + 人工已成交 → 09:30 开盘档与首根 1m bar 都不得二次放行。

    端到端：真实提交链 + 真实可用资金（不 stub `_buy_available_cash`），只把
    「当日开盘价」注入为已知值（行情源在测试里不可达）。
    """
    from core.engine.event import BarEvent

    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    engine = _calendar_engine(factory, port, disp, [SIGNAL_DAY, DAY], STOCK)
    engine._engine_key = "tdx"
    engine._day_open_price = lambda code: Decimal("9.0")
    engine._refresh_release_price = lambda order: "open"
    monkeypatch.setattr("core.engine.live_engine.now_shanghai",
                        lambda: datetime(2026, 8, 25, 9, 31))
    assert engine._buy_available_cash(port) >= Decimal("6000")   # 资金充足

    # 1) 集合竞价确认失败 → 回 deferred（带重试次数，deferred 重试语义）
    order = _buy_order(600)
    order.bar_time = datetime(2026, 8, 24, 15, 0)
    order.quantity = 600
    order._submit_reason = "confirm_failed: no bridge order_ref"
    engine._signal_bar_deferred.append(order)
    # 2) 人工在客户端「全部发送」已成交并补记为外部成交
    db = factory()
    _external_trade(db, when=datetime(2026, 8, 25, 9, 16), qty=600, tag="auction")
    db.close()

    # 3) 09:30 开盘档：不得二次放行
    engine._maybe_daily_open_release(datetime(2026, 8, 25, 9, 31))
    assert not any(r.url.path == "/order" for r in rec.requests)
    assert order in engine._signal_bar_deferred

    # 4) 首根 1m bar 兜底：同样不得二次放行
    engine._release_signal_bar_deferred(
        port, BarEvent(bar_time=datetime(2026, 8, 25, 9, 31), period="1m"))
    assert not any(r.url.path == "/order" for r in rec.requests)
    # 只可能有 deferred 行，绝无 submitted/partial（真实报单）
    rows = _submitted_rows(factory)
    assert [r for r in rows if r.status in ("submitted", "partial")] == []
    assert all(not r.order_ref for r in rows)
    blocks = [e for e in engine._recorder.drain()
              if e.gate == "external_covered" and e.action == "block"]
    if not blocks:      # 放行路径已把事件 drain 落库
        from core.models import LiveDecisionEvent
        db = factory()
        blocks = db.query(LiveDecisionEvent).filter_by(
            gate="external_covered", action="block").all()
        db.close()
    assert blocks and "已覆盖" in (blocks[0].message or "")
