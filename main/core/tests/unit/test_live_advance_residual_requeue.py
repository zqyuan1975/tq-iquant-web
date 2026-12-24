"""P1-1（2026-12-24）：提前信号残量次日续做（默认关闭）。

口径：
- 关闭（默认）＝改前行为：提前轮委托当日被撤成 canceled 后**当日作废**，
  不建行、不改状态、不发事件（逐字段一致）；
- 开启＝只对「提前轮次提交的委托」（`_advance_close_order_ids` 登记）的
  **剩余量**（quantity − filled_quantity）走 `_requeue_rejected_order` 同一路径
  回 deferred，次一交易日 09:15 集合竞价放行一次；每单最多一次；
- 已 requote 追价重下的同一残量不续做（同一笔量不得下两次单）；
- 分钟级/常规日线委托（未登记）不受影响。
"""
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine import live_engine as le
from core.engine.live_engine import LiveEngine
from core.engine.live.order_status import order_status_note
from core.models import Base, LiveOrder

NOW = datetime(2026, 12, 24, 15, 5)


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


class _Ctx:
    def __init__(self, period="1d"):
        self.period = period
        self.positions = {}


class _Port:
    portfolio_id = 1

    def __init__(self, period="1d"):
        self._ctx = _Ctx(period)

    def find_strategy(self, sid):  # noqa: ARG002
        return self._ctx


def _row(db, *, status="canceled", qty=1000, filled=0, code="600000.SH",
         side="buy", message="close sweep: unfilled remainder canceled"):
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, trade_type=side, order_type="limit",
        price=Decimal("10.50"), quantity=qty, filled_quantity=filled,
        status=status, signal_type="OPEN", signal_name="adv_sig",
        bar_time=datetime(2026, 12, 24, 15, 0), created_at=datetime.now(),
        error_message=message)
    db.add(row)
    db.commit()
    return row


def _engine(factory, *, enabled=True):
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(
        session_id=1, portfolios=[_Port("1d")],
        db_session_factory=factory)
    eng._engine_key = "tdx"
    eng.execution_mode = "auto"
    eng._book_lock = threading.RLock()
    eng._order_machine = SimpleNamespace(pending_orders={})
    eng._signal_bar_deferred = []
    eng._requote_fired = set()
    eng._advance_close_order_ids = set()
    eng._advance_residual_done = set()
    eng.events = []
    eng.order_events = []
    eng.risks = []
    eng._recorder = SimpleNamespace(record=lambda **kw: eng.events.append(kw))
    eng._rec_live = lambda gate, action, portfolio, order, message=None, **kw: (
        eng.events.append({"gate": gate, "action": action, "message": message}))
    eng._emit = lambda kind, payload: eng.order_events.append((kind, payload))
    eng._emit_risk_safe = lambda payload, persist=False: eng.risks.append(payload)
    eng._advance_residual_requeue_enabled = lambda: enabled

    def _persist_stub(db, order, status="submitted"):
        # 与 OrderStateMachine.persist_order_submitted 同字段的轻量替身（本组用例
        # 只关心「残量行」的数量/状态/标记，不测落库字段映射）。
        row = LiveOrder(
            live_session_id=1, portfolio_strategy_id=order.portfolio_id,
            strategy_id=order.strategy_id, stock_code=order.stock_code,
            trade_type=order.trade_type.value, order_type="limit",
            price=order.price, quantity=order.quantity, filled_quantity=0,
            status=status, signal_name=order.signal_name or None,
            signal_type=(order.signal_type.value
                         if order.signal_type else None),
            bar_time=order.bar_time)
        db.add(row)
        db.flush()
        return row

    eng._persist_order_submitted = _persist_stub
    return eng


def test_disabled_switch_is_byte_identical_to_before():
    """关闭时：原 canceled 行不动、不建新行、不回队、不发事件。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory, enabled=False)
    row = _row(db, qty=1000, filled=400)
    eng._advance_close_order_ids.add(int(row.id))
    before_msg = row.error_message

    assert eng._maybe_requeue_advance_residuals([row], source="close_sweep") == 0

    db.expire_all()
    again = db.get(LiveOrder, row.id)
    assert again.status == "canceled"
    assert again.error_message == before_msg
    assert db.query(LiveOrder).count() == 1       # 没有残量行
    assert eng._signal_bar_deferred == []         # 不回队
    assert eng.events == [] and eng.risks == []   # 零事件
    db.close()


def test_enabled_requeues_remainder_to_next_auction():
    """开启时：残量 → 新 deferred 行（只含剩余量）+ 回队 + 标记原行 + 事件。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory)
    row = _row(db, qty=1000, filled=400)
    eng._advance_close_order_ids.add(int(row.id))

    assert eng._maybe_requeue_advance_residuals(
        [row], source="close_sweep", db=db) == 1

    db.expire_all()
    rows = db.query(LiveOrder).order_by(LiveOrder.id).all()
    assert len(rows) == 2
    original, residual = rows
    # 原 canceled 行保留成交足迹（live_trades 仍指向它），只补续做结果说明
    assert original.status == "canceled"
    assert original.quantity == 1000
    assert "advance_residual_requeue:" in (original.error_message or "")
    assert "残量 600 股" in (original.error_message or "")
    # 残量行：只含剩余量、deferred、带重排次数标记
    assert residual.status == "deferred"
    assert int(residual.quantity) == 600
    assert int(residual.filled_quantity or 0) == 0
    assert "deferred_retry:n=1" in (residual.error_message or "")
    # 回队：signal_bar_date 对齐信号日 → 次一交易日 09:15 集合竞价放行
    assert len(eng._signal_bar_deferred) == 1
    queued = eng._signal_bar_deferred[0]
    assert queued.stock_code == "600000.SH"
    assert int(queued.quantity) == 600
    assert queued.signal_bar_date == datetime(2026, 12, 24).date()
    # 观测：requeue 决策事件 + risk 事件各一条
    gates = [e for e in eng.events if e.get("gate") == "advance_close_residual"]
    assert len(gates) == 1 and gates[0]["action"] == "requeue"
    assert len(eng.risks) == 1
    assert eng.risks[0]["rule"] == "advance_close_residual_requeue"
    # 页面状态说明（灰角标，不是错误）
    note = order_status_note(residual)
    assert note and note["code"] == "advance_residual_next_auction"
    assert "09:15" in note["text"]
    db.close()


def test_at_most_once():
    """同一原单只续做一次（进程内去重 + 原行标记重启兜底）。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory)
    row = _row(db, qty=1000)
    eng._advance_close_order_ids.add(int(row.id))

    assert eng._maybe_requeue_advance_residuals([row], source="close_sweep",
                                                db=db) == 1
    assert eng._maybe_requeue_advance_residuals([row], source="close_sweep",
                                                db=db) == 0
    db.expire_all()
    rows = db.query(LiveOrder).all()
    assert len(rows) == 2
    assert sum(1 for r in rows if r.status == "deferred") == 1
    row_id = int(row.id)
    db.close()

    # 模拟重启：进程内去重清零，但原行标记仍在 → 仍不重复续做
    eng2 = _engine(factory)
    eng2._advance_close_order_ids.add(row_id)
    assert eng2._maybe_requeue_advance_residuals(None, source="close_sweep") == 0
    db2 = factory()
    assert db2.query(LiveOrder).count() == 2
    db2.close()


def test_non_advance_rows_untouched():
    """分钟级/常规日线撤单不在登记表 → 不续做（既有语义不变）。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory)
    minute_row = _row(db, code="000001.SZ", qty=500)
    # 登记表为空（没有提前轮委托）
    assert eng._maybe_requeue_advance_residuals([minute_row], source="close_sweep") == 0
    db.expire_all()
    assert db.query(LiveOrder).count() == 1
    assert db.get(LiveOrder, minute_row.id).status == "canceled"
    db.close()


def test_requoted_or_fully_filled_rows_skipped():
    """已 requote 追价重下 / 无残量的单不续做。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory)
    requoted = _row(db, code="600001.SH", qty=800)
    filled = _row(db, code="600002.SH", qty=600, filled=600)
    eng._advance_close_order_ids.update({int(requoted.id), int(filled.id)})
    eng._requote_fired.add(("order", requoted.id))

    assert eng._maybe_requeue_advance_residuals(
        [requoted, filled], source="close_sweep") == 0
    db.expire_all()
    assert db.query(LiveOrder).count() == 2
    assert eng._signal_bar_deferred == []
    db.close()


def test_non_canceled_rows_skipped():
    """仍在途/已成交的单不抢量（只在已撤终态续做）。"""
    factory = _db_factory()
    db = factory()
    eng = _engine(factory)
    live = _row(db, code="600003.SH", qty=700, status="partial", filled=200)
    eng._advance_close_order_ids.add(int(live.id))
    assert eng._maybe_requeue_advance_residuals([live], source="timeout_cancel") == 0
    db.expire_all()
    assert db.query(LiveOrder).count() == 1
    assert db.get(LiveOrder, live.id).status == "partial"
    db.close()
