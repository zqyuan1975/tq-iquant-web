"""投资平台 ↔ 交易引擎柜台持仓对照单测（2026-12-30）。

覆盖三引擎统一持仓归一/成本、读取失败 fail-closed、委托前强制排重、
sent_unclaimed_grace 陈旧单解锁幽灵仓清账、定时对照状态展示。
"""
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.bar_poller import BarPoller
from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
from core.engine.live import position_sync as sync
from core.engine.live_engine import LiveEngine
from core.engine.position import Position
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import Base, LiveOrder
from core.services import live_service
from tq_iquant_shared.constants import SignalType, TradeType

CLOCK = datetime(2026, 12, 30, 13, 30)


# ---------------- 1. 纯函数：三引擎归一 / 成本 / 排重 ----------------
def test_normalize_positions_tdx_and_bridge_shapes():
    tdx = [{"symbol": "000528.SZ", "volume": 300, "available": 0,
            "cost": 8.117, "market_value": 2435.0}]
    bridge = [{"instrument": "600519", "exchange": "SH", "volume": 100,
               "available": 100, "cost": None, "market_value": 150000.0}]
    rows = sync.normalize_positions(tdx + bridge)
    assert rows[0] == {"code": "000528.SZ", "volume": 300, "available": 0,
                       "cost": 8.117, "market_value": 2435.0}
    assert rows[1]["code"] == "600519.SH"
    assert rows[1]["available"] == 100
    assert rows[1]["cost"] is None, "券商成本未知时不得用现价冒充"


def test_fetch_counter_positions_fail_closed_on_error():
    class Bad:
        def get_positions(self):
            raise RuntimeError("未登录 / 桥离线")

    assert sync.fetch_counter_positions(Bad()) is None
    assert sync.fetch_counter_positions(object()) is None


def test_summarize_positions_counts_real_cost_and_diffs():
    real = [
        {"code": "000528.SZ", "volume": 300, "available": 0,
         "cost": 8.117, "market_value": 2435.0},
        {"code": "600519.SH", "volume": 100, "available": 100,
         "cost": None, "market_value": 150000.0},
        {"code": "000001.SZ", "volume": 0, "available": 0,
         "cost": 10.0, "market_value": 0.0},
    ]
    out = sync.summarize_positions(real, {"000528.SZ": 300, "000001.SZ": 100})
    assert out["real_count"] == 2 and out["real_quantity"] == 400
    assert out["real_cost_known"] == 1
    assert out["virtual_count"] == 2 and out["virtual_quantity"] == 400
    assert out["diff_count"] == 2
    assert {(d["code"], d["real"], d["virtual"]) for d in out["diffs"]} == {
        ("600519.SH", 100, 0), ("000001.SZ", 0, 100)}


def test_pre_submit_filter_dedupes_buy_and_caps_sell():
    real = [{"code": "000528.SZ", "volume": 300, "available": 100,
             "cost": 8.117, "market_value": 2435.0}]
    opens = {("600000.SH", "buy")}
    items = [
        {"stock_code": "000528.SZ", "trade_type": "BUY", "quantity": 100},
        {"stock_code": "600000.SH", "trade_type": "BUY", "quantity": 100},
        {"stock_code": "000999.SZ", "trade_type": "SELL", "quantity": 100},
        {"stock_code": "000528.SZ", "trade_type": "SELL", "quantity": 300},
        {"stock_code": "601111.SH", "trade_type": "BUY", "quantity": 100},
    ]
    overrides, reasons = sync.pre_submit_filter(items, real, opens)
    assert "柜台已持有" in reasons[0]
    assert "未终结买入委托" in reasons[1]
    assert "柜台无" in reasons[2]
    assert overrides[3] == 100 and not reasons[3], "SELL 按柜台可卖量收窄"
    assert overrides[4] is None and not reasons[4]
    # 读取失败 → 全部放行（主链闸门兜底），不把失败当「柜台零持仓」
    ov2, rs2 = sync.pre_submit_filter(items, None, None)
    assert ov2 == [None] * len(items) and rs2 == [""] * len(items)


# ---------------- 2. 引擎集成：委托前强制比对 / 陈旧单解锁 / 定时对照 ----------------
def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    return Session, engine


class _SyncFakeDispatcher:
    channel = "fake_bridge"
    engine_key = "tdx"
    online = True

    def __init__(self, positions=None, orders=None, fail_positions=False):
        self.positions = positions if positions is not None else []
        self.orders = orders if orders is not None else []
        self.fail_positions = fail_positions
        self.position_reads = 0
        self.order_reads = 0

    def get_positions(self):
        self.position_reads += 1
        if self.fail_positions:
            raise RuntimeError("bridge offline")
        return self.positions

    def get_orders(self):
        self.order_reads += 1
        return self.orders

    def heartbeat(self):
        return not self.fail_positions

    def query_calendar(self):
        return []

    @staticmethod
    def order_id(order):
        return "CLM-%s" % order.stock_code

    @contextmanager
    def fast_batch(self):
        yield

    def query_account(self):
        return []

    def check_price_limit(self, stock_code, direction, price):
        return None


def _make_engine(monkeypatch, disp):
    monkeypatch.setattr(
        "core.engine.live_engine.load_config",
        lambda: {"tq_trade": {"manual_action_min_interval_ms": 1000,
                              "manual_order_max_amount": 0}})
    Session, _eng = _db_factory()
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=PortfolioRiskManager(
                         max_drawdown=Decimal("0.3"),
                         daily_loss_limit=Decimal("0.3")))
    ctx = StrategyContext(strategy_id=1, period="1m",
                          capital_ratio=Decimal("0.6"), max_positions=50,
                          single_open_ratio=Decimal("1"))
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    poller = BarPoller(disp, ["600000.SH"], period="1m", count=10)
    eng = LiveEngine(session_id=99, portfolios=[port], dispatcher=disp,
                     bar_poller=poller, db_session_factory=Session,
                     execution_mode="manual", account_snapshot_interval=0)
    eng.ctx.clock = lambda: CLOCK
    eng._engine_key = "tdx"
    eng._running = True
    eng._emit = lambda _t, _p: None
    monkeypatch.setattr(live_service, "pause_minute_download", lambda _s: None)
    monkeypatch.setattr(live_service, "resume_minute_download", lambda _s: None)
    return eng, disp, Session


def test_pre_submit_check_forces_counter_read_and_dedupes(monkeypatch):
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 100,
                    "cost": 8.117, "market_value": 2435.0}],
        orders=[{"symbol": "600000.SH", "direction": "buy", "status": "submitted"}])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    items = [
        {"stock_code": "000528.SZ", "trade_type": "BUY", "quantity": 100},
        {"stock_code": "600000.SH", "trade_type": "BUY", "quantity": 100},
        {"stock_code": "601111.SH", "trade_type": "BUY", "quantity": 100},
    ]
    result = eng._pre_submit_counter_position_check(items)
    assert result["available"] is True
    assert disp.position_reads == 1 and disp.order_reads == 1
    assert "柜台已持有" in result["reasons"][0]
    assert "未终结买入委托" in result["reasons"][1]
    assert result["reasons"][2] == ""
    assert eng._last_counter_position_sync["status"] == "ok"
    assert eng._last_counter_position_sync["trigger"] == "pre_submit"


def test_pre_submit_check_writes_back_platform_positions_before_dedup(monkeypatch):
    """推送前先调 TQ/桥刷新并写回平台台账，再基于同一份数据比对指令。"""
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 100,
                    "cost": 8.117, "market_value": 2435.1}],
        orders=[])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    pos = Position("000528.SZ")
    pos.quantity = 100
    pos.avg_cost = Decimal("5.0")
    eng.ctx.portfolios[0].strategies[0].positions["000528.SZ"] = pos

    result = eng._pre_submit_counter_position_check([
        {"stock_code": "000528.SZ", "trade_type": "BUY", "quantity": 100},
    ])

    # 单次柜台读取复用于写回与比对，不重复调 TQ
    assert disp.position_reads == 1
    assert "柜台已持有" in result["reasons"][0]
    # 平台台账已先被柜台真实数量/成本镜面覆盖
    assert pos.quantity == 300
    assert pos.avg_cost == Decimal("8.117")
    assert eng._last_counter_position_sync["trigger"] == "pre_submit"


def test_stale_sent_unclaimed_grace_releases_inflight_only_when_counter_empty(
        monkeypatch):
    disp = _SyncFakeDispatcher(orders=[])
    eng, disp, Session = _make_engine(monkeypatch, disp)
    db = Session()
    try:
        db.add(LiveOrder(
            live_session_id=99, portfolio_strategy_id=1, strategy_id=1,
            order_type="manual", stock_code="000528.SZ", trade_type="sell",
            quantity=300, price=Decimal("8.117"), status="submitted",
            error_message="sent_unclaimed_grace:回执 ok 但柜台委托号未回显已超 600 秒"))
        db.commit()
        assert eng._stale_sent_unclaimed_inflight_codes(db, set()) == {"000528.SZ"}
        # 柜台仍有该代码未终结卖单 → 保守保持 in-flight
        disp.orders = [{"symbol": "000528.SZ", "direction": "sell",
                        "status": "submitted"}]
        assert eng._stale_sent_unclaimed_inflight_codes(db, set()) == set()
        # 委托表读取失败 → 保守保持 in-flight
        disp.orders = None
        assert eng._stale_sent_unclaimed_inflight_codes(db, set()) == set()
    finally:
        db.close()


def test_counter_position_sync_records_real_cost_and_summary(monkeypatch):
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 300,
                    "cost": 8.117, "market_value": 2435.0}])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    assert eng._counter_position_sync_tick(force=True) is True
    st = live_service.counter_position_sync_state(99, eng)
    assert st["status"] == "ok" and st["pre_submit_precheck"] is True
    assert st["summary"]["real_count"] == 1
    assert st["summary"]["real_quantity"] == 300
    assert st["summary"]["real_cost_known"] == 1
    assert st["positions"][0]["cost"] == 8.117
    # 3 分钟节流：同轮再调不重复读柜台
    assert eng._counter_position_sync_tick() is False
    assert disp.position_reads == 1


def test_counter_position_sync_fail_closed_when_offline(monkeypatch):
    disp = _SyncFakeDispatcher(fail_positions=True)
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    assert eng._counter_position_sync_tick(force=True) is False
    st = live_service.counter_position_sync_state(99, eng)
    assert st["status"] == "unavailable"
    assert st["positions"] == []
    assert live_service.counter_position_sync_state(99, None)["status"] == "offline"


def test_batch_submit_blocks_counter_duplicate_before_push(monkeypatch):
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 100,
                    "cost": 8.117, "market_value": 2435.0}])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    items = [
        {"portfolio_strategy_id": 1, "stock_code": "000528.SZ",
         "trade_type": "BUY", "quantity": 100, "price": 8.117},
        {"portfolio_strategy_id": 1, "stock_code": "601111.SH",
         "trade_type": "BUY", "quantity": 100, "price": 10.0},
    ]
    # 桩需提供 submit_manual_order 的批次兼容属性
    monkeypatch.setattr(
        eng, "submit_manual_order",
        lambda pid, code, side, qty, **kw: {"status": "accepted",
                                            "stock_code": code, "quantity": qty})
    out = eng.submit_manual_batch(items)
    assert out["submitted"] == 1 and out["blocked"] == 1
    assert "counter_position_precheck" in out["items"][0]["error"]
    assert out["items"][1]["status"] == "accepted"


def test_goldminer_shse_szse_exchange_canonicalized_to_platform_pool_codes():
    """掘金桥 /positions 用 SHSE/SZSE，平台股票池用 SH/SZ（2026-12-30 实证）。"""
    from core.engine.live_engine import _position_code

    gm_rows = [
        {"instrument": "600339", "exchange": "SHSE", "volume": 3600,
         "available": 3600, "cost": 2.79, "market_value": 10152.0},
        {"instrument": "002261", "exchange": "SZSE", "volume": 400,
         "available": 400, "cost": 22.12, "market_value": 8984.0},
    ]
    assert sync.normalize_code(gm_rows[0]) == "600339.SH"
    assert sync.normalize_code(gm_rows[1]) == "002261.SZ"
    assert _position_code(gm_rows[0]) == "600339.SH"
    assert _position_code(gm_rows[1]) == "002261.SZ"
    assert _position_code({"symbol": "600339.SHSE", "volume": 100}) == "600339.SH"
    assert _position_code({"instrument": "920087", "exchange": "BSE"}) == "920087.BJ"
    assert sync.normalize_positions(gm_rows)[0]["code"] == "600339.SH"


def test_fetch_counter_open_orders_ignores_numeric_terminal_status():
    """QMT/掘金 /orders 的 status 为整数（54 已撤、56 已成），不得算在途。"""
    class Bridge:
        def query_orders(self):
            return [
                {"instrument": "600339", "exchange": "SHSE", "side": "buy",
                 "status": 56, "status_text": "Filled"},
                {"instrument": "002261", "exchange": "SZSE", "side": "buy",
                 "status": 54, "status_text": "Canceled"},
                {"instrument": "000009", "exchange": "SZSE", "side": "buy",
                 "status": 53, "status_text": "Submitted"},
            ]

    opens = sync.fetch_counter_open_orders(Bridge())
    assert opens == {("000009.SZ", "buy")}


def test_close_forced_sync_writes_back_once_per_trading_day(monkeypatch):
    """盘后 15:35 强制对照写回平台台账，每交易日一次，并带 trigger 标记。"""
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 300,
                    "cost": 8.117, "market_value": 2435.0}])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    eng._calendar.is_trading_day = lambda _d: True
    day = datetime(2026, 12, 30, 15, 35)
    assert eng._maybe_counter_position_close_sync(datetime(2026, 12, 30, 15, 30)) is False
    assert disp.position_reads == 0
    assert eng._maybe_counter_position_close_sync(day) is True
    st = live_service.counter_position_sync_state(99, eng)
    assert st["trigger"] == "close_forced"
    assert st["status"] == "ok" and st["summary"]["real_quantity"] == 300
    assert "盘后强制对照" in st["reason"]
    assert eng._counter_position_close_sync_date == day.date()
    # 同日不再重复强制；次日重新触发
    assert eng._maybe_counter_position_close_sync(
        datetime(2026, 12, 30, 16, 0)) is False
    assert disp.position_reads == 1
    assert eng._maybe_counter_position_close_sync(
        datetime(2026, 12, 31, 15, 36)) is True
    assert disp.position_reads == 2


def test_close_forced_sync_retries_after_read_failure(monkeypatch):
    """盘后读取失败不得落幂等标记，恢复后下一轮继续强制对照。"""
    disp = _SyncFakeDispatcher(fail_positions=True)
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    eng._calendar.is_trading_day = lambda _d: True
    day = datetime(2026, 12, 30, 15, 35)
    assert eng._maybe_counter_position_close_sync(day) is False
    assert eng._counter_position_close_sync_date is None
    assert live_service.counter_position_sync_state(99, eng)["status"] == "unavailable"
    disp.fail_positions = False
    disp.positions = [{"symbol": "600339.SH", "volume": 100, "available": 100,
                       "cost": 2.79, "market_value": 279.0}]
    assert eng._maybe_counter_position_close_sync(day) is True
    assert eng._counter_position_close_sync_date == day.date()


def test_manual_counter_sync_trigger_tag(monkeypatch):
    """保留手动立即对照按钮，状态标记 trigger=manual。"""
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "000528.SZ", "volume": 300, "available": 300,
                    "cost": 8.117, "market_value": 2435.0}])
    eng, disp, Session = _make_engine(monkeypatch, disp)
    db = Session()
    try:
        out = live_service.force_counter_position_sync(99, db, eng)
        assert out["ok"] is True
        assert out["state"]["trigger"] == "manual"
        assert out["state"]["summary"]["real_count"] == 1
    finally:
        db.close()


def test_goldminer_shse_rows_do_not_create_false_out_of_pool_duplicates(monkeypatch):
    """掘金 SHSE/SZSE 行归一后进入主持仓，不得在池外表重复误报。"""
    disp = _SyncFakeDispatcher(positions=[
        {"instrument": "600339", "exchange": "SHSE", "volume": 3600,
         "available": 3600, "cost": 2.79, "market_value": 10044.0},
        {"instrument": "002261", "exchange": "SZSE", "volume": 400,
         "available": 400, "cost": 22.12, "market_value": 8848.0},
    ])
    eng, disp, Session = _make_engine(monkeypatch, disp)
    eng._pool_codes_by_portfolio = {1: {"600339.SH", "002261.SZ"}}
    assert eng._counter_position_sync_tick(force=True) is True
    strategy = live_service.engine_virtual_positions(eng)
    external = live_service.engine_external_positions(eng)
    assert {r["stock_code"] for r in strategy} == {"600339.SH", "002261.SZ"}
    assert external == []


def test_counter_sync_refreshes_stopped_session_snapshot(monkeypatch, tmp_path):
    """柜台对照成功后刷新停止态持仓快照；读取失败不刷新（fail-closed）。"""
    monkeypatch.setattr(live_service, "runtime_dir", lambda: tmp_path)
    disp = _SyncFakeDispatcher(
        positions=[{"symbol": "600339.SH", "volume": 100, "available": 100,
                    "cost": 2.79, "market_value": 279.0}])
    eng, disp, _Session = _make_engine(monkeypatch, disp)
    eng._pool_codes_by_portfolio = {1: {"600339.SH"}}
    eng._position_snapshot_sink = live_service.save_engine_position_snapshot
    assert live_service.load_session_position_snapshot(99) is None
    assert eng._counter_position_sync_tick(force=True) is True
    snap = live_service.load_session_position_snapshot(99)
    assert snap is not None
    assert [(r["stock_code"], r["quantity"]) for r in snap] == [("600339.SH", 100)]
    # 柜台读取失败：不得把快照刷成空仓
    disp.fail_positions = True
    assert eng._counter_position_sync_tick(force=True) is False
    assert live_service.load_session_position_snapshot(99) == snap
