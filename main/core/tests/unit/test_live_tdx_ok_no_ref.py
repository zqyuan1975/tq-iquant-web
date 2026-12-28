"""2026-12-28 回归：TDX 批量确认回执 ok 但 order_ref 为空（ref=-）。

真机事故（会话 #3，策略 18 外部信号）：
- live_orders id=85 000785.SZ / id=86 000898.SZ 提交后 status=submitted、order_ref=None；
- 日志显示批量确认返回 ``ok ref=-``（该委托行已从「交易信号」窗口消失 = 确已报出）；
- 180s 后 expire 判 ``order match timeout:`` rejected → unclaimed-retry 回 deferred；
- 柜台 13:32:09 已成交（258153/258165），成交回报因无平台单绑定 ref 被补记成
  id=87/88 filled 补记行 → 同一笔买入出现「deferred 孤儿 + filled 补记」两行，
  且 deferred 单后续放行会重复买入。

覆盖三种结局：
1. 回执 ok ref=- 且后来成交 → 成交回报认领回原行（filled，无 ext 补记行）；
2. 回执 ok ref=- 且后来撤单/废单（零成交）→ 收盘委托认领回原行 → canceled/rejected；
3. 回执 ok ref=- 且始终无回报 → 保持 submitted + 待人工核对标记，绝不判废/重排。
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.live.order_machine import (
    OrderStateMachine,
    _SENT_UNCLAIMED_GRACE_MARKER,
    _SENT_UNCLAIMED_MARKER,
    _SENT_UNCLAIMED_TAG,
)
from core.engine.live_engine import LiveEngine
from core.models import Base, ChanOrderSheet, LiveOrder, LiveTrade  # noqa: F401


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


class _Dispatcher:
    """最小通道桩：批量结果 + 委托表查询 + 待发送行复核。"""

    supports_remark = False
    supports_cancel = True

    def __init__(self, batch_result=None, orders=None, row_state=None):
        self._batch_result = batch_result
        self._orders = orders if orders is not None else []
        self._row_state = row_state

    def pop_batch_result(self, key):
        rec, self._batch_result = self._batch_result, None
        return rec

    def query_orders(self, order_id=None):
        return list(self._orders)

    def query_deals(self, order_id=None):
        return []

    def pending_row_state(self, live_order):
        return self._row_state


def _row(db, *, status="submitted", age_seconds=200, code="000785.SZ",
         side="buy", qty=100, error=None, order_ref=None,
         bridge_oid="key-000785"):
    created = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=age_seconds)
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=18,
        stock_code=code, trade_type=side, order_type="limit",
        price=Decimal("1.61"), quantity=qty, filled_quantity=0,
        status=status, order_ref=order_ref, bridge_order_id=bridge_oid,
        signal_name="BUY", signal_type="OPEN",
        bar_time=datetime(2026, 12, 28, 13, 31, 54),
        created_at=created, error_message=error,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _machine(disp, *, session_id=1, portfolios=None):
    ctx = SimpleNamespace(session_id=session_id, dispatcher=disp,
                          portfolios=portfolios or [])
    events = []
    machine = OrderStateMachine(ctx, lambda kind, payload: events.append(
        (kind, payload)))
    return machine, events


def _batch_engine(factory, disp, live_order_id, events, requeues):
    eng = object.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1, portfolios=[], dispatcher=disp)
    eng._engine_key = "tdx"
    eng._dispatcher = disp
    eng._db_session_factory = factory
    eng._batch_confirm_watch = {
        "key-000785": {
            "live_order_id": live_order_id,
            "portfolio_id": 1,
            "strategy_id": 18,
            "ts": 0.0,
        },
    }
    eng._emit = lambda kind, payload: events.append((kind, payload))
    eng._requeue_rejected_order = (
        lambda *a, **k: requeues.append(a) or True)
    return eng


# ---------------------------------------------------------------------------
# 1) 回执 ok + ref 为空 → 转「已报出待认领」，不重排、不判废
# ---------------------------------------------------------------------------
def test_batch_ok_without_ref_marks_sent_unclaimed_not_requeued():
    factory = _db_factory()
    db = factory()
    row = _row(db)
    row_id = row.id
    db.close()

    events, requeues = [], []
    disp = _Dispatcher(batch_result={
        "ok": True, "ref": "", "clicks": 1, "mode": "row",
        "detail": "已点击『发送』，该委托行已消失/已发送"})
    eng = _batch_engine(factory, disp, row_id, events, requeues)
    eng._consume_tdx_batch_confirm_results()

    assert eng._batch_confirm_watch == {}
    assert requeues == [], "回执 ok 的单不得回 deferred（会重复买入）"
    db = factory()
    lo = db.query(LiveOrder).filter(LiveOrder.id == row_id).one()
    assert lo.status == "submitted"
    assert lo.order_ref is None
    assert str(lo.error_message or "").startswith(_SENT_UNCLAIMED_MARKER)
    db.close()
    risks = [p for k, p in events if k == "risk"]
    assert any(p.get("rule") == "tdx_batch_ok_unclaimed" for p in risks)


# ---------------------------------------------------------------------------
# 2) 始终无回报 → 保持 submitted（不 rejected），过 grace 只告警一次
# ---------------------------------------------------------------------------
def test_expire_keeps_sent_unclaimed_pending_and_alerts_once():
    factory = _db_factory()
    db = factory()
    row = _row(db, age_seconds=200, error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    machine, events = _machine(_Dispatcher(orders=[]))

    machine.expire_stale_orders(db, [row])
    db.commit()
    assert row.status == "submitted", "回执 ok 的单不得判 rejected"
    assert "order match timeout" not in str(row.error_message or "")
    assert str(row.error_message or "").startswith(_SENT_UNCLAIMED_MARKER)
    assert events == []
    db.close()

    # 超过 grace：一次性打 grace 标记 + risk 告警（人工核对），仍不判废
    factory = _db_factory()
    db = factory()
    row = _row(db, age_seconds=700, error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    machine, events = _machine(_Dispatcher(orders=[]))
    machine.expire_stale_orders(db, [row])
    db.commit()
    assert row.status == "submitted"
    assert str(row.error_message or "").startswith(_SENT_UNCLAIMED_GRACE_MARKER)
    risks = [p for k, p in events if k == "risk"]
    assert len(risks) == 1
    assert risks[0]["rule"] == "sent_unclaimed_manual_review"

    machine.expire_stale_orders(db, [row])
    db.commit()
    assert len([p for k, p in events if k == "risk"]) == 1, "grace 告警只发一次"
    db.close()


# ---------------------------------------------------------------------------
# 3) 后来成交 → 认领回原行 filled，不再补记 ext 行（台账只有一行）
# ---------------------------------------------------------------------------
def test_deal_claim_backfills_original_row_without_external_duplicate():
    factory = _db_factory()
    db = factory()
    row = _row(db, error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    row_id = row.id
    machine, _events = _machine(_Dispatcher())

    deals = [{
        "order_ref": "258153", "remark": "", "symbol": "000785.SZ",
        "side": "buy", "volume": 100, "price": 1.61, "amount": 161.0,
        "commission": 0, "stamp_duty": 0,
        "trade_date": "20261228", "trade_time": "133209",
    }]
    recorded = machine.record_external_deals(db, deals)
    db.commit()

    assert recorded == 0, "认领成功的成交不得再补记为外部成交"
    rows = db.query(LiveOrder).all()
    assert len(rows) == 1, "同一笔业务委托只允许一行台账"
    lo = rows[0]
    assert lo.id == row_id
    assert lo.order_ref == "258153"
    assert lo.status == "filled"
    assert int(lo.filled_quantity or 0) == 100
    trade = db.query(LiveTrade).one()
    assert trade.live_order_id == row_id
    db.close()


def test_deal_claim_skips_ambiguous_or_oversized_deals():
    """多候选/超量/方向不符 → 不认领（宁可不绑），也不误补记成平台单。"""
    factory = _db_factory()
    db = factory()
    row = _row(db, error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    machine, _events = _machine(_Dispatcher())

    # 方向不符（sell）+ 超量（200 > 100 委托量）都不认领
    deals = [
        {"order_ref": "258153", "symbol": "000785.SZ", "side": "sell",
         "volume": 100, "price": 1.61, "amount": 161.0,
         "trade_date": "20261228", "trade_time": "133209"},
        {"order_ref": "258154", "symbol": "000785.SZ", "side": "buy",
         "volume": 200, "price": 1.61, "amount": 322.0,
         "trade_date": "20261228", "trade_time": "133209"},
    ]
    bound = machine.claim_sent_unclaimed_deals(db, deals, set())
    db.commit()

    assert bound == set()
    db.refresh(row)
    assert row.order_ref is None
    assert row.status == "submitted"
    db.close()


# ---------------------------------------------------------------------------
# 4) 后来撤单（零成交）→ 柜台委托认领回原行 → 终态同步 canceled
# ---------------------------------------------------------------------------
def test_terminal_adopt_then_sync_canceled():
    factory = _db_factory()
    db = factory()
    row = _row(db, error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    eng = object.__new__(LiveEngine)

    canceled = {
        "source": "BRIDGE", "order_ref": "258153", "remark": "",
        "instrument": "000785", "exchange": "SZ", "direction": 48,
        "volume": 100, "traded_volume": 0, "status": 54,
        "insert_fabricated": True,
    }
    assert eng._adopt_late_broker_order(
        row, [canceled], set(), include_terminal=True) is True
    assert row.order_ref == "258153"
    assert row.error_message is None, "认领后应撤掉 sent_unclaimed 标记"

    machine, _events = _machine(_Dispatcher())
    row.status = "submitted"
    machine.sync_terminal_order_status(db, [row], [canceled], [])
    db.commit()
    assert row.status == "canceled"
    db.close()


def test_terminal_adopt_rejects_filled_or_stale_candidates():
    """有成交的撤单交成交回填（不在这里认领）；插入时间早于本单不认领。"""
    factory = _db_factory()
    db = factory()
    row = _row(db, error=_SENT_UNCLAIMED_MARKER + "x")
    eng = object.__new__(LiveEngine)
    partial_cancel = {
        "source": "BRIDGE", "order_ref": "258153", "instrument": "000785",
        "exchange": "SZ", "direction": 48, "volume": 100,
        "traded_volume": 100, "status": 53, "insert_fabricated": True,
    }
    assert eng._adopt_late_broker_order(
        row, [partial_cancel], set(), include_terminal=True) is False
    assert row.order_ref is None

    local = row.created_at + timedelta(hours=8)  # created_at 是 UTC
    stale = {
        "source": "BRIDGE", "order_ref": "258199", "instrument": "000785",
        "exchange": "SZ", "direction": 48, "volume": 100,
        "traded_volume": 0, "status": 54, "insert_fabricated": False,
        "insert_date": (local - timedelta(hours=2)).strftime("%Y%m%d"),
        "insert_time": (local - timedelta(hours=2)).strftime("%H%M%S"),
    }
    assert eng._adopt_late_broker_order(
        row, [stale], set(), include_terminal=True) is False
    db.close()


# ---------------------------------------------------------------------------
# 5) 180s 复核即便读到「行仍待发送」也不得把 sent_unclaimed 单回 deferred
# ---------------------------------------------------------------------------
def test_recheck_never_requeues_sent_unclaimed_row():
    factory = _db_factory()
    db = factory()
    row = _row(db, age_seconds=200,
               error=_SENT_UNCLAIMED_MARKER + "批量确认回执 ok")
    disp = _Dispatcher(orders=[], row_state="pending")
    eng = object.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1, portfolios=[], dispatcher=disp)
    eng._dispatcher = disp
    requeues = []
    eng._requeue_rejected_order = lambda *a, **k: requeues.append(a) or True

    eng._recheck_unconfirmed_pending_rows(db, [row])
    db.commit()

    assert requeues == [], "确已报出的单不得按「行仍待发送」回 deferred"
    assert row.status == "submitted"
    assert _SENT_UNCLAIMED_TAG in str(row.error_message or "")
    db.close()
