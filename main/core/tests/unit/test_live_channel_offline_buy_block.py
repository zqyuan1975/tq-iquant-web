"""通道离线期间「停买不停卖」（方案 B，2026-12-25）。

事故背景：``engine_watchdog`` 在行情停滞超过 ``market_data_stall_seconds``
（默认 180s）时写 ``channel_offline`` 事件（2026-12-25 11:18:10 实际停滞 340s），
但旧实现只告警——引擎照常轮询、照常用**停滞的陈旧价**买入。

本文件锁定四项口径：

1. watchdog 判定离线时把状态写到**引擎实例**（``_channel_offline``），恢复
   （``channel_recovered``）时清除；落库口径不变（offline/recovered 各一条）；
2. 离线期间买入（信号/加仓/外部文件/14:50 提前轮/人工…全部方向=BUS）一律
   不提交，只落一条 ``offline_buy_blocked`` 决策事件（代码/方向/来源/停滞秒数）；
3. 卖出（风控止损/止盈/移动止损/时间止损/公式卖出）不受影响，照常提交；
4. 开关 ``live.channel_offline.block_buys`` 默认开、键缺失按开处理；显式关闭
   时行为与改动前一致（只告警、照常下单）。
"""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import (
    channel_offline_block_buys, channel_offline_exempt_external_signals,
)
from core.engine.bar_poller import BarPoller
from core.engine.event import OrderEvent, TradeEvent
from core.engine.live.engine_watchdog import EngineWatchdog
from core.engine.live_engine import LiveEngine
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import Base, LiveDecisionEvent
from tq_iquant_shared.constants import SignalType, TradeType

NOW = datetime(2026, 12, 25, 11, 18, 10)  # 事故时刻（连续竞价）
BT = datetime(2026, 12, 25, 10, 0, 0)
STOCK = "600000.SH"
STALL_SECONDS = 340.0


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionLocal, engine


def _portfolio():
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1m",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("0.1"),
        requote_enabled=False,
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


class _StubDispatcher:
    """最小 dispatcher：只实现 `_submit_one_order` 会碰到的接口。"""

    channel = "test"
    supports_remark = False
    supports_cancel = True
    supports_backfill = False
    last_enqueued_order_id = None
    last_unconfirmed_order_id = None
    last_broker_order_id = None
    last_unconfirmed_message = None
    last_cancel_result = None

    def __init__(self):
        self.placed = []

    # --- 引擎构造依赖 ---
    def query_calendar(self, *args, **kwargs):
        raise RuntimeError("calendar unavailable in stub")

    def heartbeat(self):
        return True

    def order_id(self, order):
        return ("stub" + str(order.stock_code) + str(order.bar_time)
                ).ljust(32, "0")[:32]

    # --- 下单 ---
    def place_order(self, order, price_type=None):
        self.placed.append(order)
        return TradeEvent(
            strategy_id=order.strategy_id,
            portfolio_id=order.portfolio_id,
            stock_code=order.stock_code,
            trade_type=order.trade_type,
            price=order.price,
            quantity=order.quantity,
            amount=order.price * order.quantity,
            commission=Decimal("5"),
            stamp_duty=Decimal("0"),
            trade_time=order.bar_time,
            signal_type=order.signal_type,
            signal_name=order.signal_name,
        )

    # --- 其它闸门/查询 ---
    def check_price_limit(self, code, side, price):
        return None

    def price_limit_bounds(self, code):
        return None

    def get_positions(self):
        return []

    def query_orders(self):
        return []

    def query_deals(self):
        return []

    def get_cash(self):
        return {}

    def execution_receipts(self):
        return []


def _engine(factory, port, disp):
    poller = BarPoller(disp, [STOCK], period="1m", count=10)
    engine = LiveEngine(
        session_id=1, portfolios=[port], dispatcher=disp,
        bar_poller=poller, db_session_factory=factory,
    )
    # watchdog 探针读取的实例属性（正常由 start() 写入）
    engine._running = True
    engine._started_at = NOW - timedelta(seconds=900)
    engine._last_tick_at = NOW
    engine._bridge_online = True
    engine._snapshot_synth = SimpleNamespace(last_completed_at=NOW)
    # 开关不读用户真实 config.yaml：显式固定，避免环境差异
    engine._channel_offline_block_cfg = True
    engine._channel_offline_exempt_cfg = False  # 本文件旧用例锁定「全部停买」口径
    return engine


def _watchdog(engine, **kw):
    kw.setdefault("now_fn", lambda: NOW)
    kw.setdefault("mono_fn", lambda: 0.0)
    kw.setdefault("snapshot_fn", lambda sid: None)
    kw.setdefault("session_status_fn", lambda sid: "running")
    kw.setdefault("in_session_fn", lambda dt: True)
    kw.setdefault("client_online_fn", lambda ch: True)
    kw.setdefault("timeout_seconds", 10 ** 9)
    kw.setdefault("execution_stall_seconds", 180)
    kw.setdefault("bridge_timeout_seconds", 90)
    kw.setdefault("market_stall_seconds", 180)
    kw.setdefault("grace_seconds", 120)
    kw.setdefault("persist_fn", _Recorder())
    return EngineWatchdog(lambda: {1: engine}, **kw)


class _Recorder:
    def __init__(self):
        self.rows = []

    def __call__(self, **kw):
        self.rows.append(kw)


def _order(trade_type=TradeType.BUY, external=False):
    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=STOCK,
        trade_type=trade_type,
        signal_type=SignalType.OPEN,
        quantity=100, price=Decimal("9.3"),
        bar_time=BT, signal_name="open_sig",
    )
    if external:
        order._external_signal = True
    return order


def _offline_rows(db):
    db.expire_all()
    return [r for r in db.query(LiveDecisionEvent).all()
            if r.gate == "offline_buy_blocked"]


# ---------------------------------------------------------------- 1. 标志读写

def test_watchdog_sets_flag_on_offline_and_clears_on_recovered():
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._snapshot_synth = SimpleNamespace(
        last_completed_at=NOW - timedelta(seconds=STALL_SECONDS))
    rec = _Recorder()
    wd = _watchdog(engine, persist_fn=rec)

    wd.scan()   # 行情停滞 340s > 180s → 判定离线
    state = engine._channel_offline
    assert isinstance(state, dict) and state["active"] is True
    assert state["rule"] == "market_data_stalled"
    assert state["channel"] == engine._dispatcher.channel
    assert state["seconds"] >= STALL_SECONDS
    assert [r["gate"] for r in rec.rows] == ["channel_offline"]

    engine._snapshot_synth = SimpleNamespace(last_completed_at=NOW)  # 行情恢复
    wd.scan()
    assert engine._channel_offline is None
    assert [r["gate"] for r in rec.rows] == [
        "channel_offline", "channel_recovered"]


def test_flag_not_cleared_while_other_channel_rule_still_alerting():
    """行情恢复但客户端仍掉线：仍属离线，不能提前解除「停买」。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    engine = _engine(factory, port, disp=_StubDispatcher())
    online = [False]
    wd = _watchdog(engine, client_online_fn=lambda ch: online[0])
    wd.scan()
    assert engine._channel_offline["rule"] == "client_offline"
    online[0] = True
    wd.scan()
    assert engine._channel_offline is None


# ---------------------------------------------------------------- 2. 买入拦截

def test_offline_buy_blocked_and_event_persisted_sell_passes():
    factory, _ = _db_factory()
    port, ctx = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._channel_offline = {
        "active": True, "rule": "market_data_stalled", "channel": "tdx_tq",
        "seconds": STALL_SECONDS, "since": NOW, "message": "行情停滞",
    }
    db = factory()

    buy = _order(trade_type=TradeType.BUY, external=True)
    engine._submit_one_order(db, port, buy, "1m", emit_signal=False)
    assert disp.placed == []                      # 买单未提交
    assert "停买" in (buy._submit_reason or "")

    engine._drain_decisions(db, port)             # 决策事件落库
    rows = _offline_rows(db)
    assert len(rows) == 1
    assert rows[0].action == "block"
    assert rows[0].stock_code == STOCK
    assert rows[0].param_name == "channel_offline:market_data_stalled"
    assert rows[0].param_value == STALL_SECONDS
    msg = rows[0].message or ""
    assert STOCK in msg and "BUY" in msg             # 代码 + 方向
    assert "来源=external_file" in msg               # 来源
    assert ("停滞=%ds" % int(STALL_SECONDS)) in msg   # 停滞时长

    # 卖出（风控止损）不受影响：带可卖持仓照常提交到 dispatcher
    ctx.positions[STOCK] = Position(STOCK)
    ctx.positions[STOCK].buy(300, Decimal("9.0"), datetime(2026, 12, 25, 9, 30))
    sell = _order(trade_type=TradeType.SELL)
    sell.signal_type = SignalType.STOP_LOSS
    engine._submit_one_order(db, port, sell, "1m", emit_signal=False)
    assert [o.trade_type for o in disp.placed] == [TradeType.SELL]
    db.close()


# ---------------------------------------------------------------- 3. 恢复放行

def test_buy_released_after_channel_recovered_without_manual_action():
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._snapshot_synth = SimpleNamespace(
        last_completed_at=NOW - timedelta(seconds=STALL_SECONDS))
    wd = _watchdog(engine)
    db = factory()

    wd.scan()   # 离线
    engine._submit_one_order(db, port, _order(), "1m", emit_signal=False)
    assert disp.placed == []

    engine._snapshot_synth = SimpleNamespace(last_completed_at=NOW)
    wd.scan()   # 恢复 → 标志清除
    engine._submit_one_order(db, port, _order(), "1m", emit_signal=False)
    assert [o.trade_type for o in disp.placed] == [TradeType.BUY]
    db.close()


# ---------------------------------------------------------------- 4. 开关

def test_switch_off_keeps_previous_behavior():
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._channel_offline_block_cfg = False     # live.channel_offline.block_buys=false
    engine._channel_offline = {
        "active": True, "rule": "market_data_stalled", "channel": "tdx_tq",
        "seconds": STALL_SECONDS, "since": NOW, "message": "行情停滞",
    }
    db = factory()

    engine._submit_one_order(db, port, _order(), "1m", emit_signal=False)
    assert [o.trade_type for o in disp.placed] == [TradeType.BUY]
    engine._drain_decisions(db, port)
    assert _offline_rows(db) == []
    db.close()


def test_config_accessor_defaults_to_blocking_when_key_missing():
    assert channel_offline_block_buys({}) is True
    assert channel_offline_block_buys({"live": {}}) is True
    assert channel_offline_block_buys(
        {"live": {"channel_offline": {}}}) is True
    assert channel_offline_block_buys(
        {"live": {"channel_offline": {"block_buys": False}}}) is False
    assert channel_offline_block_buys(
        {"live": {"channel_offline": {"block_buys": "false"}}}) is False


# ---------------------------------------------------------------- 5. XB-3 外部信号豁免

def test_external_buy_exempt_from_market_data_stalled_false_alarm():
    """外部预警文件自带价格与时间，行情停滞误判不得拦掉 external_file 买单。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._channel_offline_exempt_cfg = True
    engine._channel_offline = {
        "active": True, "rule": "market_data_stalled", "channel": "tdx_tq",
        "seconds": STALL_SECONDS, "since": NOW, "message": "行情停滞",
    }
    db = factory()

    engine._submit_one_order(db, port, _order(external=True), "1m", emit_signal=False)
    assert [o.trade_type for o in disp.placed] == [TradeType.BUY]
    engine._drain_decisions(db, port)
    assert _offline_rows(db) == []
    db.close()


def test_external_buy_still_blocked_on_real_channel_offline():
    """真实通道故障（客户端掉线/桥不可达）仍停买，豁免只针对行情停滞假警。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    disp = _StubDispatcher()
    engine = _engine(factory, port, disp)
    engine._channel_offline_exempt_cfg = True
    engine._channel_offline = {
        "active": True, "rule": "client_offline", "channel": "tdx_tq",
        "seconds": STALL_SECONDS, "since": NOW, "message": "客户端掉线",
    }
    db = factory()

    engine._submit_one_order(db, port, _order(external=True), "1m", emit_signal=False)
    assert disp.placed == []
    engine._drain_decisions(db, port)
    rows = _offline_rows(db)
    assert len(rows) == 1 and "来源=external_file" in (rows[0].message or "")
    db.close()


def test_watchdog_uptime_basis_not_false_alarm_for_external_signal_session():
    """外部信号会话「尚无已闭合 1m bar」时不得用启动时刻兜底判停滞。"""
    factory, _ = _db_factory()
    port, _ = _portfolio()
    engine = _engine(factory, port, _StubDispatcher())
    engine._signal_source = SimpleNamespace(formula_names={"批量测试-外部买入"})
    engine._snapshot_synth = SimpleNamespace(last_completed_at=None)
    rec = _Recorder()
    wd = _watchdog(engine, persist_fn=rec)

    wd.scan()
    assert engine._channel_offline is None
    assert rec.rows == []


def test_exempt_config_defaults_to_true_and_honors_false():
    assert channel_offline_exempt_external_signals({}) is True
    assert channel_offline_exempt_external_signals({"live": {}}) is True
    assert channel_offline_exempt_external_signals(
        {"live": {"channel_offline": {}}}) is True
    assert channel_offline_exempt_external_signals(
        {"live": {"channel_offline": {"exempt_external_signals": False}}}) is False
    assert channel_offline_exempt_external_signals(
        {"live": {"channel_offline": {"exempt_external_signals": "0"}}}) is False
