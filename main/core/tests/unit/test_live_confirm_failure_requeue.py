"""下单确认失败 = 下单未成功：回 deferred 重试，超上限才判废（2026-12-01）。

事故：002011/002130/002422/601100 被 `order match timeout: no bridge order_ref
within 18` 判 rejected，300019 明确「可视区未见基线之后新出现的本次委托行」，
meta 记录「窗口无法置顶或发送按钮被遮挡」。旧实现 expire 后直接判 rejected，
只给一次「未认领补报」；本组用例锁定新口径：

- 确认失败 → 回 deferred（不判终态），带原因/次数/可恢复性落事件；
- 次数上限用尽 → 才判废并告警；
- 窗口被遮挡 = 可自动恢复，窗口内未见行 = 需人工（写进事件）；
- 回队后当日 due 成立（可被盘前/开盘档放行，恢复后重试成功）；
- 出窗口 → 判废并写明原因，不静默。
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
from core.models import Base, LiveOrder

NOW = datetime(2026, 12, 1, 10, 0)          # 交易日盘中（窗口内）
OCCLUDED = ("order match timeout: no bridge order_ref within 18; "
            "目标窗口无法置顶或『发送』按钮被其它窗口遮挡（置顶重试 3 次仍失败），"
            "放弃点击（避免误点）")
INVISIBLE = ("order match timeout: no bridge order_ref within 18; "
             "可视区未见基线之后新出现的本次委托行")


def _db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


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


def _row(db, *, message=OCCLUDED, status="rejected", qty=1500,
         price="12.51", code="300019.SZ", side="buy"):
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, trade_type=side, order_type="limit",
        price=Decimal(price), quantity=qty, filled_quantity=0,
        status=status, signal_type="OPEN", signal_name="sig",
        bar_time=datetime(2026, 12, 1, 9, 32), created_at=datetime.now(),
        error_message=message)
    db.add(row)
    db.commit()
    return row


def _engine(factory, *, period="1d", limit=1):
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1)
    eng._engine_key = "tdx"
    eng.execution_mode = "auto"
    eng.portfolios = [_Port(period)]
    eng._book_lock = threading.Lock()
    # _pending_orders 是穿透 OrderStateMachine 的 property，桩必须给底层对象
    eng._order_machine = SimpleNamespace(pending_orders={})
    eng._pending_orders = {}
    eng._signal_bar_deferred = []
    eng._unclaimed_retries = {}
    eng._unclaimed_retried = set()
    eng.events = []
    eng.risks = []
    eng._dispatcher = SimpleNamespace(query_orders=lambda: [])
    eng._unclaimed_retry_max = lambda: limit
    eng._adopt_late_broker_order = lambda lo, orders, taken: False
    eng._unclaimed_filled_orphan = lambda lo, orders, claimed: None
    eng._recorder = SimpleNamespace(record=lambda **kw: eng.events.append(kw))
    eng._rec_live = lambda gate, action, portfolio, order, message=None, **kw: (
        eng.events.append({"gate": gate, "action": action, "message": message}))
    eng._drain_decisions = lambda db, p: None
    eng._emit = lambda kind, payload: eng.risks.append((kind, payload))
    eng._db_session_factory = lambda: factory()
    eng._next_trading_day = lambda d: d + timedelta(days=1)
    return eng


def _events(eng, action):
    return [e for e in eng.events
            if e.get("gate") == "order_unconfirmed" and e.get("action") == action]


def test_confirm_failure_requeues_to_deferred(monkeypatch):
    monkeypatch.setattr(le, "now_shanghai", lambda: NOW)
    db = _db()
    eng = _engine(db, period="1m")   # 10:00 只有分钟单还有「下一根 bar」窗口
    row = _row(db)

    assert eng._retry_unclaimed_rejections(db) == 1

    db.refresh(row)
    assert row.status == "deferred"          # 不判终态
    assert "confirm_failed" in (row.error_message or "")
    assert "deferred_retry:n=1" in (row.error_message or "")
    assert len(eng._signal_bar_deferred) == 1
    order = eng._signal_bar_deferred[0]
    assert order.stock_code == "300019.SZ"
    assert int(order.quantity) == 1500
    # 回队后「当日 due」成立：signal_bar_date 的下一交易日 == 今天
    assert eng._next_trading_day(order.signal_bar_date) == NOW.date()
    ev = _events(eng, "requeue")
    assert len(ev) == 1
    assert "确认失败" in ev[0]["message"]
    assert "第 1/1 次" in ev[0]["message"]
    assert "可自动恢复" in ev[0]["message"]   # 窗口遮挡 = 可恢复，不是需人工
    assert eng.risks and eng.risks[-1][1]["action"] == "requeue"
    db.close()


def test_attempt_cap_rejects_with_alarm(monkeypatch):
    monkeypatch.setattr(le, "now_shanghai", lambda: NOW)
    db = _db()
    eng = _engine(db, limit=1)
    row = _row(db)
    # 已用掉 1 次重试 → 本次应判废并告警
    eng._unclaimed_retries[(1, "300019.SZ", "sig", row.bar_time.date())] = 1

    assert eng._retry_unclaimed_rejections(db) == 0
    db.refresh(row)
    assert row.status == "rejected"
    ev = _events(eng, "reject")
    assert len(ev) == 1
    assert "重试次数已用尽" in ev[0]["message"]
    assert eng.risks and eng.risks[-1][1]["action"] == "reject"
    assert eng._signal_bar_deferred == []
    db.close()


def test_window_occluded_reason_is_auto_recoverable():
    level, text = le._unconfirmed_recoverability(OCCLUDED)
    assert level == "auto"
    assert "可自动恢复" in text


def test_invisible_row_reason_needs_manual_action():
    level, text = le._unconfirmed_recoverability(INVISIBLE)
    assert level == "manual"
    assert "需人工" in text


def test_requeue_event_carries_manual_hint_for_invisible_row(monkeypatch):
    monkeypatch.setattr(le, "now_shanghai", lambda: NOW)
    db = _db()
    eng = _engine(db, period="1m")
    _row(db, message=INVISIBLE)

    assert eng._retry_unclaimed_rejections(db) == 1
    ev = _events(eng, "requeue")
    assert "需人工" in ev[0]["message"]
    db.close()


def test_outside_window_rejects_with_reason(monkeypatch):
    monkeypatch.setattr(le, "now_shanghai",
                        lambda: datetime(2026, 12, 1, 15, 30))
    db = _db()
    eng = _engine(db, period="1d")
    row = _row(db)

    assert eng._retry_unclaimed_rejections(db) == 0
    db.refresh(row)
    assert row.status == "rejected"
    ev = _events(eng, "reject")
    assert "已过当日重试窗口" in ev[0]["message"]
    assert eng._signal_bar_deferred == []
    db.close()


def test_daily_strategy_after_open_window_rejects(monkeypatch):
    """日线单过了 09:36 就没有当日放行窗口：判废 + 写明原因，不留幻影 deferred。"""
    monkeypatch.setattr(le, "now_shanghai", lambda: NOW)   # 10:00
    db = _db()
    eng = _engine(db, period="1d")
    row = _row(db)

    assert eng._retry_unclaimed_rejections(db) == 0
    db.refresh(row)
    assert row.status == "rejected"
    ev = _events(eng, "reject")
    assert "日线 09:15–09:36" in ev[0]["message"]
    db.close()


def test_requeued_order_not_picked_up_again(monkeypatch):
    """回队后行状态已是 deferred → 下一轮不再重复回队（状态机收敛）。"""
    monkeypatch.setattr(le, "now_shanghai", lambda: NOW)
    db = _db()
    eng = _engine(db, period="1m")
    row = _row(db)

    assert eng._retry_unclaimed_rejections(db) == 1
    assert eng._retry_unclaimed_rejections(db) == 0
    db.refresh(row)
    assert row.status == "deferred"
    assert len(eng._signal_bar_deferred) == 1
    db.close()


def test_claimed_refs_include_chan_sheet_and_other_sessions():
    """已认领柜台委托号必须跨入口汇总（平台各会话 + 缠论命令单）。

    旧实现只查本会话 LiveOrder.order_ref：别的会话或缠论已绑定的同一张柜台单
    仍会被「迟到认领」再绑一次，虚拟账本重复记一笔成交（卖出=重复减仓）。
    """
    from core.models import ChanOrderSheet

    db = _db()
    eng = _engine(db, period="1m")
    # 平台其它会话已认领的 ref
    other = LiveOrder(
        live_session_id=99, portfolio_strategy_id=2, strategy_id=2,
        stock_code="300019.SZ", trade_type="buy", order_type="limit",
        price=Decimal("12.51"), quantity=1500, filled_quantity=0,
        status="submitted", signal_type="OPEN", signal_name="sig",
        bar_time=datetime(2026, 12, 1, 9, 32), created_at=datetime.now(),
        order_ref="P-OTHER")
    db.add(other)
    # 缠论命令单已认领的 ref（当日 submitted）
    db.add(ChanOrderSheet(
        trade_date=datetime(2026, 12, 1).date(), code="300019",
        signal_name="CHAN_B1", signal_type="OPEN", status="submitted",
        order_ref="C001", engine="tdx_tq"))
    db.commit()

    refs = eng._claimed_broker_refs(db)
    assert {"P-OTHER", "C001"} <= refs

    # 平台自己的未认领单不得再认领这两张柜台单
    lo = SimpleNamespace(
        order_ref=None, stock_code="300019.SZ", quantity=1500, trade_type="buy",
        error_message="order match timeout: no bridge order_ref within 18",
        **{"id": 1},
    )
    orders = [
        {"direction": 48, "instrument": "300019", "exchange": "SZ",
         "volume": 1500, "status": 51, "order_ref": "C001"},
        {"direction": 48, "instrument": "300019", "exchange": "SZ",
         "volume": 1500, "status": 51, "order_ref": "P-OTHER"},
    ]
    assert LiveEngine._adopt_late_broker_order(eng, lo, orders, set(refs)) is False
    assert lo.order_ref is None
    # 对照：同一个柜台单若未被任何入口认领，仍可正常认领（不误杀）
    assert LiveEngine._adopt_late_broker_order(
        eng, lo, orders[:1], set()) is True
    assert lo.order_ref == "C001"
    db.close()
