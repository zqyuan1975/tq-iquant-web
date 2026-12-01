"""开盘竞价未成交补报（2026-12-01）。

事故：前一交易日收盘 18 只信号（策略上限 10 只持仓），次日 09:15 集合竞价放行
10 笔，全部未成交；09:20 后既没回 deferred 队列（放行只认队列内单），也没有
「按名额补齐」逻辑 → 当日空仓。

覆盖：废单/撤单回队重报、次数上限、最小间隔、价格偏离上限、名额已满不再补、
窗口外不补、盘前窗口以外的单不补、当日已成交不补、待人工核对/未认领标记不补、
提交被闸门拦住也落事件（且消耗一次补报次数，避免无限重试）。
"""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine import live_engine as le
from core.engine.live_engine import LiveEngine
from core.models import Base, LiveOrder, LiveTrade

TODAY = datetime(2026, 12, 1, 9, 40)          # 补报窗口内
CREATED_UTC = datetime(2026, 12, 1, 1, 15)    # 本地 09:15 创建的盘前委托


class _Cal:
    def __init__(self, trading=True):
        self.trading = trading

    def is_trading_day(self, d):  # noqa: ARG002
        return self.trading


class _Ctx:
    period = "1d"
    positions: dict = {}


class _Port:
    def __init__(self, pid=1):
        self.portfolio_id = pid

    def find_strategy(self, sid):  # noqa: ARG002
        return _Ctx()


def _db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _row(db, *, code="600000.SH", qty=1000, price="10.00",
         status="canceled", created_utc=CREATED_UTC, filled=0,
         trade_type="buy", signal_type="OPEN", error_message=None):
    row = LiveOrder(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, trade_type=trade_type, order_type="limit",
        price=Decimal(price), quantity=qty, filled_quantity=filled,
        status=status, signal_type=signal_type, signal_name="sig",
        bar_time=datetime(2026, 12, 1, 9, 15), created_at=created_utc,
        error_message=error_message)
    db.add(row)
    db.commit()
    return row


def _engine(*, limit=10, held=0, price="10.00", outcome="submitted",
            reason=None):
    """LiveEngine 桩：只替换外部依赖（定价/提交/记账），调度逻辑走真实实现。"""
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1)
    eng.execution_mode = "auto"
    eng._calendar = _Cal()
    eng._replenish_day = None
    eng._replenish_attempts = {}
    eng._replenish_last_at = {}
    eng._replenish_noted = set()
    eng.portfolios = [_Port()]
    eng._slot_limit = lambda p, c: limit
    eng._platform_held_count = lambda c: held
    eng.events = []
    eng.submitted = []

    def _record(**kw):
        eng.events.append(kw)

    eng._recorder = SimpleNamespace(record=_record)

    def _rec_live(gate, action, portfolio, order, message=None, **kw):
        eng.events.append({"gate": gate, "action": action, "message": message})

    eng._rec_live = _rec_live
    eng._drain_decisions = lambda db, p: None

    def _price(order):
        order.price = Decimal(price)
        return "day_open"

    eng._refresh_release_price = _price

    def _submit(db, portfolio, order, period, emit_signal=True):  # noqa: ARG001
        eng.submitted.append(order)
        order._submit_outcome = outcome
        order._submit_reason = reason
        return None

    eng._submit_one_order = _submit
    return eng


def _skips(eng):
    return [e for e in eng.events
            if e.get("gate") == "replenish" and e.get("action") == "skip"]


def test_canceled_unfilled_buy_is_resubmitted():
    db = _db()
    eng = _engine()
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 1
    assert len(eng.submitted) == 1
    order = eng.submitted[0]
    assert order.stock_code == "600000.SH"
    assert int(order.quantity) == 1000
    assert order.price == Decimal("10.00")
    assert getattr(order, "_requote", False) is True  # 同一逻辑单续做
    submit_events = [e for e in eng.events
                     if e.get("gate") == "replenish"
                     and e.get("action") == "submit"]
    assert len(submit_events) == 1
    assert "第 1/2 次" in submit_events[0]["message"]
    assert eng._replenish_attempts[(1, 1, "600000.SH")] == 1
    db.close()


def test_rejected_order_is_also_resubmitted():
    db = _db()
    eng = _engine()
    _row(db, status="rejected")

    assert eng._maybe_replenish_unfilled(db, TODAY) == 1
    assert len(eng.submitted) == 1
    db.close()


def test_attempt_cap_blocks_third_resubmit():
    db = _db()
    eng = _engine()
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 1
    # 同一 tick 内被最小间隔节流（不记账、不提交）
    assert eng._maybe_replenish_unfilled(
        db, TODAY + timedelta(seconds=30)) == 0
    # 5 分钟后允许第 2 次
    assert eng._maybe_replenish_unfilled(
        db, TODAY + timedelta(minutes=5)) == 1
    # 第 3 次超过上限 → 不提交，且落「次数已用尽」事件
    assert eng._maybe_replenish_unfilled(
        db, TODAY + timedelta(minutes=10)) == 0
    assert len(eng.submitted) == 2
    assert any("次数已用尽" in (e.get("message") or "") for e in _skips(eng))
    db.close()


def test_price_deviation_blocks_resubmit():
    db = _db()
    eng = _engine(price="10.50")  # 相对原价 10.00 偏离 5% > 2%
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    assert any("价格偏离" in (e.get("message") or "") for e in _skips(eng))
    db.close()


def test_no_resubmit_when_positions_full():
    db = _db()
    eng = _engine(limit=10, held=10)
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    assert any("名额已满" in (e.get("message") or "") for e in _skips(eng))
    db.close()


def test_gap_limits_resubmit_count():
    """缺口 1（上限 2 − 持仓 1 − 在途 0）→ 只补 1 只，按委托先后顺序。"""
    db = _db()
    eng = _engine(limit=2, held=1)
    _row(db, code="600000.SH")
    _row(db, code="600001.SH")
    _row(db, code="600002.SH")

    assert eng._maybe_replenish_unfilled(db, TODAY) == 1
    assert [o.stock_code for o in eng.submitted] == ["600000.SH"]
    db.close()


def test_outside_window_does_nothing():
    db = _db()
    eng = _engine()
    _row(db)

    assert eng._maybe_replenish_unfilled(db, datetime(2026, 12, 1, 15, 30)) == 0
    assert eng._maybe_replenish_unfilled(db, datetime(2026, 12, 1, 9, 10)) == 0
    assert eng.submitted == []
    assert eng.events == []
    db.close()


def test_non_trading_day_does_nothing():
    db = _db()
    eng = _engine()
    eng._calendar = _Cal(False)
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    db.close()


def test_intraday_orders_are_not_candidates():
    """只补盘前 09:15–09:21 放行的单；盘中信号单撤单不在本机制范围。"""
    db = _db()
    eng = _engine()
    _row(db, created_utc=datetime(2026, 12, 1, 2, 0))  # 本地 10:00

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    db.close()


def test_partially_filled_order_is_not_candidates():
    db = _db()
    eng = _engine()
    _row(db, qty=1000, filled=300)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    db.close()


def test_same_code_bought_today_blocks_resubmit():
    db = _db()
    eng = _engine()
    _row(db)
    db.add(LiveTrade(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="600000.SH", trade_type="buy", price=Decimal("10.00"),
        quantity=500, amount=Decimal("5000.00"), commission=Decimal("0"),
        stamp_duty=Decimal("0"), trade_time=datetime(2026, 12, 1, 9, 31)))
    db.commit()

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    assert any("T+1" in (e.get("message") or "") for e in _skips(eng))
    db.close()


def test_manual_review_and_unclaimed_markers_are_skipped():
    db = _db()
    eng = _engine()
    _row(db, code="600000.SH",
         error_message=le._MANUAL_REVIEW_MARKER + " order 9")
    _row(db, code="600001.SH", status="rejected",
         error_message=eng._UNCLAIMED_REJECT_MARK + " 600001.SH")

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    assert eng.submitted == []
    db.close()


def test_blocked_submit_consumes_attempt_and_records_reason():
    db = _db()
    eng = _engine(outcome="blocked", reason="可用资金不足")
    _row(db)

    assert eng._maybe_replenish_unfilled(db, TODAY) == 0
    block_events = [e for e in eng.events
                    if e.get("gate") == "replenish"
                    and e.get("action") == "block"]
    assert len(block_events) == 1
    assert "可用资金不足" in block_events[0]["message"]
    # 已消耗一次补报次数：不会在同一原因上无限重试
    assert eng._replenish_attempts[(1, 1, "600000.SH")] == 1
    db.close()


def test_skip_event_deduped_per_day_per_reason():
    db = _db()
    eng = _engine(limit=10, held=10)
    _row(db, code="600000.SH")
    _row(db, code="600001.SH")

    eng._maybe_replenish_unfilled(db, TODAY)
    first = len(_skips(eng))
    eng._maybe_replenish_unfilled(db, TODAY + timedelta(minutes=1))
    assert len(_skips(eng)) == first  # 同一「名额已满」原因不重复刷事件
    db.close()
