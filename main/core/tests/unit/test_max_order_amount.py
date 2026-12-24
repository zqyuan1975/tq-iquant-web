"""单笔最大买入金额（策略级 max_order_amount，回测/实盘双端 cap_quantity）。

覆盖：模型列（nullable 默认 None）、cap_quantity BUY 金额封顶缩量/不限/
不足 1 手拒单 + order_amount_cap 决策事件、execute 透传、StrategyContext
默认与 builder 透传、service 序列化/创建/更新透传、API 校验（非正数 400）。
迁移 up-down 见 integration/test_strategy_execution_migration.py。
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.api.strategies import StrategyCreate, _validate_strategy
from core.engine.account import Account
from core.engine.decision import DecisionRecorder
from core.engine.event import OrderEvent
from core.engine.execution_engine import ExecutionEngine, LiveT1Checker, SimulatedDispatcher
from core.engine.portfolio_builder import assemble_portfolio
from core.engine.strategy_context import StrategyContext
from core.models import Base, Formula, PortfolioStrategy, Strategy, StockPool
from core.services.strategy_service import (
    create_strategy, serialize_strategy, update_strategy,
)
from tq_iquant_shared.constants import SignalType, TradeType


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db):
    pool = StockPool(code="P1", name="p")
    f = Formula(name="F", content="REF(CLOSE,1)")
    db.add_all([pool, f])
    db.commit()
    return pool.id, f.id


def _find(events, gate):
    for ev in events:
        if ev.gate == gate:
            return ev
    return None


def _order(trade_type, quantity, *, price="10", code="000001.SZ", sid=1):
    return OrderEvent(
        strategy_id=sid, portfolio_id=1, stock_code=code,
        trade_type=trade_type,
        signal_type=SignalType.OPEN if trade_type == TradeType.BUY else SignalType.CLOSE,
        signal_name="t", quantity=quantity,
        price=Decimal(price) if price is not None else None,
        bar_time=datetime(2026, 7, 30, 15, 0),
    )


# ---------------------------------------------------------------------------
# 模型列（nullable 默认 None = 不限）
# ---------------------------------------------------------------------------
def test_model_column_default_none_and_persists_explicit_value():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s1 = Strategy(
        portfolio_id=ps.id, name="S1", formula_id=formula_id,
        period="1d", role="independent",
    )
    s2 = Strategy(
        portfolio_id=ps.id, name="S2", formula_id=formula_id,
        period="1d", role="independent", max_order_amount=200000.0,
    )
    db.add_all([s1, s2])
    db.commit()
    db.refresh(s1)
    db.refresh(s2)
    assert s1.max_order_amount is None  # 默认不限
    assert s2.max_order_amount == 200000.0
    db.close()


# ---------------------------------------------------------------------------
# cap_quantity —— BUY 金额封顶（回测/实盘共用同一闸门）
# ---------------------------------------------------------------------------
def test_cap_quantity_shrinks_buy_to_amount_cap_lot_multiple():
    """金额 2 万/价 100/lot 100 → 200 股；请求 300 → 缩至 200 + order_amount_cap 事件。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))  # 现金充足，仅金额上限约束
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 300, price="100"), acc, None,
        max_order_amount=Decimal("20000"),
    )
    assert out == 200
    ev = _find(r.drain(), "order_amount_cap")
    assert ev is not None
    assert ev.layer == "capital_gate" and ev.action == "shrink"
    assert ev.requested_qty == 300 and ev.final_qty == 200
    assert ev.param_name == "max_order_amount" and ev.param_value == 20000.0
    assert "单笔最大金额" in ev.message


def test_cap_quantity_none_means_unlimited():
    """max_order_amount=None（默认）→ 不限，旧行为逐字节一致。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 300, price="100"), acc, None,
        max_order_amount=None,
    )
    assert out == 300
    assert r.drain() == []


def test_cap_quantity_non_binding_records_nothing():
    """请求金额未超上限 → 不缩量、无事件。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 100, price="100"), acc, None,
        max_order_amount=Decimal("20000"),
    )
    assert out == 100
    assert r.drain() == []


def test_cap_quantity_below_one_lot_rejects():
    """上限买不够 1 手（5000 元/价 100 → 0 整手）→ 拒单 + order_amount_cap reject。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 300, price="100"), acc, None,
        max_order_amount=Decimal("5000"),
    )
    assert out is None
    ev = _find(r.drain(), "order_amount_cap")
    assert ev is not None
    assert ev.layer == "capital_gate" and ev.action == "reject"
    assert ev.final_qty == 0
    assert "单笔最大金额" in ev.message


def test_cap_quantity_single_open_budget_allows_tolerance_boundary():
    """成交额恰为预算1.5倍时不缩量，避免正常跳空/整手误差被误伤。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 150, price="100"), acc, None,
        single_open_budget=Decimal("10000"),
    )
    assert out == 150
    assert r.drain() == []


def test_cap_quantity_single_open_budget_rejects_below_one_lot():
    """预算容差内不足1手时，在发单前拒单并记录独立预算事件。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("1000000"))
    eng = ExecutionEngine(None, LiveT1Checker(), recorder=r)
    out = eng.cap_quantity(
        _order(TradeType.BUY, 300, price="100"), acc, None,
        single_open_budget=Decimal("5000"),
    )
    assert out is None
    ev = _find(r.drain(), "single_open_budget_guard")
    assert ev is not None and ev.action == "reject"
    assert ev.param_value == 5000.0 and ev.final_qty == 0


def test_cap_quantity_sell_path_ignores_amount_cap():
    """仅 BUY 生效：SELL 不受金额上限约束。"""
    r = DecisionRecorder()
    acc = Account(initial_capital=Decimal("0"))
    t1 = LiveT1Checker()
    t1.set_available_map({"000001.SZ": 500})
    eng = ExecutionEngine(None, t1, recorder=r)
    from core.engine.position import Position
    position = Position("000001.SZ")
    position.quantity = 1000
    out = eng.cap_quantity(
        _order(TradeType.SELL, 500, price="100"), acc, position,
        max_order_amount=Decimal("20000"),
    )
    assert out == 500  # T+1 可卖充足，全量卖出
    assert r.drain() == []  # 卖出无金额事件


def test_execute_forwards_amount_cap_to_cap_quantity():
    """execute（回测 apply=True 路径）透传 max_order_amount：300 股 → 200 股成交。"""
    acc = Account(initial_capital=Decimal("1000000"))
    pos = None
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("100")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker())
    order = _order(TradeType.BUY, 300, price="100")
    trade = eng.execute(order, acc, pos, max_order_amount=Decimal("20000"))
    assert trade is not None
    assert trade.quantity == 200
    assert order.quantity == 200


# ---------------------------------------------------------------------------
# 成交端金额复核（2026-12-08）：单笔上限 / 单仓预算按**实际成交价**重算
#   背景：审批段用信号 bar 价定量，T+1 开盘跳空或顺延后成交价上移即可越上限
#   （实证：4007 笔买入中 345 笔 >60 万，最大 69.41 万；单笔占净值 14.71% 的
#   异常大单是 4% 预算的 3.68 倍）。
# ---------------------------------------------------------------------------
def test_execute_fill_price_cap_shrinks_when_open_gaps_up():
    """信号价 10 定量 3000 股（=3 万上限），开盘 13 成交额 3.9 万 → 缩至 2300 股。"""
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("13")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 3000, price="10")
    trade = eng.execute(order, acc, None, max_order_amount=Decimal("30000"))
    assert trade is not None
    assert trade.quantity == 2300
    assert order.quantity == 2300
    assert trade.amount <= Decimal("30000")
    ev = _find(r.drain(), "order_amount_cap")
    assert ev is not None and ev.action == "shrink"
    assert ev.param_name == "max_order_amount" and ev.final_qty == 2300
    assert "成交端" in ev.message


def test_same_order_shrunk_at_approval_and_fill_counts_once():
    """审批 4000→3000、成交 3000→2300：两条事件，但唯一命中订单数只能是 1。"""
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("13")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 4000, price="10")
    trade = eng.execute(order, acc, None, max_order_amount=Decimal("30000"))
    assert trade is not None and trade.quantity == 2300
    events = [e for e in r.drain() if e.gate == "order_amount_cap"]
    assert len(events) == 2
    assert eng.stats["buy_orders"] == 1
    assert eng.stats["amount_cap_hits"] == 1
    assert eng.stats.get("single_open_budget_hits", 0) == 0


def test_fill_reject_and_budget_guard_have_separate_unique_counters():
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("13")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 3000, price="10")
    assert eng.execute(order, acc, None, max_order_amount=Decimal("1000")) is None
    assert eng.stats["amount_cap_hits"] == 1

    budget_dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("20")})
    budget_engine = ExecutionEngine(budget_dispatcher, LiveT1Checker(), recorder=DecisionRecorder())
    budget_order = _order(TradeType.BUY, 2000, price="10")
    trade = budget_engine.execute(
        budget_order, acc, None, single_open_budget=Decimal("20000"))
    # 触发线 1.5×预算=3万，成交额4万触发；缩量目标=预算2万 → 20000/20=1000 股
    assert trade is not None and trade.quantity == 1000
    assert budget_engine.stats.get("amount_cap_hits", 0) == 0
    assert budget_engine.stats["single_open_budget_hits"] == 1


def test_execute_fill_price_cap_rejects_when_cap_buys_below_one_lot():
    """上限 1000 元、开盘 13 → 上限内不足 1 手，成交端拒单（返回 None）。"""
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("13")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 3000, price="10")
    trade = eng.execute(order, acc, None, max_order_amount=Decimal("1000"))
    assert trade is None
    ev = [e for e in r.drain()
          if e.gate == "order_amount_cap" and e.action == "reject"]
    assert ev and ev[0].final_qty == 0 and "成交端" in ev[0].message


def test_execute_single_open_budget_guard_resizes_stale_price_basis():
    """单仓预算 2 万：触发线 1.5×预算=3万；成交价 20 成交额 4 万>3万触发，按预算 2 万重定 → 1000 股。"""
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("20")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 2000, price="10")
    trade = eng.execute(order, acc, None, single_open_budget=Decimal("20000"))
    assert trade is not None
    assert trade.quantity == 1000
    assert order.quantity == 1000
    ev = _find(r.drain(), "single_open_budget_guard")
    assert ev is not None and ev.action == "shrink"
    assert ev.param_name == "single_open_budget" and ev.param_value == 20000.0
    assert ev.final_qty == 1000


def test_execute_single_open_budget_guard_ignores_normal_gap():
    """容差内的小跳空不缩量：预算 2 万、开盘 10.5 → 2.1 万 ≤ 3 万，原样成交。"""
    acc = Account(initial_capital=Decimal("1000000"))
    r = DecisionRecorder()
    dispatcher = SimulatedDispatcher(open_prices={"000001.SZ": Decimal("10.5")})
    eng = ExecutionEngine(dispatcher, LiveT1Checker(), recorder=r)
    order = _order(TradeType.BUY, 2000, price="10")
    trade = eng.execute(order, acc, None, single_open_budget=Decimal("20000"))
    assert trade is not None and trade.quantity == 2000
    assert r.drain() == []


# ---------------------------------------------------------------------------
# StrategyContext 默认 + builder 透传
# ---------------------------------------------------------------------------
def test_strategy_context_amount_cap_default_none():
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
    )
    assert ctx.max_order_amount is None


def test_builder_passes_amount_cap_to_context():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s1 = Strategy(
        portfolio_id=ps.id, name="S1", formula_id=formula_id,
        period="1d", role="independent", max_order_amount=200000.0,
    )
    s2 = Strategy(
        portfolio_id=ps.id, name="S2", formula_id=formula_id,
        period="1d", role="independent",  # None=不限
    )
    db.add_all([s1, s2])
    db.commit()
    port = assemble_portfolio(ps, [s1, s2], db)
    assert port.strategies[0].max_order_amount == Decimal("200000")
    assert port.strategies[1].max_order_amount is None
    db.close()


# ---------------------------------------------------------------------------
# service 序列化 / 创建 / 更新透传
# ---------------------------------------------------------------------------
def test_serialize_strategy_includes_max_order_amount():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id,
        period="1d", role="independent", max_order_amount=200000.0,
    )
    db.add(s)
    db.commit()
    data = serialize_strategy(s)
    assert data["max_order_amount"] == 200000.0
    s.max_order_amount = None
    assert serialize_strategy(s)["max_order_amount"] is None
    db.close()


def test_service_create_update_roundtrip_amount_cap():
    db = _db()
    pool_id, formula_id = _seed(db)
    req = StrategyCreate(max_order_amount=200000.0, **dict(
        name="S", formula_id=formula_id, period="1d", role="independent",
    ))
    data = create_strategy(db, pool_id, req)
    sid = data["id"]
    assert data["max_order_amount"] == 200000.0
    # 未携带该字段 → 现值保留（保护型语义，2026-12-24）
    upd = StrategyCreate(**dict(
        name="S", formula_id=formula_id, period="1d", role="independent",
    ))
    data2 = update_strategy(db, pool_id, sid, upd)
    assert data2["max_order_amount"] == 200000.0
    # 显式携带 → 按值更新
    upd = StrategyCreate(max_order_amount=120000.0, **dict(
        name="S", formula_id=formula_id, period="1d", role="independent",
    ))
    assert update_strategy(db, pool_id, sid, upd)["max_order_amount"] == 120000.0
    db.close()


# ---------------------------------------------------------------------------
# API 校验（None 放行，非 None 须 > 0）
# ---------------------------------------------------------------------------
def _strategy_base(formula_id):
    return dict(name="S", formula_id=formula_id, period="1d", role="independent")


def test_api_rejects_non_positive_max_order_amount():
    db = _db()
    pool_id, formula_id = _seed(db)
    for bad_value in (-0.01, 0):
        bad = StrategyCreate(max_order_amount=bad_value, **_strategy_base(formula_id))
        msg = _validate_strategy(bad, db, pool_id)
        assert msg is not None and "单笔最大金额须大于 0" in msg, (bad_value, msg)
    db.close()


def test_api_accepts_none_and_positive_max_order_amount():
    db = _db()
    pool_id, formula_id = _seed(db)
    ok_none = StrategyCreate(**_strategy_base(formula_id))
    assert _validate_strategy(ok_none, db, pool_id) is None
    ok_pos = StrategyCreate(max_order_amount=200000.0, **_strategy_base(formula_id))
    assert _validate_strategy(ok_pos, db, pool_id) is None
    db.close()


# ---------------------------------------------------------------------------
# 单笔权益比例上限（max_order_pct_equity，2026-12-05）
#   背景：绝对金额不随净值变化 → 净值超「金额/单仓比例」后单笔被永久锁死；
#   取消金额又会按单仓比例随复利无限放大。比例档让单笔上限等比伸缩。
# ---------------------------------------------------------------------------
def _portfolio_with_pct(db, *, pct=0.02, amount=None,
                        initial="1000000", equity_cap=None, capital_ratio=1.0):
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal(initial),
        position_sizing="dynamic", equity_cap=equity_cap,
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id, period="1d",
        role="independent", capital_ratio=capital_ratio, single_open_ratio=0.1,
        max_order_amount=amount, max_order_pct_equity=pct,
    )
    db.add(s)
    db.commit()
    return assemble_portfolio(ps, [s], db), formula_id


def test_context_and_builder_carry_pct():
    db = _db()
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    assert ctx.max_order_pct_equity is None      # 默认不限
    port, _ = _portfolio_with_pct(db)
    assert port.strategies[0].max_order_pct_equity == Decimal("0.02")
    db.close()


def test_exposure_kwargs_pct_scales_with_equity():
    """比例档 = 比例 × 策略资金（capital_ratio × 动态净值）→ 净值翻倍，上限同步翻倍。"""
    db = _db()
    port, _ = _portfolio_with_pct(db, pct=0.02, capital_ratio=1.0)
    ctx = port.strategies[0]
    from core.engine.backtest_engine import BacktestEngine
    eng = BacktestEngine()

    port._bar_equity = Decimal("1000000")
    assert eng._exposure_kwargs(port, ctx)["max_order_amount"] == Decimal("20000")
    port._bar_equity = Decimal("3000000")      # 复利后净值 3 倍
    assert eng._exposure_kwargs(port, ctx)["max_order_amount"] == Decimal("60000")
    db.close()


def test_exposure_kwargs_pct_takes_min_with_absolute_amount():
    """比例档与绝对金额共存 → 取小：净值小时绝对额 binding，净值大时比例档 binding。"""
    db = _db()
    port, _ = _portfolio_with_pct(db, pct=0.02, amount=30000.0)
    ctx = port.strategies[0]
    from core.engine.backtest_engine import BacktestEngine
    eng = BacktestEngine()

    port._bar_equity = Decimal("1000000")      # 比例档 2 万 < 3 万 → 2 万
    assert eng._exposure_kwargs(port, ctx)["max_order_amount"] == Decimal("20000")
    port._bar_equity = Decimal("5000000")      # 比例档 10 万 > 3 万 → 3 万
    assert eng._exposure_kwargs(port, ctx)["max_order_amount"] == Decimal("30000")
    db.close()


def test_exposure_kwargs_pct_respects_equity_cap():
    """equity_cap 是比例档的基数封顶：净值超过 cap 后不再放大。"""
    db = _db()
    port, _ = _portfolio_with_pct(db, pct=0.02, equity_cap=Decimal("500000"))
    ctx = port.strategies[0]
    from core.engine.backtest_engine import BacktestEngine
    eng = BacktestEngine()
    port._bar_equity = Decimal("8000000")
    assert eng._exposure_kwargs(port, ctx)["max_order_amount"] == Decimal("10000")
    db.close()


def test_exposure_kwargs_carries_single_open_budget():
    """单仓预算随 _exposure_kwargs 透传：single_open_ratio × 策略资金（2026-12-08）。"""
    db = _db()
    port, _ = _portfolio_with_pct(db, pct=0.02, capital_ratio=1.0)
    ctx = port.strategies[0]
    from core.engine.backtest_engine import BacktestEngine
    eng = BacktestEngine()
    port._bar_equity = Decimal("1000000")
    kwargs = eng._exposure_kwargs(port, ctx)
    assert kwargs["single_open_budget"] == Decimal("0.1") * Decimal("1000000")
    db.close()


def test_api_rejects_out_of_range_pct():
    db = _db()
    pool_id, formula_id = _seed(db)
    for bad in (0, -0.01, 1.5):
        req = StrategyCreate(max_order_pct_equity=bad, **_strategy_base(formula_id))
        msg = _validate_strategy(req, db, pool_id)
        assert msg is not None and "单笔权益比例上限须在 (0,1]" in msg, (bad, msg)
    ok = StrategyCreate(max_order_pct_equity=0.05, **_strategy_base(formula_id))
    assert _validate_strategy(ok, db, pool_id) is None
    db.close()


def test_service_roundtrip_pct():
    db = _db()
    pool_id, formula_id = _seed(db)
    req = StrategyCreate(max_order_pct_equity=0.05, **dict(
        name="S", formula_id=formula_id, period="1d", role="independent"))
    data = create_strategy(db, pool_id, req)
    assert data["max_order_pct_equity"] == 0.05
    sid = data["id"]
    # 未携带该字段 → 现值保留（保护型语义，2026-12-24）
    upd = StrategyCreate(**dict(
        name="S", formula_id=formula_id, period="1d", role="independent"))
    assert update_strategy(db, pool_id, sid, upd)["max_order_pct_equity"] == 0.05
    # 显式携带 → 按值更新
    upd = StrategyCreate(max_order_pct_equity=0.02, **dict(
        name="S", formula_id=formula_id, period="1d", role="independent"))
    assert update_strategy(db, pool_id, sid, upd)["max_order_pct_equity"] == 0.02
    db.close()
