from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.event import BarEvent
from core.engine.live.signal_monitor import SignalMonitor
from core.models import (
    Base, Formula, FormulaSignal, LiveSession, LiveSignal, PortfolioStrategy,
    StockPool, StockPoolStock, Strategy,
)
from tq_iquant_shared.constants import SignalType


class FakeAlert:
    def __init__(self, ok=True):
        self.ok = ok
        self.items = []

    def send_warn(self, items):
        self.items.extend(items)
        if self.ok:
            return {"ok": True, "ErrorId": "0", "run_id": "7"}
        return {"ok": False, "ErrorId": "9", "Error": "boom", "run_id": ""}

    def send_message(self, msg):
        return {"ok": True}


def _factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine), engine


def _seed(Session):
    db = Session()
    db.add(LiveSession(id=1, name="s", mode="simulation", status="running",
                       engine="tdx", execution_mode="alert"))
    pool = StockPool(code="P", name="p")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ"))
    formula = Formula(id=10, name="momentum", content="C")
    db.add(formula)
    db.flush()
    db.add(FormulaSignal(formula_id=10, signal_name="buy",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=1, name="p", stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.flush()
    st = Strategy(id=1, portfolio_id=1, name="s1", formula_id=10,
                  period="1d", role="master", signal_frequency="1d")
    db.add(st)
    db.commit()
    db.close()


def _ctx():
    st = SimpleNamespace(
        strategy_id=1, period="1d", signal_frequency="1d",
        formula_name="momentum", formula_id=10,
        formula_signals=[{"signal_name": "buy", "signal_type": SignalType.OPEN,
                          "trigger_value": 1}],
        stock_pool={"000001.SZ"},
    )
    return SimpleNamespace(portfolio_id=1, strategies=[st])


def _bar():
    return BarEvent(
        stocks={"000001.SZ": {"close": Decimal("12.34")}},
        bar_time=datetime(2026, 10, 26, 14, 30), period="1d",
    )


def _bar_at(t):
    return BarEvent(
        stocks={"000001.SZ": {"close": Decimal("12.34")}},
        bar_time=t, period="1d",
    )


def test_monitor_persists_and_alerts(monkeypatch):
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    events = []
    mon = SignalMonitor(
        1, Session, alert, lambda t, p: events.append((t, p)),
        "alert", clock=lambda: datetime(2026, 10, 26, 14, 30),
    )
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    mon.evaluate(_ctx(), _bar(), cache,
                 strategies=_ctx().strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "alerted"
    assert row.alert_status == "sent"
    assert row.tdx_run_id == "7"
    assert alert.items[0].bs_flag == "0"
    assert "momentum-buy" == alert.items[0].reason
    assert events[0][0] == "signal"
    db.close()


def test_monitor_level_edge_and_dedup():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    assert db.query(LiveSignal).count() == 1
    db.close()


def test_monitor_marks_failed_alert():
    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(1, Session, FakeAlert(ok=False), lambda t, p: None, "alert")
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "failed"
    assert row.alert_status == "failed"
    assert "boom" in row.alert_error
    db.close()


def test_monitor_failed_alert_rolls_back_last_value():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert(ok=False)
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 14, 30)
    cache1 = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache1,
                 strategies=ctx.strategies, frequency="1d")
    key = (1, "000001.SZ", "buy")
    assert mon._last_value.get(key) is None
    t2 = datetime(2026, 10, 27, 14, 30)
    cache2 = {(1, "000001.SZ", t2): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t2), cache2,
                 strategies=ctx.strategies, frequency="1d")
    assert len(alert.items) == 2
    db = Session()
    assert db.query(LiveSignal).count() == 2
    db.close()


def test_monitor_pool_excluded_holding_allows_reduce_only():
    """S-16（2026-12-24）：持仓被调出池后，减仓类信号仍要预警；加仓类仍按池过滤。"""
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()

    def _ctx_out_of_pool():
        st = SimpleNamespace(
            strategy_id=1, period="1d", signal_frequency="1d",
            formula_name="momentum", formula_id=10,
            formula_signals=[
                {"signal_name": "buy", "signal_type": SignalType.OPEN,
                 "trigger_value": 1},
                {"signal_name": "sell", "signal_type": SignalType.CLOSE,
                 "trigger_value": 1},
            ],
            stock_pool={"000001.SZ"},   # 600000.SH 已被调出池
            positions={"600000.SH": SimpleNamespace(quantity=1000)},
        )
        return SimpleNamespace(portfolio_id=1, strategies=[st])

    bar_time = datetime(2026, 10, 26, 14, 30)
    bar = BarEvent(
        stocks={"600000.SH": {"close": Decimal("20.00")}},
        bar_time=bar_time, period="1d",
    )
    cache = {(1, "600000.SH", bar_time): [
        {"name": "buy", "value": 1}, {"name": "sell", "value": 1}]}
    ctx = _ctx_out_of_pool()
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    mon.evaluate(ctx, bar, cache, strategies=ctx.strategies, frequency="1d")

    db = Session()
    rows = db.query(LiveSignal).all()
    assert [r.signal_name for r in rows] == ["sell"]
    assert all(r.stock_code == "600000.SH" for r in rows)
    assert alert.items[0].bs_flag == "1"   # 减仓/清仓 → 卖方向
    db.close()


def test_monitor_pool_excluded_unheld_still_filtered():
    """池外且无持仓 → 不产生任何预警（哪怕公式给了 CLOSE）。"""
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    st = SimpleNamespace(
        strategy_id=1, period="1d", signal_frequency="1d",
        formula_name="momentum", formula_id=10,
        formula_signals=[{"signal_name": "sell", "signal_type": SignalType.CLOSE,
                          "trigger_value": 1}],
        stock_pool={"000001.SZ"},
        positions={},
    )
    ctx = SimpleNamespace(portfolio_id=1, strategies=[st])
    bar_time = datetime(2026, 10, 26, 14, 30)
    bar = BarEvent(stocks={"600000.SH": {"close": Decimal("20.00")}},
                   bar_time=bar_time, period="1d")
    cache = {(1, "600000.SH", bar_time): [{"name": "sell", "value": 1}]}
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    mon.evaluate(ctx, bar, cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    assert db.query(LiveSignal).count() == 0
    assert alert.items == []
    db.close()


class FakeBlockedAlert(FakeAlert):
    """TQ 收盘保护窗内 P1 推送被闸拒绝（TdxTaskBlocked）的通道。"""

    def send_warn(self, items):
        from core.tq.gate import TdxTaskBlocked
        raise TdxTaskBlocked(
            "TQ 收盘保护窗（14:55–15:10）内暂停实盘辅助 TQ 任务（P1）；15:10 后恢复",
            priority=1, reason="protected_window", window="p0_only",
            next_available_at=datetime(2026, 10, 26, 15, 10))


def test_monitor_marks_blocked_window_not_failed():
    """保护窗内被拒 = 暂缓（blocked_window），绝不落 failed/「发送失败」。"""
    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(1, Session, FakeBlockedAlert(), lambda t, p: None, "alert")
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 15, 5)
    cache = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "blocked_window"
    assert row.alert_status == "blocked_window"
    assert "保护窗" in row.alert_error and "15:10" in row.alert_error
    assert row.alerted_at is None  # 未发出 → 不算推送时间
    db.close()
    assert mon.blocked_pending is True


def test_retry_blocked_pushes_after_window():
    """15:10 后补推：同一行原地变 sent，不新建行、不改 bar_time。"""
    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(1, Session, FakeBlockedAlert(), lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 5))
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 15, 5)
    cache = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    # 窗口结束：换回正常通道补推
    ok = FakeAlert()
    mon._alert = ok
    stats = mon.retry_blocked()
    assert stats == {"pending": 0, "sent": 1, "blocked": 0, "failed": 0}
    assert len(ok.items) == 1 and ok.items[0].stock_code == "000001.SZ"
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "alerted" and row.alert_status == "sent"
    assert row.alert_error is None and row.alerted_at is not None
    db.close()
    assert mon.blocked_pending is False
    # 再补推一次：已无暂缓行
    assert mon.retry_blocked()["pending"] == 0


def test_retry_blocked_stays_pending_when_still_in_window():
    """仍在保护窗（通道仍拒）时保持暂缓，下轮再试，不误判失败。"""
    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(1, Session, FakeBlockedAlert(), lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 7))
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 15, 5)
    cache = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    stats = mon.retry_blocked()
    assert stats["blocked"] == 1 and stats["sent"] == 0
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "blocked_window"
    db.close()
    assert mon.blocked_pending is True


def test_retry_blocked_includes_legacy_failed_rows_same_day():
    """旧版本进程把保护窗拒绝落成 failed：同日仍要能被补推（两版表现一致）。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 26, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="failed", alert_status="failed",
        alert_error="实盘收盘保护窗口（14:55–15:10）内暂停实盘辅助 TQ 任务；15:10 后恢复",
        alerted_at=datetime(2026, 10, 26, 15, 7, 20),
    ))
    db.commit()
    ok = FakeAlert()
    mon = SignalMonitor(1, Session, ok, lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 12))
    stats = mon.retry_blocked()
    assert stats == {"pending": 0, "sent": 1, "blocked": 0, "failed": 0}
    assert len(ok.items) == 1
    db.expire_all()
    row = db.query(LiveSignal).one()
    assert row.status == "alerted" and row.alert_status == "sent"
    assert row.alert_error is None
    db.close()


def test_retry_blocked_ignores_cross_day_blocked_window():
    """跨日的 blocked_window 行不补推（次日重启不会把昨天的暂缓信号再推一遍）。

    暂缓态不写 alerted_at（未发出），所以「限当日」只能按信号 bar 所属交易日
    判定；旧实现只对 legacy failed 限当日，blocked_window 分支没有日期条件，
    进程在保护窗内退出、次日重启会重推过期信号。
    """
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 24, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="blocked_window",
        alert_status="blocked_window",
        alert_error="保护窗暂缓（15:10 后自动补推）：实盘收盘保护窗口",
    ))
    db.commit()
    ok = FakeAlert()
    mon = SignalMonitor(1, Session, ok, lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 12))
    assert mon.retry_blocked()["pending"] == 0
    assert ok.items == []
    db.expire_all()
    assert db.query(LiveSignal).one().status == "blocked_window"
    db.close()


def test_retry_blocked_keeps_same_day_blocked_window():
    """当日（bar_time=今日零点）的暂缓行仍要补推——日期筛选不能把它排除。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 26, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="blocked_window",
        alert_status="blocked_window",
        alert_error="保护窗暂缓（15:10 后自动补推）：实盘收盘保护窗口",
    ))
    db.commit()
    ok = FakeAlert()
    mon = SignalMonitor(1, Session, ok, lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 12))
    assert mon.retry_blocked()["sent"] == 1
    assert len(ok.items) == 1
    db.close()


def test_retry_blocked_retries_transient_failure_until_budget():
    """15:10 后补推遇到瞬时失败：不当天丢弃，按预算重试，成功即转 sent。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 26, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="blocked_window",
        alert_status="blocked_window", alert_error="保护窗暂缓（15:10 后自动补推）",
    ))
    db.commit()
    mon = SignalMonitor(1, Session, FakeAlert(ok=False), lambda t, p: None,
                        "alert", clock=lambda: datetime(2026, 10, 26, 15, 12))
    stats = mon.retry_blocked()
    assert stats == {"pending": 1, "sent": 0, "blocked": 0, "failed": 0}
    assert mon.blocked_pending is True
    db.expire_all()
    row = db.query(LiveSignal).one()
    assert row.status == "failed"
    assert row.alert_status == "retry_pending"
    assert row.alert_retry_count == 1

    mon._alert = FakeAlert(ok=True)
    assert mon.retry_blocked()["sent"] == 1
    db.expire_all()
    assert db.query(LiveSignal).one().alert_status == "sent"
    assert mon.blocked_pending is False
    db.close()


def test_retry_blocked_stops_after_two_failures_with_risk_event():
    """补推连续失败 2 次后停止重试，落 risk 事件留痕（不再无限重试）。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 26, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="blocked_window",
        alert_status="blocked_window", alert_error="保护窗暂缓（15:10 后自动补推）",
    ))
    db.commit()
    events = []
    mon = SignalMonitor(1, Session, FakeAlert(ok=False),
                        lambda t, p: events.append((t, p)), "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 12))
    assert mon.retry_blocked()["pending"] == 1
    stats = mon.retry_blocked()
    assert stats == {"pending": 0, "sent": 0, "blocked": 0, "failed": 1}
    db.expire_all()
    row = db.query(LiveSignal).one()
    assert row.alert_retry_count == SignalMonitor.MAX_ALERT_RETRIES
    assert row.alert_status == "failed"
    assert mon.blocked_pending is False
    assert [p["action"] for t, p in events if t == "risk"] == [
        "alert_retry_exhausted"]
    # 用尽后不再被扫出：不会无限重试
    assert mon.retry_blocked() == {"pending": 0, "sent": 0,
                                   "blocked": 0, "failed": 0}
    db.expire_all()
    assert db.query(LiveSignal).one().alert_retry_count == 2
    db.close()


def test_retry_blocked_never_retries_plain_signal_failure():
    """普通信号推送失败（非保护窗路径）不进入补推重试，避免重推过期信号。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1m",
        bar_time=datetime(2026, 10, 26, 9, 32), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="failed", alert_status="failed",
        alert_error="桥接不可用: connection refused",
        alerted_at=datetime(2026, 10, 26, 9, 32),
    ))
    db.commit()
    mon = SignalMonitor(1, Session, FakeAlert(ok=True), lambda t, p: None,
                        "alert", clock=lambda: datetime(2026, 10, 26, 15, 12))
    assert mon.retry_blocked() == {"pending": 0, "sent": 0,
                                   "blocked": 0, "failed": 0}
    db.close()


def test_retry_blocked_ignores_cross_day_legacy_failed():
    """跨日的旧 failed 行不重发（避免次日推送过期信号），但保持可读状态。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 24, 0, 0), formula_name="momentum",
        signal_name="buy", signal_type="OPEN", trigger_value=1,
        execution_mode="alert", status="failed", alert_status="failed",
        alert_error="实盘收盘保护窗口（14:55–15:10）内暂停实盘辅助 TQ 任务；15:10 后恢复",
        alerted_at=datetime(2026, 10, 24, 15, 7, 20),
    ))
    db.commit()
    ok = FakeAlert()
    mon = SignalMonitor(1, Session, ok, lambda t, p: None, "alert",
                        clock=lambda: datetime(2026, 10, 26, 15, 12))
    assert mon.retry_blocked()["pending"] == 0
    assert ok.items == []
    db.expire_all()
    assert db.query(LiveSignal).one().status == "failed"
    db.close()


def test_serialize_signal_moves_protected_window_error_to_status_note():
    """展示口径：保护窗拒绝不是错误——新/旧两种落库形态都走 status_note。"""
    from core.services.live_service import serialize_signal

    recent = LiveSignal(
        id=1, live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d", bar_time=datetime(2026, 10, 26, 0, 0),
        formula_name="momentum", signal_name="buy", signal_type="OPEN",
        trigger_value=1, execution_mode="alert", status="failed",
        alert_status="failed",
        alert_error="实盘收盘保护窗口（14:55–15:10）内暂停实盘辅助 TQ 任务；15:10 后恢复",
        alerted_at=datetime(2026, 10, 26, 15, 7, 20),
    )
    item = serialize_signal(recent)
    assert item["status_note"]["code"] == "signal_blocked_window_legacy"
    assert "保护窗" in item["status_note"]["text"]
    assert item["alert_error"] is None
    # 对外状态按语义归还为「暂缓」（各版本前端都不再显示红色「推送失败」）
    assert item["status"] == "blocked_window"
    assert item["alert_status"] == "blocked_window"
    assert item["raw_status"] == "failed"

    blocked = LiveSignal(
        id=2, live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d", bar_time=datetime(2026, 10, 26, 0, 0),
        formula_name="momentum", signal_name="buy", signal_type="OPEN",
        trigger_value=1, execution_mode="alert", status="blocked_window",
        alert_status="blocked_window", alert_error="保护窗暂缓（15:10 后自动补推）",
        alerted_at=None,
    )
    item2 = serialize_signal(blocked)
    assert item2["status_note"]["code"] == "signal_blocked_window"
    assert item2["alert_error"] is None

    failed = LiveSignal(
        id=3, live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d", bar_time=datetime(2026, 10, 26, 0, 0),
        formula_name="momentum", signal_name="buy", signal_type="OPEN",
        trigger_value=1, execution_mode="alert", status="failed",
        alert_status="failed", alert_error="send_warn 返回失败",
        alerted_at=datetime(2026, 10, 26, 15, 7, 20),
    )
    item3 = serialize_signal(failed)
    assert item3["status_note"] is None
    assert item3["alert_error"] == "send_warn 返回失败"


def test_monitor_success_keeps_last_value():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert(ok=True)
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 14, 30)
    cache = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    key = (1, "000001.SZ", "buy")
    assert mon._last_value[key] == 1
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    assert len(alert.items) == 1
    db = Session()
    assert db.query(LiveSignal).count() == 1
    db.close()
