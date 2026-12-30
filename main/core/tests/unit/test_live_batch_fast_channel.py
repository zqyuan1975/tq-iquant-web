"""批量报单快速通道单测（2026-12-30）：连续推送 + 尾段一次对账认领 +
跳过单槽 1000ms 节流 + 显式价批量单豁免 market_data_stalled + 暂停 minute_download。
"""
import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from core.engine.bar_poller import BarPoller
from core.engine.event import OrderEvent, TradeEvent
from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
from core.engine.live_engine import LiveEngine
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import Base, LiveManualAction, LiveOrder
from core.services import live_service
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from tq_iquant_shared.constants import SignalType, TradeType

CLOCK = datetime(2026, 11, 18, 10, 0)


def _order(stock_code="600000.SH", price=Decimal("10"), qty=100):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=stock_code,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=qty, price=price, bar_time=CLOCK, signal_name="batch_test",
    )


# ---------------- 1. 桥分发器：fast_batch 跳过逐笔 /orders 回查 ----------------
def _bridge_with_recorder(responder):
    rec = []

    def handler(request):
        rec.append(request)
        return responder(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    disp = HttpBridgeDispatcher(base_url="http://127.0.0.1:8790", client=client)
    return disp, rec


def test_normal_place_order_still_queries_each_order():
    def respond(request):
        if request.url.path == "/order":
            return httpx.Response(200, json={"ok": True, "cl_ord_id": "ref-%d" % len(rec)})
        if request.url.path == "/orders":
            return httpx.Response(200, json={"ok": True, "data": []})
        return httpx.Response(404, json={"ok": False})

    disp, rec = _bridge_with_recorder(respond)
    for i in range(3):
        trade = disp.place_order(_order(stock_code="60000%d.SH" % i))
        assert trade is None  # ok:true 但回读未确认成交 → 在途
    assert len([r for r in rec if r.url.path == "/order"]) == 3
    assert len([r for r in rec if r.url.path == "/orders"]) == 3
    assert all("order_id=" in str(r.url) for r in rec if r.url.path == "/orders")


def test_fast_batch_pushes_all_then_reconciles_once():
    def respond(request):
        if request.url.path == "/order":
            body = json.loads(request.content)
            return httpx.Response(200, json={"ok": True, "cl_ord_id": "ref-%s" % body["code"]})
        if request.url.path == "/orders":
            return httpx.Response(200, json={"ok": True, "data": []})
        return httpx.Response(404, json={"ok": False})

    disp, rec = _bridge_with_recorder(respond)
    with disp.fast_batch():
        for i in range(10):
            assert disp.place_order(_order(stock_code="6000%02d.SH" % i)) is None
        assert len(disp.fast_batch_refs) == 10
        # 推送阶段零 /orders 回查（原 20–30s/笔 的主因）
        assert len([r for r in rec if r.url.path == "/orders"]) == 0
    # 尾段一次全表 /orders，不带 order_id 逐笔查询
    rows = disp.claim_fast_batch()
    assert rows == []
    assert len([r for r in rec if r.url.path == "/orders"]) == 1
    assert "order_id" not in str(rec[-1].url)
    assert disp._fast_batch is False


# ---------------- 2. 引擎：批量连续推送 / 节流绕过 / 下载暂停 ----------------
def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    return Session, engine


class _BatchFakeDispatcher:
    channel = "fake_bridge"
    supports_remark = True

    def __init__(self):
        self.orders = []
        self.paused_during_place = []
        self.account_calls = 0
        self.claim_calls = 0
        self.price_limit_calls = 0
        self.online = True

    @staticmethod
    def order_id(order):
        return "CLM-%s-%s" % (order.stock_code, id(order))

    @contextmanager
    def fast_batch(self):
        self.in_fast_batch = True
        try:
            yield self
        finally:
            self.in_fast_batch = False

    def claim_fast_batch(self):
        self.claim_calls += 1
        return []

    def heartbeat(self):
        return True

    def close(self):
        pass

    def query_calendar(self):
        return []

    def place_order(self, order, price_type=None):
        self.paused_during_place.append(
            live_service.is_minute_download_paused(1))
        self.orders.append(order)
        return TradeEvent(
            strategy_id=order.strategy_id, portfolio_id=order.portfolio_id,
            stock_code=order.stock_code, trade_type=order.trade_type,
            price=order.price, quantity=order.quantity,
            amount=order.price * order.quantity, commission=Decimal("0"),
            stamp_duty=Decimal("0"), trade_time=CLOCK,
            signal_type=order.signal_type, signal_name=order.signal_name,
        )

    def query_orders(self, order_id=None):
        return []

    def query_deals(self, order_id=None):
        return []

    def query_positions(self):
        return []

    def query_account(self):
        self.account_calls += 1
        return []

    def check_price_limit(self, stock_code, direction, price):
        self.price_limit_calls += 1
        return None


def _make_engine(monkeypatch):
    monkeypatch.setattr(
        "core.engine.live_engine.load_config",
        lambda: {"tq_trade": {"manual_action_min_interval_ms": 1000,
                              "manual_order_max_amount": 0}})
    Session, _ = _db_factory()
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
    disp = _BatchFakeDispatcher()
    poller = BarPoller(disp, ["600000.SH"], period="1m", count=10)
    eng = LiveEngine(session_id=1, portfolios=[port], dispatcher=disp,
                     bar_poller=poller, db_session_factory=Session,
                     execution_mode="manual")
    eng.ctx.clock = lambda: CLOCK
    return eng, disp, Session


def test_submit_manual_batch_bypasses_throttle_and_pauses_download(monkeypatch):
    eng, disp, Session = _make_engine(monkeypatch)
    items = [{
        "portfolio_strategy_id": 1,
        "stock_code": "6000%02d.SH" % i,
        "trade_type": "BUY",
        "quantity": 100,
        "price": 10.0,
        "strategy_id": 1,
    } for i in range(20)]
    result = eng.submit_manual_batch(items)
    assert result["submitted"] == 20
    assert result["blocked"] == 0
    assert len(disp.orders) == 20
    assert all(o._explicit_price and o._batch_explicit_price for o in disp.orders)
    # 1000ms 单槽节流未触发（否则 19 笔 429）
    assert eng._manual_last_at == {}
    # 整批期间分钟下载暂停，结束后恢复
    assert all(disp.paused_during_place)
    assert not live_service.is_minute_download_paused(1)
    # 尾段一次 /orders 对账 + 一次账户采样；显式价批量通道不逐笔 /price_limit
    assert disp.claim_calls == 1
    assert disp.account_calls == 1
    assert disp.price_limit_calls == 0
    db = Session()
    try:
        assert db.query(LiveManualAction).count() == 20
        assert db.query(LiveOrder).filter(LiveOrder.status == "submitted").count() == 20
    finally:
        db.close()


def test_submit_manual_batch_requires_manual_mode_and_confirm_items(monkeypatch):
    eng, _disp, _Session = _make_engine(monkeypatch)
    with pytest.raises(Exception):
        eng.submit_manual_batch([])
    eng.execution_mode = "auto"
    with pytest.raises(Exception):
        eng.submit_manual_batch([{"stock_code": "600000.SH"}])


# ---------------- 3. 停买豁免：只豁免显式价批量单 × 行情停滞 ----------------
def test_explicit_batch_exempts_market_stall_but_not_real_offline(monkeypatch):
    monkeypatch.setattr(
        "core.engine.live_engine.channel_offline_exempt_explicit_batch",
        lambda: True)
    eng, _disp, _Session = _make_engine(monkeypatch)
    port = eng.ctx.portfolios[0]
    batch_order = _order()
    batch_order._batch_explicit_price = True
    plain_order = _order()
    plain_order._batch_explicit_price = False

    # snapshot_1m 180s 未推进（桥心跳正常）→ 显式价批量单放行，普通单仍拦
    eng._channel_offline = {
        "active": True, "rule": "market_data_stalled", "seconds": 461,
        "detail": {"basis": "snapshot_1m"},
    }
    assert eng._block_buy_when_offline(port, batch_order) is False
    assert eng._block_buy_when_offline(port, plain_order) is True

    # bridge_online=False 归 market_offline → 即使批量显式价也必须停买
    eng._channel_offline = {
        "active": True, "rule": "market_data_stalled", "seconds": 461,
        "detail": {"reason": "market_offline"},
    }
    assert eng._block_buy_when_offline(port, batch_order) is True

    # 真实桥不可达 → 仍停买
    eng._channel_offline = {
        "active": True, "rule": "bridge_unreachable", "seconds": 12,
        "detail": {},
    }
    assert eng._block_buy_when_offline(port, batch_order) is True


def test_manual_batch_order_api_guards(monkeypatch):
    import core.api.live as live_api

    called = []

    class _FakeEng:
        def submit_manual_batch(self, items, note=None):
            called.append((items, note))
            return {"submitted": len(items), "blocked": 0,
                    "claimed": len(items), "items": []}

    monkeypatch.setattr(live_api, "_running_engine", lambda sid: (_FakeEng(), None))
    assert live_api.manual_batch_order(1, {"items": [{"price": 10}]})["code"] != 0
    assert live_api.manual_batch_order(
        1, {"confirm": "BATCH", "items": [{"stock_code": "600000.SH"}]})["code"] != 0
    assert called == []
    resp = live_api.manual_batch_order(
        1, {"confirm": "BATCH",
            "items": [{"stock_code": "600000.SH", "price": 10}]})
    assert resp["code"] == 0
    assert resp["data"]["submitted"] == 1
    assert len(called) == 1
