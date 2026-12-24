"""日线风控两段式：time_stop 与另三类风控的顺延行为一致性（只测不改生产代码）。

锁定四件事：
1. 15:05 预判（``risk_judgement='preliminary'``）：止损/止盈/移动止损/**时间止损**
   四类都只留档、不出单；
2. 16:00 终审（``'final'`` + ``risk_only`` + ``post_close``）：四类各自产出一条
   次日 deferred 卖单，顺延时点口径（status/quantity/signal_bar_date）完全一致；
3. T+1 不可卖（桥 available=0）被拒单后，第二天同类风控重触发并真下单——四类一致；
4. 被 T+1 钳量（available=100 < 持仓 300）后在途未结清时，四类都不重复下单。

时间止损走既有 CLOSE 类型（``signal_name='time_stop'``），与风控三兄弟共用
「风控信号 → 全平卖单 → 收盘后 deferred → 次日放行」同一条链路；本文件把
「同一条链路」变成断言，防止将来只给三类风控加分支、把 time_stop 落下。

复用 ``test_live_engine`` 的 live 引擎测试桩（内存 SQLite + MockTransport 桥），
不连真实接口、不读真实库、不启停实盘会话。
"""
from datetime import date, datetime
from decimal import Decimal

import httpx

from core.engine.event import BarEvent
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import LiveDailyRiskJudgement, LiveDecisionEvent, LiveOrder
from core.tests.unit.test_live_engine import (
    _Recorder,
    _calendar_engine,
    _db_factory,
    _make_dispatcher,
    _risk_bar,
    _risk_engine,
)
from tq_iquant_shared.constants import SignalType

STOCK = "600000.SH"
DAY = date(2026, 8, 24)          # 15:05 预判 / 16:00 终审当日
NEXT = date(2026, 8, 25)         # 次日（顺延单放行日）
BUY_DAY = date(2026, 7, 1)       # 首次建仓日（远早于阈值天数 → 时间止损稳定触发）
QTY = 300
COST = "10"

# 四类风控：各自只让一类命中（同一条 elif 链先命中者生效，其余阈值放宽/关闭）
KINDS = {
    # close 9.0 vs 成本 10 → -10% ≥ 5% 止损；止盈 50% 不达、移动止损阈值 0 关闭
    "stop_loss": dict(close="9.0", sl="0.05", tp="0.5", trail="0"),
    # close 12.5 vs 成本 10 → +25% ≥ 20% 止盈；止损 50% 不达
    "take_profit": dict(close="12.5", sl="0.5", tp="0.2", trail="0"),
    # 峰值 10 → close 9.0 回撤 10% ≥ 3% 移动止损；止损/止盈阈值放到 90%
    "trailing_stop": dict(close="9.0", sl="0.9", tp="0.9", trail="0.03"),
    # hybrid + 20 个交易日：只由时间止损触发（价格类三档全部达不到）
    "time_stop": dict(close="10.0", sl="0.9", tp="0.9", trail="0",
                      mode="hybrid", bars=20),
}

# 四类各自的 signal_type（time_stop 复用 CLOSE，不新增枚举）
SIGNAL_TYPES = {
    "stop_loss": SignalType.STOP_LOSS,
    "take_profit": SignalType.TAKE_PROFIT,
    "trailing_stop": SignalType.TRAILING_STOP,
    "time_stop": SignalType.CLOSE,
}


def _portfolio(cfg, period="1d"):
    """单组合单策略：风控参数按 kind 配置，其余口径与实盘日常一致。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"),
                              daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period=period,
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal(cfg["sl"]),
        take_profit_ratio=Decimal(cfg["tp"]),
        trailing_stop_ratio=Decimal(cfg["trail"]),
        exit_mode=cfg.get("mode", "live"),
        time_stop_bars=cfg.get("bars"),
    )
    port.strategies.append(ctx)
    return port, ctx


def _seed_position(ctx, stock=STOCK, qty=QTY, cost=COST, buy_day=BUY_DAY):
    """建仓：只由真实成交 ``buy`` 写 first_buy_date（时间止损的计时基准）。"""
    pos = Position(stock)
    pos.buy(qty, Decimal(cost), datetime(buy_day.year, buy_day.month,
                                         buy_day.day, 9, 30))
    ctx.positions[stock] = pos
    return pos


def _minute_bar(code, close, day, hour=10, minute=0):
    price = Decimal(close)
    return BarEvent(
        stocks={code: {"open": price, "high": price, "low": price,
                       "close": price, "volume": 10000}},
        bar_time=datetime(day.year, day.month, day.day, hour, minute),
        period="1m",
    )


def _quote_responder(state, endpoints=("/ping", "/order")):
    """桥替身：``state['available']`` 控制 /positions 的 T+1 可用量。"""
    def respond(request):
        path = request.url.path
        if path == "/positions":
            inst, exch = STOCK.split(".")
            return httpx.Response(200, json={"ok": True, "data": [{
                "instrument": inst, "exchange": exch,
                "available": state["available"], "volume": QTY,
                "yesterday_volume": state["available"], "on_road_volume": 0,
            }]})
        if path == "/order":
            return httpx.Response(200, json={"ok": True, "price_type": "limit"})
        if path == "/quote":
            return httpx.Response(200, json={"ok": True, "data": {}})
        if path == "/ping":
            return httpx.Response(200, json={"ok": True,
                                             "endpoints": list(endpoints)})
        return httpx.Response(404, json={"ok": False, "error": "unknown"})
    return respond


def _judgement_rows(factory):
    db = factory()
    try:
        return db.query(LiveDailyRiskJudgement).all()
    finally:
        db.close()


def _live_orders(factory):
    db = factory()
    try:
        return db.query(LiveOrder).all()
    finally:
        db.close()


def _events(factory, gate):
    db = factory()
    try:
        return db.query(LiveDecisionEvent).filter_by(gate=gate).all()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 1. 15:05 预判：四类只留档、不出单
# ---------------------------------------------------------------------------
def test_preliminary_round_records_only_for_all_four_risk_types():
    """15:05 preliminary：风控信号被撤销，四类都「留档但不下单」。"""
    signatures = {}
    for kind, cfg in KINDS.items():
        factory, _ = _db_factory()
        port, ctx = _portfolio(cfg)
        _seed_position(ctx)
        disp, rec = _make_dispatcher(_Recorder())
        # 引擎只用于挂 risk_judgement_sink（15:05 真机同样由引擎注入）
        engine = _risk_engine(factory, port, disp, [DAY], STOCK)

        orders = port.on_bar(
            _risk_bar(STOCK, cfg["close"], DAY, "preliminary"), period="1d")

        assert orders == [], "%s: 预判阶段不得产出可执行单" % kind
        assert engine._signal_bar_deferred == [], kind
        rows = _judgement_rows(factory)
        assert len(rows) == 1, kind
        assert rows[0].phase == "preliminary" and rows[0].triggered is True
        assert rows[0].condition == kind
        assert _live_orders(factory) == [], kind
        assert not [r for r in rec.requests if r.url.path == "/order"], kind

        # 四类的「预判表现」完全一致：留档 1 行、0 单、0 顺延
        signatures[kind] = ("preliminary", True, len(orders), 0, 0)
    assert set(signatures) == set(KINDS)
    assert len(set(signatures.values())) == 1, signatures


# ---------------------------------------------------------------------------
# 2. 16:00 终审：四类各自产出「次日 deferred」卖单
# ---------------------------------------------------------------------------
def test_final_round_defers_sell_identically_for_all_four_risk_types():
    """16:00 final + risk_only + post_close：四类都落一条次日 deferred 卖单。"""
    signatures = {}
    for kind, cfg in KINDS.items():
        factory, _ = _db_factory()
        port, ctx = _portfolio(cfg)
        _seed_position(ctx)
        disp, rec = _make_dispatcher(
            _Recorder(respond=_quote_responder({"available": QTY})))
        engine = _risk_engine(factory, port, disp, [DAY], STOCK)
        engine._closer.fetch_daily_risk_stocks = (
            lambda today, _c=cfg["close"]: (
                {STOCK: {"close": Decimal(_c)}},
                datetime.combine(today, datetime.min.time())))
        engine._closer.daily_risk_periods = lambda today: ["1d"]

        # 15:05 同 close 口径先跑一轮：只留档
        assert port.on_bar(
            _risk_bar(STOCK, cfg["close"], DAY, "preliminary"),
            period="1d") == []
        assert engine._signal_bar_deferred == []

        engine._maybe_daily_risk_final(datetime(2026, 8, 24, 16, 0))

        orders = _live_orders(factory)
        assert len(orders) == 1, kind
        lo = orders[0]
        assert lo.status == "deferred", "%s: 收盘后终审必须顺延次日" % kind
        assert lo.trade_type == "sell"
        assert lo.quantity == QTY
        assert lo.signal_name == kind
        assert lo.signal_type == SIGNAL_TYPES[kind].value
        assert lo.bar_time.date() == DAY

        rows = {r.phase: r for r in _judgement_rows(factory)}
        assert set(rows) == {"preliminary", "final"}, kind
        assert rows["preliminary"].condition == kind
        assert rows["final"].condition == kind
        assert rows["final"].triggered is True

        # 顺延队列唯一一条：signal_bar_date=当日 → 只有「次一交易日」才放行
        assert len(engine._signal_bar_deferred) == 1, kind
        deferred = engine._signal_bar_deferred[0]
        assert deferred.signal_name == kind
        assert deferred.signal_bar_date == DAY
        assert not [r for r in rec.requests if r.url.path == "/order"], kind

        # 四类的顺延口径完全一致（只 signal_name/signal_type 是归因差异）
        signatures[kind] = (lo.status, lo.trade_type, lo.quantity,
                            lo.bar_time.date(), deferred.signal_bar_date,
                            len(engine._signal_bar_deferred))
    assert set(signatures) == set(KINDS)
    assert len(set(signatures.values())) == 1, signatures


# ---------------------------------------------------------------------------
# 3. T+1 不可卖被拒单 → 次日重触发，四类一致
# ---------------------------------------------------------------------------
def test_t1_rejected_risk_sell_retriggers_next_day_for_all_four_risk_types():
    """桥 available=0（T+1 不可卖）→ 当日不出单；次日放开后同类风控真下单。"""
    signatures = {}
    for kind, cfg in KINDS.items():
        factory, _ = _db_factory()
        port, ctx = _portfolio(cfg, period="1m")
        pos = _seed_position(ctx)
        # 账户快照镜像：全部份额落在「当日」桶 → 当日 T+1 不可卖
        pos.mirror_bridge(QTY, 0, Decimal(COST), DAY)
        assert pos.available_shares_on(DAY) == 0
        state = {"available": 0}
        disp, rec = _make_dispatcher(_Recorder(respond=_quote_responder(state)))
        engine = _calendar_engine(factory, port, disp, [DAY, NEXT], STOCK)
        engine._running = True

        # 当日：风控命中但 T+1 可卖不足 → cap_quantity=None，被拒单（不落单）
        engine._handle_bar(port, _minute_bar(STOCK, cfg["close"], DAY))
        assert _live_orders(factory) == [], "%s: T+1 不足当日不得下单" % kind
        blocked = _events(factory, "t1_insufficient")
        assert blocked and blocked[0].action == "block", kind
        assert "T+1 可卖不足" in (blocked[0].message or "")

        # 次日：T+1 放开（可用=持仓 300）→ 同类风控重触发并提交卖单
        state["available"] = QTY
        assert pos.available_shares_on(NEXT) == QTY
        engine._handle_bar(port, _minute_bar(STOCK, cfg["close"], NEXT))
        orders = _live_orders(factory)
        assert len(orders) == 1, kind
        assert orders[0].status == "submitted"
        assert orders[0].trade_type == "sell"
        assert orders[0].signal_name == kind
        assert orders[0].quantity == QTY

        signatures[kind] = ("t1_blocked", 0, "t1_blocked_then_submitted",
                            QTY, "submitted")
    assert set(signatures) == set(KINDS)
    assert len(set(signatures.values())) == 1, signatures


# ---------------------------------------------------------------------------
# 4. 被 T+1 钳量后在途未结清 → 四类都不逐 bar 重复下单
# ---------------------------------------------------------------------------
def test_t1_clamped_risk_sell_not_repeated_while_inflight_for_all_four_risk_types():
    """available=100 < 持仓 300 → 当日只卖 100；次日仍在途 → 四类都不再补单。"""
    signatures = {}
    for kind, cfg in KINDS.items():
        factory, _ = _db_factory()
        port, ctx = _portfolio(cfg, period="1m")
        pos = _seed_position(ctx)
        pos.mirror_bridge(QTY, 0, Decimal(COST), DAY)
        state = {"available": 100}
        disp, rec = _make_dispatcher(_Recorder(respond=_quote_responder(state)))
        engine = _calendar_engine(factory, port, disp, [DAY, NEXT], STOCK)
        engine._running = True

        # 当日：T+1 钳量 → 只提交可用部分的卖单（100 股）
        engine._handle_bar(port, _minute_bar(STOCK, cfg["close"], DAY))
        orders = _live_orders(factory)
        assert len(orders) == 1, kind
        assert orders[0].status == "submitted"
        assert orders[0].trade_type == "sell"
        assert orders[0].signal_name == kind
        assert orders[0].quantity == 100, "%s: 应按桥可用量钳量" % kind

        # 次日：可用放开但上一笔仍在途未结清 → 同类风控不得重复下单
        state["available"] = QTY
        engine._handle_bar(port, _minute_bar(STOCK, cfg["close"], NEXT))
        orders = _live_orders(factory)
        assert len(orders) == 1, "%s: 在途未结清不得逐 bar 重复下单" % kind
        assert orders[0].quantity == 100 and orders[0].signal_name == kind
        # 在途去重先按差额收窄（300 目标 − 100 在途 = 200），提交链再压在途门
        reduced = _events(factory, "inflight_sell")
        assert any(e.action == "reduce" and "→ 200" in (e.message or "")
                   for e in reduced), "%s: 应按在途差额收窄" % kind
        assert _events(factory, "inflight_skip"), "%s: 应留痕在途门拦截" % kind

        signatures[kind] = ("clamped", 100, "inflight_no_repeat", 1)
    assert set(signatures) == set(KINDS)
    assert len(set(signatures.values())) == 1, signatures
