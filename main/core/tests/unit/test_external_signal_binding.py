"""XB 外部信号显式绑定：引擎注入口径 + 会话内唯一性 + 预览口径。

覆盖（每条都带「未配置绑定时与改前一致」的对照）：
- 绑定命中 → 委托归属绑定策略（order.strategy_id 正确，卖出侧子策略风控可管）；
- 未命中 → 「未绑定公式」告警 + 可用绑定清单，不产生委托；
- 绑定模式只认 external 策略（同名 TQ 策略不再被文件信号注入）；
- 方向 v1 只有买入语义：REDUCE/CLOSE 配置被忽略（卖出一律走子策略风控）；
- 会话内同一公式名重复绑定 → 保存拒绝 + 别名提示；
- 预览未命中给 unbound_formula（区别于 formula_mismatch）。
"""
from datetime import datetime
from decimal import Decimal

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.bar_poller import BarPoller
from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
from core.engine.live_engine import LiveEngine
from core.engine.live.external_binding import (
    external_formula_signal_error,
)
from core.engine.live.external_signal_source import (
    PREVIEW_UNBOUND_FORMULA, preview_signal_text,
)
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import (
    Base, Formula, LiveOrder, LiveSession, LiveSessionPortfolio,
    PortfolioStrategy, StockPool, Strategy,
)
from core.services import live_service
from tq_iquant_shared.constants import SignalType


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionLocal, engine


class _Recorder:
    def __init__(self):
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == "/order":
            return httpx.Response(200, json={"ok": True})
        if path == "/ping":
            return httpx.Response(200, json={"ok": True})
        if path == "/positions":
            return httpx.Response(200, json={"ok": True, "data": []})
        return httpx.Response(404, json={"ok": False, "error": "unknown"})


def _ctx(strategy_id=1, signal_source="internal_formula", formula_name="短线突击",
         signals=None):
    ctx = StrategyContext(
        strategy_id=strategy_id, period="1m",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("0.1"),
    )
    ctx.formula_signals = signals or [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN,
         "trigger_value": 1},
    ]
    ctx.formula_name = formula_name
    ctx.signal_source = signal_source
    ctx.stock_pool = {"600000.SH"}
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.03"),
        take_profit_ratio=Decimal("0.06"),
        trailing_stop_ratio=Decimal("0"),
    )
    return ctx


def _portfolio(ctx, portfolio_id=1):
    pm = PortfolioRiskManager(
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(
        portfolio_id=portfolio_id, initial_capital=Decimal("100000"),
        risk_manager=pm)
    port.strategies.append(ctx)
    return port


def _engine(tmp_path, factory, portfolios):
    rec = _Recorder()
    disp = HttpBridgeDispatcher(
        base_url="http://127.0.0.1:8790",
        client=httpx.Client(transport=httpx.MockTransport(rec.handler)))
    path = tmp_path / "BDXH.txt"
    path.write_text("", encoding="gbk")
    return LiveEngine(
        session_id=1, portfolios=portfolios, dispatcher=disp,
        bar_poller=BarPoller(disp, ["600000.SH"], period="1m", count=10),
        db_session_factory=factory, signal_file_path=str(path),
        formula_by_strategy={ctx.strategy_id: ctx.formula_name
                             for p in portfolios for ctx in p.strategies})


def _orders(factory):
    db = factory()
    try:
        return db.query(LiveOrder).order_by(LiveOrder.id).all()
    finally:
        db.close()


def _sig(formula="短线突击", code="600000"):
    return {
        "code": code, "name": "浦发银行",
        "time": datetime(2026, 11, 20, 9, 50),
        "price": Decimal("9.30"), "formula_name": formula,
    }


def test_binding_injection_owns_strategy(tmp_path):
    """绑定命中 → 委托 strategy_id = 绑定策略（卖出侧子策略风控才管得到）。"""
    factory, _ = _db_factory()
    ext = _ctx(signal_source="external_file")
    eng = _engine(tmp_path, factory, [_portfolio(ext)])

    res = eng._process_external_signal(_sig())

    assert res["status"] == "injected"
    orders = _orders(factory)
    assert len(orders) == 1
    assert orders[0].strategy_id == ext.strategy_id
    assert orders[0].trade_type == "buy"


def test_binding_unbound_formula_warns_without_order(tmp_path):
    """文件公式名未命中任何绑定 → 「未绑定公式」告警（带可用绑定），不下单。"""
    factory, _ = _db_factory()
    ext = _ctx(signal_source="external_file")
    eng = _engine(tmp_path, factory, [_portfolio(ext)])

    res = eng._process_external_signal(_sig(formula="别的公式"))

    assert res["status"] == "unbound"
    assert "未绑定" in res["reason"]
    assert "短线突击" in res["reason"]
    assert _orders(factory) == []
    # 每公式每交易日只告警一次（节流集合已占位）
    assert any(key[0] == "别的公式" for key in eng._ext_unbound_noted)


def test_binding_mode_ignores_non_external_strategy(tmp_path):
    """绑定模式只认 external 策略：同名 TQ 策略不再被文件信号注入。"""
    factory, _ = _db_factory()
    ext = _ctx(strategy_id=1, signal_source="external_file")
    tq = _ctx(strategy_id=2, signal_source="internal_formula")
    eng = _engine(tmp_path, factory,
                  [_portfolio(ext, 1), _portfolio(tq, 2)])

    res = eng._process_external_signal(_sig())

    assert res["status"] == "injected"
    orders = _orders(factory)
    assert [o.strategy_id for o in orders] == [ext.strategy_id]


def test_binding_ignores_sell_signal_config(tmp_path):
    """方向 v1 只有买入语义：REDUCE/CLOSE 配置忽略（卖出一律走子策略风控）。"""
    factory, _ = _db_factory()
    ext = _ctx(signal_source="external_file", signals=[
        {"signal_name": "close_sig", "signal_type": SignalType.CLOSE,
         "trigger_value": 1},
    ])
    eng = _engine(tmp_path, factory, [_portfolio(ext)])

    res = eng._process_external_signal(_sig())

    assert res["status"] == "gate_blocked"
    assert _orders(factory) == []
    assert (ext.strategy_id, "sell") in eng._ext_binding_sell_noted


def test_unbound_session_keeps_legacy_behavior(tmp_path):
    """关闭态对照：没有 external 绑定的会话，注入行为与改动前逐字一致。"""
    factory, _ = _db_factory()
    ctx = _ctx(signal_source="internal_formula")
    eng = _engine(tmp_path, factory, [_portfolio(ctx)])

    res = eng._process_external_signal(_sig())

    assert res["status"] == "injected"
    assert [o.strategy_id for o in _orders(factory)] == [ctx.strategy_id]


# ---------------------------------------------------------------------------
# 会话内唯一性 + 绑定摘要
# ---------------------------------------------------------------------------
def _seed_session(db, *, external_count=1):
    pool = StockPool(code="P", name="p", source="custom")
    db.add(pool)
    db.flush()
    ps = PortfolioStrategy(name="ps", stock_pool_id=pool.id)
    db.add(ps)
    db.flush()
    for i in range(external_count):
        f = Formula(name="短线突击" if i == 0 else "动量",
                    content="", engine="external")
        db.add(f)
        db.flush()
        db.add(Strategy(
            portfolio_id=ps.id, name="绑定策略%d" % i, formula_id=f.id,
            period="1m", role="independent"))
    db.flush()
    session = LiveSession(name="s", mode="live", status="stopped", engine="tdx")
    db.add(session)
    db.flush()
    db.add(LiveSessionPortfolio(
        session_id=session.id, portfolio_strategy_id=ps.id))
    db.commit()
    return ps, session


def test_external_binding_conflict_rejects_duplicate_formula(db_session):
    """同一会话内同一公式名挂两个策略 → 拒绝保存 + 别名提示。"""
    ps, _ = _seed_session(db_session, external_count=2)
    f = Formula(name="短线突击", content="", engine="external")
    db_session.add(f)
    db_session.flush()
    db_session.add(Strategy(
        portfolio_id=ps.id, name="第二绑定", formula_id=f.id,
        period="1m", role="independent"))
    db_session.commit()

    msg = live_service.external_binding_conflict(db_session, [ps.id])

    assert msg is not None
    assert "短线突击" in msg
    assert "别名" in msg


def test_external_binding_conflict_none_when_unique(db_session):
    """未配置绑定/仅一条绑定 → 放行（默认路径不受影响）。"""
    ps, _ = _seed_session(db_session, external_count=1)
    assert live_service.external_binding_conflict(db_session, [ps.id]) is None
    assert live_service.external_binding_conflict(db_session, []) is None


def test_session_external_bindings_summary(db_session):
    """绑定摘要：来源=外部文件 / 方向=buy / 周期取策略周期 / 策略级风控参数。"""
    ps, session = _seed_session(db_session, external_count=1)
    rows = live_service.session_external_bindings(db_session, session.id)

    assert len(rows) == 1
    row = rows[0]
    assert row["formula_name"] == "短线突击"
    assert row["source"] == "external_file"
    assert row["direction"] == "buy"
    assert row["period"] == "1m"
    assert row["label"] == "短线突击[买/1m]"
    assert row["risk"]["stop_loss_ratio"] == 0.05


# ---------------------------------------------------------------------------
# 校验/预览口径
# ---------------------------------------------------------------------------
def test_external_formula_signal_error_buy_only():
    assert external_formula_signal_error(["OPEN"]) is None
    assert external_formula_signal_error(["ADD"]) is None
    msg = external_formula_signal_error(["CLOSE"])
    assert msg and "买入语义" in msg
    assert external_formula_signal_error([]) is not None


def test_preview_unbound_formula_has_binding_list():
    """预览：绑定存在但行公式未命中 → unbound_formula + 可用绑定清单。"""
    rows = preview_signal_text(
        "600000\t浦发银行\t2026-10-30 09:50\t9.83\t0.10%\t1\t别的公式",
        set(), now=None,
        bindings=[{"formula_name": "短线突击", "direction": "buy",
                   "period": "1m"}])
    assert rows[0]["status"] == PREVIEW_UNBOUND_FORMULA
    assert "可用绑定" in rows[0]["reason"]
    assert "短线突击[买/1m]" in rows[0]["reason"]


def test_preview_legacy_formula_mismatch_without_binding():
    """关闭态对照：无绑定时预览口径与改前一致（formula_mismatch）。"""
    rows = preview_signal_text(
        "600000\t浦发银行\t2026-10-30 09:50\t9.83\t0.10%\t1\t别的公式",
        {"短线突击"}, now=None)
    assert rows[0]["status"] == "formula_mismatch"
