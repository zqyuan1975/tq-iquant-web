"""14:50 提前收盘价的三个缺口回归（2026-11-30）。

P1：14:50 轮次因「执行价双缺 / 日线陈旧」被跳过的个别 code，此前会随
    ``advance_close_done_date`` 一起丢掉——15:05 的 1d 整轮被跳过，既不下单也
    没有次日顺延信号。现在逐只留档 ``advance_close_skipped``，15:05 只补跑这些
    code（post_close，次日开盘执行），已成交 code 不重复驱动。
P2：日线风控两段式的 ``preliminary`` 留档挂在 15:05 的 1d 轮次上，B 消费后
    整段缺失。现在 15:05 用 ``risk_only`` 单跑一次裁定：不产信号、不下单。
P3：alert 模式勾选 14:50 此前静默失效。现在落一条 ``advance_close_ignored``
    决策事件（每日一次），auto/shadow 不产生该事件。
"""
from datetime import date, datetime
from types import SimpleNamespace

from core.engine.live.daily_closer import DailyCloser
from core.tests.unit.test_live_engine import _db_factory

_TODAY = date(2026, 8, 5)  # 周三
_NOW = datetime(2026, 8, 5, 14, 56)
_CODES = ["600000.SH", "000001.SZ"]


def _d1(stime: str, close: str = "9.10") -> dict:
    return {"stime": stime, "open": "9.00", "high": "9.20", "low": "8.90",
            "close": close, "volume": "1000"}


def _closer(on_bar=None, portfolios=None, db=None, enabled=True):
    factory, _ = db or _db_factory()
    ctx = SimpleNamespace(
        session_id=1,
        portfolios=portfolios or [],
        db_session_factory=factory,
        dispatcher=None,
        code_period_count={},
        clock=lambda: _NOW,
        stop_requested=lambda: False,
    )
    calendar = SimpleNamespace(
        is_trading_day=lambda d: True,
        is_half_day=lambda d: False,
    )
    return DailyCloser(
        ctx=ctx,
        market_data=SimpleNamespace(),
        breaker=None,
        orders=None,
        on_bar=on_bar or (lambda *a, **k: None),
        calendar_provider=lambda: calendar,
        emit=lambda *a, **k: None,
        set_bridge_offline=lambda: None,
        advance_close_enabled=enabled,
        advance_close_time="14:52",
    )


def _today_bars():
    return {c: [_d1("20260805000000")] for c in _CODES}


# ---------------- P1：跳过 code 留档 + 15:05 只补跑这些 code ----------------

def test_skipped_code_recorded_and_only_that_code_is_supplemented():
    calls = []
    portfolio = SimpleNamespace(portfolio_id=1, on_bar=lambda *a, **k: None)
    closer = _closer(on_bar=lambda pf, bar, **kw: calls.append(bar),
                     portfolios=[portfolio])
    closer._fetch_1d_bars = _today_bars
    closer._advance_close_prices = lambda codes, today: (
        {"600000.SH": 9.10, "000001.SZ": 8.80}, {}, {})
    # 000001 执行价双缺 → 本轮跳过；600000 正常成交
    closer._advance_exec_prices = lambda codes, today, hhmm: (
        {"600000.SH": 9.05}, False, ["000001.SZ"], {})

    closer.maybe_advance_daily_close(_NOW)

    assert closer._advance_done(_TODAY) is True
    assert closer._advance_skipped_codes(_TODAY) == {"000001.SZ"}
    assert len(calls) == 1 and set(calls[0].stocks) == {"600000.SH"}

    # 15:05 补齐：只驱动被跳过的 code，已成交的 600000 不再重复
    calls.clear()
    bars = _today_bars()
    stocks = {c: {"open": 9.0, "high": 9.2, "low": 8.9, "close": 9.1,
                  "volume": 1000} for c in _CODES}
    closer._supplement_after_advance(_TODAY, datetime(2026, 8, 5), stocks, bars)

    assert len(calls) == 1
    assert set(calls[0].stocks) == {"000001.SZ"}
    assert calls[0].post_close is True        # 收盘后 → 次日开盘执行
    # 已补跑成功 → 当日不重复
    closer._supplement_after_advance(_TODAY, datetime(2026, 8, 5), stocks, bars)
    assert len(calls) == 1


def test_all_codes_skipped_keeps_done_unset_for_full_round():
    """全部 code 执行价缺失 → 不落 done（15:05 整轮补跑），不产生跳过留档。"""
    calls = []
    closer = _closer(on_bar=lambda pf, bar, **kw: calls.append(bar))
    closer._fetch_1d_bars = _today_bars
    closer._advance_close_prices = lambda codes, today: (
        {"600000.SH": 9.10, "000001.SZ": 8.80}, {}, {})
    closer._advance_exec_prices = lambda codes, today, hhmm: (
        {}, False, list(_CODES), {})

    closer.maybe_advance_daily_close(_NOW)

    assert closer._advance_done(_TODAY) is False
    assert closer._advance_skipped_codes(_TODAY) == set()
    assert calls == []


# ---------------- P2：15:05 补写日线风控 preliminary 留档 ----------------

def test_supplement_writes_preliminary_risk_only():
    seen = []
    portfolio = SimpleNamespace(
        portfolio_id=2,
        on_bar=lambda bar, period=None, risk_only=False: seen.append(
            (period, risk_only, bar.risk_judgement, bar.post_close)),
    )
    calls = []
    closer = _closer(on_bar=lambda pf, bar, **kw: calls.append(bar),
                     portfolios=[portfolio])
    stocks = {c: {"open": 9.0, "high": 9.2, "low": 8.9, "close": 9.1,
                  "volume": 1000} for c in _CODES}

    closer._supplement_after_advance(_TODAY, datetime(2026, 8, 5), stocks,
                                     _today_bars())

    assert seen == [("1d", True, "preliminary", True)]
    assert calls == []          # 无跳过 code → 不额外驱动信号


# ---------------- P3：alert 模式勾选 → 落 advance_close_ignored 事件 ----------------

def _engine_stub(factory, mode):
    from core.engine.live_engine import LiveEngine
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1)      # session_id 是读 ctx 的 property
    eng._advance_close_enabled_cfg = True
    eng.execution_mode = mode
    eng._advance_ignored_notified_date = None
    eng._db_session_factory = factory
    eng.emitted = []
    eng._emit = lambda t, p: eng.emitted.append((t, p))
    return eng


def _ignored_events(factory):
    from core.models import LiveDecisionEvent
    db = factory()
    try:
        return (db.query(LiveDecisionEvent)
                .filter(LiveDecisionEvent.gate == "advance_close_ignored")
                .all())
    finally:
        db.close()


def test_alert_mode_checked_emits_ignored_event_once_per_day():
    factory, _ = _db_factory()
    eng = _engine_stub(factory, "alert")

    eng._maybe_notify_advance_ignored(datetime(2026, 8, 5, 14, 52))
    eng._maybe_notify_advance_ignored(datetime(2026, 8, 5, 14, 53))

    rows = _ignored_events(factory)
    assert len(rows) == 1
    assert "alert" in rows[0].message
    assert eng.emitted and eng.emitted[0][0] == "risk"
    assert eng.emitted[0][1]["gate"] == "advance_close_ignored"


def test_auto_mode_does_not_emit_ignored_event():
    factory, _ = _db_factory()
    eng = _engine_stub(factory, "auto")

    eng._maybe_notify_advance_ignored(datetime(2026, 8, 5, 14, 52))

    assert _ignored_events(factory) == []
    assert eng.emitted == []


# ---------------- P0-2：提前轮不得执行风控卖出（规则 A）----------------

def _risk_engine(factory):
    """1d 策略 + 隔日 1000 股 @10 元持仓（止损 5% → 9.50 触发）+ 提前轮开关。"""
    from core.tests.unit.test_live_risk_matrix import (
        PREV, STOCK, _calendar_engine, _open_cfg, _portfolio, _pos, _risk_ctx,
    )
    ctx = _risk_ctx(period="1d")
    port = _portfolio(ctx)
    _open_cfg(ctx)
    ctx.positions[STOCK] = _pos(STOCK, 1000, "10", buy_day=PREV)
    eng, rec = _calendar_engine(
        factory, port, [date(2026, 8, 4), date(2026, 8, 5), date(2026, 8, 6)])
    eng._running = True
    # 提前轮开关（构造后改，避免依赖构造参数顺序）
    eng._closer._advance_enabled = True
    eng._closer._advance_time = (14, 52)
    return eng, port, rec, ctx, STOCK


def test_advance_close_round_does_not_execute_risk_sell():
    """14:50 价格下穿止损 → 提前轮不产出风控卖出，正常时点仍按原逻辑触发。"""
    factory, _ = _db_factory()
    eng, port, rec, ctx, stock = _risk_engine(factory)
    closer = eng._closer
    closer._fetch_1d_bars = lambda codes=None: {
        stock: [_d1("20260805000000", close="9.10")]}
    closer._advance_close_prices = lambda codes, today: ({stock: 9.30}, {}, {})
    closer._advance_exec_prices = lambda codes, today, hhmm: (
        {stock: 9.31}, False, [], {})
    # 风控评估探针：提前轮不得进入风控（9.30 < 9.50 止损线本会触发）
    checks = []
    orig_check = port._check_risks
    port._check_risks = lambda *a, **k: (checks.append(1), orig_check(*a, **k))[1]

    eng._maybe_advance_daily_close(datetime(2026, 8, 4, 14, 56))   # 非交易日
    eng._maybe_advance_daily_close(datetime(2026, 8, 5, 14, 56))

    from core.models import LiveOrder
    assert checks == [], "提前轮不得跑风控（止损/止盈/移动止损）"
    assert not any(r.url.path == "/order" for r in rec.requests)
    db = factory()
    try:
        assert db.query(LiveOrder).all() == []
    finally:
        db.close()

    # 正常时点（非提前轮的 1d bar）仍按原逻辑触发止损卖出
    normal_bar = _bar_1d(stock, "9.30", datetime(2026, 8, 5, 0, 0))
    eng._handle_bar(port, normal_bar)
    assert checks, "正常时点风控照旧执行"
    assert any(r.url.path == "/order" for r in rec.requests)
    db = factory()
    try:
        sells = [r for r in db.query(LiveOrder).all()
                 if str(r.trade_type).upper() == "SELL"]
    finally:
        db.close()
    assert sells and sells[0].signal_type == "STOP_LOSS"


def test_advance_close_hard_guard_strips_risk_sells(monkeypatch):
    """硬约束：即使 include_risks 被误开，提前轮仍按订单类型剥掉风控卖单。"""
    from types import SimpleNamespace

    from core.engine.event import BarEvent
    from core.engine.live_engine import LiveEngine
    from tq_iquant_shared.constants import SignalType, TradeType

    factory, _ = _db_factory()
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1)
    eng._db_session_factory = factory
    recorded = []
    eng._recorder = SimpleNamespace(record=lambda **kw: recorded.append(kw))

    bar = BarEvent(stocks={}, bar_time=datetime(2026, 8, 5, 0, 0), period="1d",
                   advance_close=True)
    sell = SimpleNamespace(
        trade_type=TradeType.SELL, signal_type=SignalType.STOP_LOSS,
        stock_code="600000.SH", quantity=1000, strategy_id=1,
        signal_name="stop_loss")
    buy = SimpleNamespace(
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        stock_code="000001.SZ", quantity=500, strategy_id=1,
        signal_name="open_sig")

    kept = eng._strip_advance_close_risk_sells(
        SimpleNamespace(portfolio_id=1), bar, [sell, buy])

    assert kept == [buy]
    assert recorded and recorded[0]["gate"] == "advance_close_risk_sell_deferred"
    assert "提前轮不执行风控卖出" in recorded[0]["message"]


# ---------------- P1-2：14:57 硬截止 + 时点区间收紧 ----------------

def test_submit_deadline_blocks_orders_and_leaves_done_unset():
    """≥14:57 → 不提交任何委托；不落 done（15:05 整轮补跑）+ 留档一条汇总。"""
    calls = []
    closer = _closer(on_bar=lambda pf, bar, **kw: calls.append(bar))
    closer._fetch_1d_bars = _today_bars
    closer._advance_close_prices = lambda codes, today: (
        {"600000.SH": 9.10}, {}, {})
    closer._advance_exec_prices = lambda codes, today, hhmm: (
        {"600000.SH": 9.05}, False, [], {})

    closer.maybe_advance_daily_close(datetime(2026, 8, 5, 14, 57))
    closer.maybe_advance_daily_close(datetime(2026, 8, 5, 14, 58))

    assert calls == []                       # 14:57 起一笔都不提
    assert closer._advance_done(_TODAY) is False   # 15:05 整轮补跑
    db = closer._ctx.db_session_factory()
    try:
        from core.models import LiveDecisionEvent
        rows = (db.query(LiveDecisionEvent)
                .filter(LiveDecisionEvent.gate == "advance_close_skipped")
                .all())
    finally:
        db.close()
    assert len(rows) == 1                    # 每日只留一条汇总，不按 code 刷屏
    assert rows[0].param_name == "submit_deadline"
    assert "硬截止" in rows[0].message
    assert rows[0].stock_code is None        # 不进逐 code 补跑名单


def test_advance_time_clamped_to_1455():
    """历史/异常配置把轮次推过 14:55 → 构造时收敛到 14:55；14:52 下限不变。"""
    factory, _ = _db_factory()
    ctx = SimpleNamespace(
        session_id=1, portfolios=[], db_session_factory=factory,
        dispatcher=None, code_period_count={}, clock=lambda: _NOW,
        stop_requested=lambda: False,
    )
    calendar = SimpleNamespace(
        is_trading_day=lambda d: True, is_half_day=lambda d: False)

    def _mk(t: str):
        return DailyCloser(
            ctx=ctx, market_data=SimpleNamespace(), breaker=None, orders=None,
            on_bar=lambda *a, **k: None, calendar_provider=lambda: calendar,
            emit=lambda *a, **k: None, set_bridge_offline=lambda: None,
            advance_close_enabled=True, advance_close_time=t)

    assert _mk("14:58")._advance_time == (14, 55)
    assert _mk("14:51")._advance_time == (14, 52)   # 下限仍抬到 14:52
    assert _mk("14:55")._advance_time == (14, 55)




def _bar_1d(stock, close, bar_time):
    """普通（非提前轮）1d bar：不带 advance_close 标记。"""
    from decimal import Decimal

    from core.engine.event import BarEvent
    px = Decimal(close)
    return BarEvent(
        stocks={stock: {"open": px, "high": px, "low": px, "close": px,
                        "volume": 10000}},
        bar_time=bar_time, period="1d",
    )

