# -*- coding: utf-8 -*-
"""陈旧行情不得当有效价（2026-12-25）。

背景：2026-12-25 11:13–11:29 快照源两次全市场冻结（1777/1760 只票），TQ 不报错
只返回陈旧值。三处消费点必须能识别「可证陈旧」（平价且成交量不前进超阈值）：

1. 盘中风控：``BarEvent.stale_prices`` 超阈值 → 该票本 bar 跳过全部风控判定，
   **且不刷新峰值、不落 peak 表**，只落 ``risk_skip_stale_price`` 决策事件；
2. 5m/15m/30m/1h 边界：最后一根 bar 落后边界 > 1 个该周期 → 不派发；
3. 14:50 判定价：合成 bar 可证陈旧 → 判定价缺失（不伪造）+ ``judge_price_stale``。
"""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from core.engine.bar_poller import BarPoller
from core.engine.decision import DecisionRecorder
from core.engine.event import BarEvent, TradeEvent
from core.engine.live.daily_closer import DailyCloser
from core.engine.live.market_data import MarketDataService, period_bar_is_fresh
from core.engine.live.snapshot_bars import (
    STALE_PRICE_MAX_AGE_SECONDS,
    SnapshotBarSynthesizer,
)
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import LiveDecisionEvent
from core.tests.unit.test_live_engine import _db_factory
from tq_iquant_shared.constants import TradeType

A = "600841.SH"
DAY = date(2026, 12, 25)
NOW = datetime(2026, 12, 25, 14, 52)


# ---------------- 1) 生产者：合成 bar 带「可证陈旧」标记 ----------------

def _synth(codes=(A,), freeze_min_bars=99):
    """冻结检测阈值抬高到 99：本文件只验证「标记」而不是整段丢弃。"""
    return SnapshotBarSynthesizer(
        list(codes), fetch_snapshot=lambda cs: {},
        in_session=lambda dt: True, freeze_min_bars=freeze_min_bars)


def test_synth_marks_flat_bars_with_stale_seconds():
    """连续平价零量根带 ``flat`` + 递增 ``stale_seconds``；价一变即清零。"""
    synth = _synth()
    synth._fetch = lambda codes: {A: {"Now": "4.50", "Volume": "1000"}}
    synth.sample(datetime(2026, 12, 25, 10, 50, 30))
    synth.sample(datetime(2026, 12, 25, 10, 51, 10))     # 完成 10:51（首根只立基线）
    synth.sample(datetime(2026, 12, 25, 10, 52, 10))     # 完成 10:52 → 60s
    synth.sample(datetime(2026, 12, 25, 10, 53, 10))     # 完成 10:53 → 120s

    bars = synth.completed_bars([A])[A]
    assert [b["stime"] for b in bars] == ["20261225105100", "20261225105200",
                                          "20261225105300"]
    assert bars[0]["flat"] is True and bars[0]["stale_seconds"] is None
    assert bars[-1]["flat"] is True
    assert bars[-1]["stale_seconds"] == 120.0
    assert bars[-1]["stale_seconds"] >= STALE_PRICE_MAX_AGE_SECONDS

    # 价格/量恢复 → 该根不再平价，标记清零（基线重置）
    synth._fetch = lambda codes: {A: {"Now": "4.51", "Volume": "1300"}}
    synth.sample(datetime(2026, 12, 25, 10, 53, 40))
    synth.sample(datetime(2026, 12, 25, 10, 54, 10))     # 完成 10:54（有价有量）
    last = synth.completed_bars([A])[A][-1]
    assert last["stime"] == "20261225105400"
    assert last["flat"] is False and last["stale_seconds"] is None


def test_aggregated_5m_bar_inherits_stale_marker_from_last_1m():
    """5m 聚合 bar 沿用桶内最后一根 1m 的陈旧标记（风控/判定价同一判据）。"""
    synth = _synth()
    synth._fetch = lambda codes: {A: {"Now": "4.50", "Volume": "1000"}}
    for minute in range(50, 56):
        synth.sample(datetime(2026, 12, 25, 10, minute, 10))
    agg = synth.aggregated_bars([A], period="5m")[A]
    assert agg and agg[-1]["source"] == "aggregated_1m"
    assert agg[-1]["flat"] is True
    assert agg[-1]["stale_seconds"] == 240.0            # 10:51 基线 → 10:55 末根


def test_bar_poller_passes_stale_prices_to_bar_event():
    """BarPoller 把合成 bar 的陈旧秒数透传进 BarEvent.stale_prices。"""
    synth = _synth()
    synth._fetch = lambda codes: {A: {"Now": "4.50", "Volume": "1000"}}
    from core.engine.live.snapshot_bars import SnapshotQuoteDispatcher

    poller = BarPoller(SnapshotQuoteDispatcher(synth), [A], period="1m", count=10)
    events = []
    poller.on_bar = events.append
    # 采样 10:50–10:53（10:53 根 stale_seconds=120）
    for minute in range(50, 54):
        synth.sample(datetime(2026, 12, 25, 10, minute, 10))
        poller.poll()

    assert events, "应触发已完成 bar"
    last = events[-1]
    assert last.stale_prices == {A: 120.0}


# ---------------- 2) 风控：跳过判定且不刷峰值 ----------------

def _portfolio():
    rec = DecisionRecorder()
    port = Portfolio(
        portfolio_id=1, initial_capital=Decimal("100000"),
        risk_manager=PortfolioRiskManager(
            max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05")),
        recorder=rec,
    )
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.9"), max_positions=5)
    ctx.formula_signals = []
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.5"),
        trailing_stop_ratio=Decimal("0.1"))
    port.strategies.append(ctx)
    return port, ctx, rec


def _hold(ctx, avg="4.807", highest="4.807"):
    pos = Position(A)
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=A, trade_type=TradeType.BUY,
        price=Decimal(avg), quantity=1000, amount=Decimal(avg) * 1000,
        commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=datetime(2026, 12, 24, 9, 30)))
    pos.highest_price = Decimal(highest)
    ctx.positions[A] = pos
    return pos


def _bar_event(close, stale=None):
    return BarEvent(
        stocks={A: {"open": Decimal(close), "high": Decimal(close),
                    "low": Decimal(close), "close": Decimal(close),
                    "volume": 0}},
        bar_time=datetime(2026, 12, 25, 10, 53),
        stale_prices=stale,
    )


def test_stale_price_skips_risk_and_does_not_touch_peak():
    """600841 场景：冻结价 4.50 相对成本 4.807 = -6.39%（越过 5% 止损）。

    可证陈旧（120s ≥ 阈值）→ 不发止损信号、不刷峰值、不落 peak 表，
    只落一条 risk_skip_stale_price（含阈值与落后秒数）。
    """
    port, ctx, rec = _portfolio()
    pos = _hold(ctx)
    peaks = []
    port.peak_persist_hook = lambda *args: peaks.append(args)

    risks = port._check_risks(ctx, _bar_event("4.50", stale={A: 120.0}))

    assert risks == []
    assert pos.highest_price == Decimal("4.807")       # 陈旧价不得抬高/改写峰值
    assert peaks == []                                  # 不落 live_position_peaks
    events = rec.drain()
    assert [e.gate for e in events] == ["risk_skip_stale_price"]
    ev = events[0]
    assert ev.stock_code == A
    assert ev.action == "skip"
    assert ev.param_value == STALE_PRICE_MAX_AGE_SECONDS
    assert ev.actual_value == 120.0


def test_small_stale_age_still_judged_normally():
    """未超阈值的平价根（如 60s）照常判定：不能因为一点波动就跳过风控。"""
    port, ctx, rec = _portfolio()
    _hold(ctx)

    risks = port._check_risks(ctx, _bar_event("4.50", stale={A: 60.0}))

    assert [s.signal_name for s in risks] == ["stop_loss"]
    assert any(e.gate == "stop_loss" for e in rec.drain())


def test_stale_price_above_cost_does_not_raise_peak():
    """陈旧高价同样不得写进持仓期最高价（会放大回撤、误触移动止损）。"""
    port, ctx, _rec = _portfolio()
    pos = _hold(ctx, avg="4.807", highest="4.807")
    peaks = []
    port.peak_persist_hook = lambda *args: peaks.append(args)

    port._check_risks(ctx, _bar_event("5.20", stale={A: 300.0}))

    assert pos.highest_price == Decimal("4.807")
    assert peaks == []


def test_stale_guard_can_be_disabled_by_config():
    """开关默认开；显式关闭后按旧口径判定（可回退）。"""
    port, ctx, _rec = _portfolio()
    port.configure_stale_price_guard({"enabled": False})
    _hold(ctx)

    risks = port._check_risks(ctx, _bar_event("4.50", stale={A: 600.0}))

    assert [s.signal_name for s in risks] == ["stop_loss"]


# ---------------- 3) 5m/15m/30m/1h 新鲜度闸 ----------------

def test_period_bar_is_fresh_allows_at_most_one_period_lag():
    boundary = datetime(2026, 12, 25, 14, 30)
    assert period_bar_is_fresh("5m", boundary, datetime(2026, 12, 25, 14, 25))
    assert not period_bar_is_fresh("5m", boundary, datetime(2026, 12, 25, 14, 20))
    assert not period_bar_is_fresh("5m", boundary, None)
    assert period_bar_is_fresh("1h", boundary, datetime(2026, 12, 25, 13, 30))
    assert not period_bar_is_fresh("1h", boundary, datetime(2026, 12, 25, 10, 30))
    # 上一交易日一律不新鲜
    assert not period_bar_is_fresh("5m", boundary, datetime(2026, 12, 24, 14, 55))


class _Dispatcher:
    def __init__(self, bars=None):
        self._bars = bars or {}

    def query_quote(self, code, period="1m", count=10):
        return list(self._bars.get((code, period), []))


class _Poller:
    period = "1m"

    def __init__(self, codes, dispatcher):
        self.stock_codes = list(codes)
        self._dispatcher = dispatcher


class _Strategy:
    def __init__(self, period="5m"):
        self.strategy_id = 1
        self.period = period
        self.stock_pool = None

    def effective_risk_eval_periods(self):
        return frozenset({self.period})


def _service(dispatcher, on_bar=None, emit_risk=None):
    ctx = SimpleNamespace(
        portfolios=[SimpleNamespace(strategies=[_Strategy()])],
        dispatcher=dispatcher, code_period_count={},
    )
    return MarketDataService(
        ctx, _Poller([A], dispatcher),
        on_bar=on_bar or (lambda *a, **k: None),
        set_available_map=lambda m: None,
        emit_risk=emit_risk,
    )


def _bar5(stime, close="4.50"):
    return {"stime": stime, "open": close, "high": close, "low": close,
            "close": close, "volume": 1000}


def test_5m_bar_two_periods_behind_is_not_dispatched():
    """当日但落后 2 个周期（14:15 的 bar 在 14:30 边界）→ 不派发、落告警。"""
    boundary = datetime(2026, 12, 25, 14, 30)
    bars = [_bar5("20261225141000"), _bar5("20261225141500"),
            _bar5("20261225142000")]
    events, risks = [], []
    svc = _service(_Dispatcher({(A, "5m"): bars}),
                   on_bar=lambda *a, **k: events.append(a),
                   emit_risk=risks.append)

    assert svc.dispatch_period_bar("5m", boundary) == "stale"
    assert events == []
    gate = [r for r in risks if r.get("gate") == "period_bar_freshness"]
    assert gate and gate[0]["bar_times"] == "14:15"


def test_5m_bar_one_period_behind_is_dispatched():
    """落后 1 个周期（14:25 的 bar 在 14:30 边界）仍算新鲜（容忍一个桶）。"""
    boundary = datetime(2026, 12, 25, 14, 30)
    bars = [_bar5("20261225142000"), _bar5("20261225142500"),
            _bar5("20261225143000")]
    events = []
    svc = _service(_Dispatcher({(A, "5m"): bars}),
                   on_bar=lambda *a, **k: events.append(a))

    assert svc.dispatch_period_bar("5m", boundary) == "dispatched"
    assert len(events) == 1


# ---------------- 4) 14:50 判定价：陈旧即缺失 ----------------

class _Synth:
    def __init__(self, bars):
        self.bars = bars

    def completed_bars(self, codes=None, count=30):
        return {c: list(self.bars.get(c) or []) for c in (codes or [])}


def _closer(synth):
    factory, _ = _db_factory()
    ctx = SimpleNamespace(
        session_id=1, portfolios=[], db_session_factory=factory,
        dispatcher=None, code_period_count={}, clock=lambda: NOW,
    )
    return DailyCloser(
        ctx=ctx, market_data=SimpleNamespace(_bar_poller=None),
        breaker=None, orders=None, on_bar=lambda *a, **k: None,
        calendar_provider=lambda: SimpleNamespace(
            is_trading_day=lambda d: True),
        emit=lambda *a, **k: None, set_bridge_offline=lambda: None,
        snapshot_synth=synth,
    )


def test_stale_snapshot_judge_price_is_missing_and_evented():
    """合成 14:51 bar 可证陈旧（300s）→ 判定价缺失 + judge_price_stale 事件。"""
    stale_bar = dict(_bar5("20261225145100"), flat=True, stale_seconds=300.0)
    closer = _closer(_Synth({A: [stale_bar]}))

    prices, sources, _lags = closer._advance_close_prices([A], DAY)

    assert prices == {}
    assert sources[A] == "none"
    assert closer._advance_judge_stale[A] == (300.0, True)

    closer._note_judge_price_stale(DAY, datetime(2026, 12, 25, 0, 0), prices)

    db = closer._ctx.db_session_factory()
    try:
        rows = db.query(LiveDecisionEvent).filter(
            LiveDecisionEvent.gate == "judge_price_stale").all()
        assert len(rows) == 1
        assert rows[0].stock_code == A
        assert float(rows[0].actual_value) == 300.0
        assert float(rows[0].param_value) == STALE_PRICE_MAX_AGE_SECONDS
        assert "判定价缺失" in rows[0].message
    finally:
        db.close()


def test_fresh_snapshot_judge_price_is_used():
    """未超阈值的平价根照常取价（只跳过可证陈旧），并留 judge_age 证据。"""
    bar = dict(_bar5("20261225145100"), flat=True, stale_seconds=60.0)
    closer = _closer(_Synth({A: [bar]}))

    prices, sources, _lags = closer._advance_close_prices([A], DAY)

    assert prices == {A: 4.50}
    assert sources[A] == "snapshot_synth"
    assert closer._advance_judge_stale[A] == (60.0, False)
