"""M2 一键全平（引擎级）单测：三态计数、整仓数量、审计字段与失败分支。

覆盖用户要求的九个分支：
- 逐票遍历（多组合/多策略/多标的）
- 卖出数量取整仓（含外部/继承仓）
- 无价跳过（行情快照与成本价都缺失）
- 单票异常回滚但继续其它票
- 审计写入（operator / stock_code / requested_qty / final_qty / result，成功与失败都写）
- T+1 拒绝（available=0 不得计为 submitted）
- 桥离线拒单（不得计为 submitted）
- 收盘后转 deferred（22:35 触发）
- 部分成功计数（submitted / blocked 各自准确）
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.bar_poller import BarPoller
from core.engine.event import TradeEvent
from core.engine.http_bridge_dispatcher import BridgeUnavailableError
from core.engine.live_engine import LiveEngine, _SUBMIT_OPERATOR_UNKNOWN
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import (
    Base, LiveAccountPositionSnapshot, LiveAccountSnapshot,
    LiveDecisionEvent, LiveOrder,
)

STOCK_A = "600000.SH"
STOCK_B = "000001.SZ"
CLOCK = datetime(2026, 11, 18, 10, 0)
CLOCK_AFTER_CLOSE = datetime(2026, 11, 18, 22, 35)


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    def factory():
        return SessionLocal()

    return factory


class _FakeDispatcher:
    channel = "fake_bridge"
    supports_remark = True

    def __init__(self):
        self.orders = []
        self.positions = []
        self.open_orders = []

    def heartbeat(self):
        return True

    def close(self):
        pass

    def query_calendar(self):
        return []

    @staticmethod
    def order_id(order):
        return "CLM-%s-%s" % (order.stock_code, id(order))

    def place_order(self, order):
        self.orders.append(order)
        return TradeEvent(
            strategy_id=order.strategy_id, portfolio_id=order.portfolio_id,
            stock_code=order.stock_code, trade_type=order.trade_type,
            price=order.price, quantity=order.quantity,
            amount=order.price * order.quantity, commission=Decimal("0"),
            stamp_duty=Decimal("0"),
            trade_time=order.bar_time or CLOCK,
            signal_type=order.signal_type, signal_name=order.signal_name,
        )

    def query_orders(self, order_id=None):
        return self.open_orders

    def query_deals(self, order_id=None):
        return []

    def get_positions(self):
        return self.positions

    def query_positions(self):
        return self.positions

    def query_account(self):
        return []

    def query_quote(self, code, period="1m", count=10):
        return []

    def check_price_limit(self, stock_code, direction, price):
        return None


def _portfolio():
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.3"),
                              daily_loss_limit=Decimal("0.3"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("1"),
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


def _position(code, qty, cost=Decimal("10")):
    pos = Position(code)
    pos.quantity = qty
    pos.avg_cost = cost
    pos.platform_quantity = 0  # 纯外部/继承仓也要整仓卖出
    return pos


def _engine(factory, port, disp=None, clock=CLOCK):
    disp = disp or _FakeDispatcher()
    poller = BarPoller(disp, [STOCK_A, STOCK_B], period="1m", count=10)
    engine = LiveEngine(
        session_id=1, portfolios=[port], dispatcher=disp,
        bar_poller=poller, db_session_factory=factory,
        execution_mode="auto",
    )
    engine.ctx.clock = lambda: clock
    # 测试夹具与真实链路对齐：快照里的柜台持仓同步注入 dispatcher 实时读接口
    db = factory()
    try:
        snap = (db.query(LiveAccountSnapshot)
                .filter(LiveAccountSnapshot.live_session_id == 1)
                .order_by(LiveAccountSnapshot.captured_at.desc(),
                          LiveAccountSnapshot.id.desc())
                .first())
        if snap is not None and hasattr(disp, "positions"):
            disp.positions = [{
                "symbol": cp.stock_code, "volume": int(cp.quantity or 0),
                "available": int(cp.available_quantity or 0),
                "cost": float(cp.cost_price) if cp.cost_price is not None else None,
                "current_price": (float(cp.current_price)
                                  if cp.current_price is not None else None),
            } for cp in (snap.positions or [])]
    finally:
        db.close()
    return engine, disp


def _events(factory, gate="global_emergency"):
    db = factory()
    try:
        return (db.query(LiveDecisionEvent)
                .filter(LiveDecisionEvent.gate == gate)
                .order_by(LiveDecisionEvent.id).all())
    finally:
        db.close()


def test_liquidates_every_position_with_full_quantity_and_audits():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 300)
    ctx.positions[STOCK_B] = _position(STOCK_B, 700, cost=Decimal("20"))
    engine, disp = _engine(factory, port)

    result = engine.emergency_liquidate_all(reason="风控降险", operator="张三")

    assert result["submitted"] == 2
    assert result["blocked"] == 0
    assert result["deferred"] == 0
    assert {o.stock_code: o.quantity for o in disp.orders} == {
        STOCK_A: 300, STOCK_B: 700}
    events = _events(factory)
    assert len(events) == 2
    by_code = {e.stock_code: e for e in events}
    assert set(by_code) == {STOCK_A, STOCK_B}
    for code, qty in ((STOCK_A, 300), (STOCK_B, 700)):
        ev = by_code[code]
        assert ev.operator == "张三"
        assert ev.result == "submitted"
        assert ev.requested_qty == qty
        assert ev.final_qty == qty
        assert ev.gate == "global_emergency" and ev.action == "liquidate"


def test_audit_operator_defaults_when_not_given():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    engine, _ = _engine(factory, port)

    engine.emergency_liquidate_all()

    assert _events(factory)[0].operator == _SUBMIT_OPERATOR_UNKNOWN


def test_no_price_skips_and_still_audits():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 500, cost=None)
    engine, disp = _engine(factory, port)

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 0
    assert result["blocked"] == 1
    assert disp.orders == []
    assert "无可用价格" in result["details"][0]["reason"]
    ev = _events(factory)[0]
    assert ev.result == "blocked" and ev.final_qty == 0


def test_single_position_exception_rolls_back_and_continues():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, disp = _engine(factory, port)
    original = engine._submit_one_order

    def flaky(db, portfolio, order, period, **kwargs):
        if order.stock_code == STOCK_A:
            raise RuntimeError("mock submit boom")
        return original(db, portfolio, order, period, **kwargs)

    engine._submit_one_order = flaky

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 1
    assert result["errors"] == 1
    assert [o.stock_code for o in disp.orders] == [STOCK_B]
    events = _events(factory)
    assert len(events) == 2
    by_code = {e.stock_code: e for e in events}
    assert by_code[STOCK_A].result == "blocked"
    assert "提交异常" in by_code[STOCK_A].message
    assert by_code[STOCK_A].final_qty == 0
    assert by_code[STOCK_B].result == "submitted"


def test_t1_zero_available_is_blocked_not_submitted():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port)
    engine._t1_checker.set_available_map({STOCK_A: 0})

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 0
    assert result["blocked"] == 1
    assert disp.orders == []
    assert "T+1" in result["details"][0]["reason"]
    assert _events(factory)[0].result == "blocked"


def test_bridge_unavailable_is_blocked_not_submitted():
    factory = _db_factory()

    class _OfflineDispatcher(_FakeDispatcher):
        def place_order(self, order):
            raise BridgeUnavailableError("mock bridge offline")

    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    engine, _ = _engine(factory, port, disp=_OfflineDispatcher())

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 0
    assert result["blocked"] == 1
    assert "桥离线" in result["details"][0]["reason"]
    assert _events(factory)[0].result == "blocked"


def test_after_close_is_deferred_not_submitted():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 400)
    engine, disp = _engine(factory, port, clock=CLOCK_AFTER_CLOSE)

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 0
    assert result["deferred"] == 1
    assert disp.orders == []
    assert "顺延" in result["details"][0]["reason"]
    ev = _events(factory)[0]
    assert ev.result == "deferred" and ev.final_qty == 0


def test_partial_success_counts_are_exact():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, disp = _engine(factory, port)
    engine._t1_checker.set_available_map({STOCK_B: 0})

    result = engine.emergency_liquidate_all()

    assert result["submitted"] == 1
    assert result["blocked"] == 1
    assert result["deferred"] == 0
    assert result["errors"] == 0
    assert [o.stock_code for o in disp.orders] == [STOCK_A]
    status = {d["code"]: d["status"] for d in result["details"]}
    assert status == {STOCK_A: "submitted", STOCK_B: "blocked"}


def _live_order_count(factory):
    db = factory()
    try:
        return db.query(LiveOrder).count()
    finally:
        db.close()


def test_dry_run_tristate_without_side_effects():
    """dry-run：三态照真跑语义算，但不写单、不动持仓与资金，审计标 dry-run。"""
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, disp = _engine(factory, port)
    engine._t1_checker.set_available_map({STOCK_B: 0})
    cash_before = port.account.cash
    qty_before = {c: p.quantity for c, p in ctx.positions.items()}

    result = engine.emergency_liquidate_all(
        reason="演练", operator="张三", dry_run=True)

    # 三态语义 = 真跑会发生什么
    assert result["submitted"] == 1
    assert result["blocked"] == 1
    assert result["deferred"] == 0
    assert result["errors"] == 0
    status = {d["code"]: d for d in result["details"]}
    assert set(status) == {STOCK_A, STOCK_B}
    assert status[STOCK_A]["status"] == "submitted"
    assert status[STOCK_A]["quantity"] == 100
    assert status[STOCK_B]["status"] == "blocked"
    assert "T+1" in status[STOCK_B]["reason"]
    assert set(status[STOCK_A]) == {"code", "quantity", "status", "reason"}

    # 零副作用：不发桥、不写 live_orders、持仓与资金不变
    assert disp.orders == []
    assert _live_order_count(factory) == 0
    assert {c: p.quantity for c, p in ctx.positions.items()} == qty_before
    assert port.account.cash == cash_before

    # 审计照写但标 dry-run，且 archived_at 已置（不进待处理告警）
    events = _events(factory, gate="global_emergency_dry_run")
    assert len(events) == 2
    for ev in events:
        assert ev.operator == "张三"
        assert ev.action == "liquidate_dry_run"
        assert ev.archived_at is not None
        assert ev.archive_reason == "dry-run"
        assert ev.message.startswith("[dry-run]")
    by_code = {e.stock_code: e for e in events}
    assert by_code[STOCK_A].result == "submitted"
    assert by_code[STOCK_B].result == "blocked"
    assert _events(factory) == []  # 不混入真实全平审计


def test_dry_run_after_close_reports_deferred():
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 400)
    engine, disp = _engine(factory, port, clock=CLOCK_AFTER_CLOSE)

    result = engine.emergency_liquidate_all(dry_run=True)

    assert result["deferred"] == 1
    assert result["submitted"] == 0
    assert result["blocked"] == 0
    assert result["details"][0]["status"] == "deferred"
    assert "顺延" in result["details"][0]["reason"]
    assert disp.orders == []
    assert _live_order_count(factory) == 0
    ev = _events(factory, gate="global_emergency_dry_run")[0]
    assert ev.result == "deferred" and ev.final_qty == 0


# ---- 柜台可卖量一键清仓（clear_mode="counter_available"）--------------------

def _seed_counter_snapshot(factory, rows):
    """写入一份最新柜台账户快照：rows = [(code, quantity, available, price), ...]。"""
    db = factory()
    try:
        snap = LiveAccountSnapshot(
            live_session_id=1, engine="fake_bridge",
            captured_at=CLOCK, created_at=CLOCK,
            total_asset=Decimal("100000"), available_cash=Decimal("50000"),
        )
        for code, qty, avail, price in rows:
            snap.positions.append(LiveAccountPositionSnapshot(
                stock_code=code, quantity=qty, available_quantity=avail,
                cost_price=Decimal("10"), current_price=Decimal(str(price)),
            ))
        db.add(snap)
        db.commit()
    finally:
        db.close()


def test_counter_available_uses_broker_qty_and_bypasses_virtual_t1():
    """虚拟 T+1 可卖=0 但柜台真实可卖=300 → 按 300 整仓报出（非虚拟 1000）。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [
        (STOCK_A, 300, 300, 10.5),
        (STOCK_B, 700, 700, 20.0),
    ])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    ctx.positions[STOCK_B] = _position(STOCK_B, 700, cost=Decimal("20"))
    engine, disp = _engine(factory, port)
    engine._t1_checker.set_available_map({STOCK_A: 0, STOCK_B: 700})

    result = engine.emergency_liquidate_all(
        clear_mode="counter_available", reason="柜台清仓", operator="李四")

    assert result["submitted"] == 2
    assert {o.stock_code: o.quantity for o in disp.orders} == {
        STOCK_A: 300, STOCK_B: 700}
    events = _events(factory, gate="global_emergency_clear")
    assert len(events) == 2
    for ev in events:
        assert ev.operator == "李四"
        assert ev.result == "submitted"
        assert ev.action == "liquidate_counter_available"
        assert ev.final_qty == ev.requested_qty


def test_counter_available_bypasses_inflight_and_dup_gates():
    """清仓跨过平台在途/幂等门：仍有同向在途单时按柜台可卖量照常报出。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 200, 200, 10.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 200)
    engine, disp = _engine(factory, port)
    db = factory()
    try:
        db.add(LiveOrder(
            live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
            stock_code=STOCK_A, trade_type="sell", order_type="limit",
            price=Decimal("10"), quantity=100, status="submitted",
            bar_time=CLOCK,
        ))
        db.commit()
    finally:
        db.close()

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["submitted"] == 1
    assert [o.quantity for o in disp.orders] == [200]


def test_counter_available_skips_zero_or_missing_broker_qty():
    """柜台可卖=0 或无快照的票跳过、不计入被拦，也不报单。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 200, 200, 10.0),
                                     (STOCK_B, 700, 0, 20.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 200)
    ctx.positions[STOCK_B] = _position(STOCK_B, 700)
    engine, disp = _engine(factory, port)

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["submitted"] == 1
    assert result["blocked"] == 0
    assert result["skipped"] == 1
    assert [o.stock_code for o in disp.orders] == [STOCK_A]
    status = {d["code"]: d for d in result["details"]}
    assert status[STOCK_B]["status"] == "skipped"
    assert "柜台可卖" in status[STOCK_B]["reason"]


def test_counter_available_dry_run_zero_side_effects():
    """清仓预演：按柜台可卖量判定但不发桥、不写单，审计标 dry-run。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port)
    engine._t1_checker.set_available_map({STOCK_A: 0})

    result = engine.emergency_liquidate_all(
        clear_mode="counter_available", dry_run=True, operator="王五")

    assert result["submitted"] == 1
    assert result["details"][0]["quantity"] == 300
    assert disp.orders == []
    assert _live_order_count(factory) == 0
    evs = _events(factory, gate="global_emergency_clear_dry_run")
    assert len(evs) == 1
    assert evs[0].operator == "王五"
    assert evs[0].action == "liquidate_counter_available_dry_run"
    assert evs[0].archived_at is not None
    assert _events(factory, gate="global_emergency_clear") == []


def test_counter_available_after_close_is_deferred():
    """非交易时段清仓同样顺延，不会报出废单。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 200, 200, 10.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 200)
    engine, disp = _engine(factory, port, clock=CLOCK_AFTER_CLOSE)

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["deferred"] == 1
    assert result["submitted"] == 0
    assert disp.orders == []
    assert "顺延" in result["details"][0]["reason"]


def test_counter_available_splits_broker_qty_across_strategies():
    """同代码多策略持仓：柜台可卖量按虚拟持仓分摊，不得每行各报整份（合计超卖）。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [
        (STOCK_A, 300, 300, 10.0),
        (STOCK_B, 500, 500, 20.0),
    ])
    port, ctx1 = _portfolio()
    ctx1.positions[STOCK_A] = _position(STOCK_A, 150)
    ctx1.positions[STOCK_B] = _position(STOCK_B, 500, cost=Decimal("20"))
    ctx2 = StrategyContext(
        strategy_id=2, period="1d",
        capital_ratio=Decimal("0.4"), max_positions=5,
        single_open_ratio=Decimal("1"),
    )
    ctx2.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    ctx2.positions[STOCK_A] = _position(STOCK_A, 150)
    port.strategies.append(ctx2)
    engine, disp = _engine(factory, port)

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["submitted"] == 3
    by_code = {}
    for o in disp.orders:
        by_code.setdefault(o.stock_code, []).append(o.quantity)
    assert sorted(by_code[STOCK_A]) == [150, 150]
    assert by_code[STOCK_B] == [500]
    assert sum(by_code[STOCK_A]) == 300


# ---- 盘前集合竞价清仓（auction=True）---------------------------------------

PRE_OPEN = datetime(2026, 11, 18, 9, 5)       # 交易日 09:15 前
AUCTION_WINDOW = datetime(2026, 11, 18, 9, 16)  # 09:15–09:20 盘前竞价窗口内
PREV_CLOSE_BAR = datetime(2026, 11, 17, 15, 0)


def test_auction_pre_open_stages_deferred_and_releases_at_0915():
    """09:15 前：不发桥、落 deferred 行（等价上一交易日 15:00 日线卖单）；
    09:15 窗口：按集合竞价保护价报出，虚拟 T+1 可卖=0 不拦（柜台可卖量口径）。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port, clock=PRE_OPEN)
    engine._t1_checker.set_available_map({STOCK_A: 0})

    result = engine.emergency_liquidate_all(
        clear_mode="counter_available", auction=True,
        reason="集合竞价清仓", operator="张三")

    assert result["submitted"] == 0
    assert result["deferred"] == 1
    assert result["auction_pending"] is True
    assert disp.orders == []
    assert len(engine._signal_bar_deferred) == 1
    staged = engine._signal_bar_deferred[0]
    assert staged.signal_bar_date == date(2026, 11, 17)
    assert staged.bar_time == PREV_CLOSE_BAR
    assert staged.quantity == 300
    assert staged._auction_clear is True
    assert staged._bypass_ledger_on_release is True
    db = factory()
    try:
        rows = db.query(LiveOrder).all()
        assert [(r.status, r.stock_code, r.quantity, r.trade_type)
                for r in rows] == [("deferred", STOCK_A, 300, "sell")]
        assert rows[0].bar_time == PREV_CLOSE_BAR
    finally:
        db.close()

    engine._maybe_pre_open_auction(AUCTION_WINDOW)

    assert engine._signal_bar_deferred == []
    assert [o.stock_code for o in disp.orders] == [STOCK_A]
    assert disp.orders[0].quantity == 300
    db = factory()
    try:
        statuses = sorted(r.status for r in db.query(LiveOrder).all())
    finally:
        db.close()
    assert statuses == ["submitted"]


def test_auction_rules_mode_keeps_full_gate_chain_on_release():
    """rules 档挂竞价清仓：放行时不跳过账本闸门（仅 counter 档受益）。"""
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 400)
    engine, disp = _engine(factory, port, clock=PRE_OPEN)

    result = engine.emergency_liquidate_all(auction=True, reason="规则清仓")

    assert result["deferred"] == 1
    assert result["submitted"] == 0
    assert result["auction_pending"] is True
    assert disp.orders == []
    staged = engine._signal_bar_deferred[0]
    assert staged._auction_clear is True
    assert staged._bypass_ledger_on_release is False


def test_auction_flag_after_window_falls_back_to_immediate_submit():
    """09:15 后调用 auction=True 退回常规即时提交，不再顺延。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port, clock=AUCTION_WINDOW)
    engine._t1_checker.set_available_map({STOCK_A: 0})

    result = engine.emergency_liquidate_all(
        clear_mode="counter_available", auction=True)

    assert result["submitted"] == 1
    assert result["deferred"] == 0
    assert result["auction_pending"] is False
    assert [o.quantity for o in disp.orders] == [300]
    assert engine._signal_bar_deferred == []


def test_auction_dry_run_zero_side_effects():
    """盘前竞价清仓预演：三态照算但不发桥、不写单、不入队。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port, clock=PRE_OPEN)
    engine._t1_checker.set_available_map({STOCK_A: 0})

    result = engine.emergency_liquidate_all(
        clear_mode="counter_available", auction=True, dry_run=True,
        operator="王五")

    assert result["deferred"] == 1
    assert result["submitted"] == 0
    assert result["auction_pending"] is True
    assert disp.orders == []
    assert engine._signal_bar_deferred == []
    assert _live_order_count(factory) == 0
    evs = _events(factory, gate="global_emergency_clear_dry_run")
    assert [e.result for e in evs] == ["deferred"]


def test_counter_available_refreshes_platform_ledger_and_skips_counter_open_sell():
    """一键清仓与批量报单同口径：推送前实时写回平台台账 + 柜台在途卖单排重。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 1000)
    engine, disp = _engine(factory, port)
    # 柜台已有同向未终结卖单 → 不重复清仓
    disp.open_orders = [{"symbol": STOCK_A, "direction": "sell",
                         "status": "submitted"}]

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["submitted"] == 0 and result["skipped"] == 1
    assert disp.orders == []
    # 推送前已把平台台账数量/成本写回为柜台真实值
    assert ctx.positions[STOCK_A].quantity == 300
    assert ctx.positions[STOCK_A].avg_cost == Decimal("10")
    assert engine._last_counter_position_sync["trigger"] == "pre_submit"


def test_counter_available_fail_closed_when_counter_read_fails(monkeypatch):
    """柜台读取失败不按空仓盲报；仅新鲜快照兜底，陈旧快照一律跳过。"""
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 300)
    engine, disp = _engine(factory, port, clock=CLOCK_AFTER_CLOSE)
    monkeypatch.setattr(
        "core.engine.live_engine.counter_position_sync.fetch_counter_positions_raw",
        lambda _d: None)
    # CLOCK_AFTER_CLOSE 与快照 CLOCK 相差超过 180s → 陈旧快照不得使用
    result = engine.emergency_liquidate_all(clear_mode="counter_available")
    assert result["submitted"] == 0 and result["skipped"] == 1
    assert disp.orders == []


def test_multi_position_clear_uses_fast_batch_and_tail_reconcile():
    """HTTP 桥多笔清仓须连续推送、尾段一次对账，不得逐笔 /orders 串行回查。

    实测掘金桥逐笔回查全局锁排队 20–30s/笔，两笔卖单间隔 72s 并触发 /quote
    WinError 10053；与批量报单 submit_manual_batch 同走 fast_batch 快速通道。
    """
    from contextlib import contextmanager

    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5),
                                     (STOCK_B, 200, 200, 12.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 300)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, disp = _engine(factory, port)
    calls = {"enter": 0, "exit": 0, "claim": 0}

    @contextmanager
    def fast_batch():
        calls["enter"] += 1
        try:
            yield disp
        finally:
            calls["exit"] += 1

    def claim_fast_batch():
        calls["claim"] += 1
        return []

    disp.fast_batch = fast_batch
    disp.claim_fast_batch = claim_fast_batch

    result = engine.emergency_liquidate_all(clear_mode="counter_available")

    assert result["submitted"] == 2
    assert calls == {"enter": 1, "exit": 1, "claim": 1}


def test_multi_position_clear_skips_per_order_price_limit_probe():
    """一键清仓显式定价、柜台做最终涨跌停校验，不得逐笔调桥 /price_limit。

    2026-12-31 掘金 84 笔真机实证：/price_limit 首字节 8–13s 且桥全局锁串行，
    叠加 /order 排队把 ThreadingHTTPServer backlog 打满，桥 SYN_SENT 假死。
    与 submit_manual_batch 显式价批量单同口径跳过该前置探测。
    """
    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5),
                                     (STOCK_B, 200, 200, 12.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 300)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, disp = _engine(factory, port)
    probes = []

    def probe(stock_code, direction, price):
        probes.append((stock_code, direction, price))
        return None

    disp.check_price_limit = probe
    result = engine.emergency_liquidate_all(clear_mode="counter_available")
    assert result["submitted"] == 2
    assert probes == [], "清仓单不得逐笔探测桥 /price_limit"


def test_multi_position_clear_pauses_and_resumes_minute_download(monkeypatch):
    """整批清仓期间暂停内置分钟下载轮次，结束（含异常）必恢复。"""
    import core.services.live_service as ls

    events = []
    monkeypatch.setattr(ls, "pause_minute_download",
                        lambda sid: events.append(("pause", sid)))
    monkeypatch.setattr(ls, "resume_minute_download",
                        lambda sid: events.append(("resume", sid)))

    factory = _db_factory()
    _seed_counter_snapshot(factory, [(STOCK_A, 300, 300, 10.5),
                                     (STOCK_B, 200, 200, 12.0)])
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 300)
    ctx.positions[STOCK_B] = _position(STOCK_B, 200)
    engine, _disp = _engine(factory, port)

    result = engine.emergency_liquidate_all(clear_mode="counter_available")
    assert result["submitted"] == 2
    assert events == [("pause", engine.session_id),
                      ("resume", engine.session_id)]
