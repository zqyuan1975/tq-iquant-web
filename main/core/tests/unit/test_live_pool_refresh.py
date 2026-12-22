"""实盘运行中成分热更新（pool_change_v1）聚焦用例。

覆盖：
- digest 未变 → 零操作（不重查成分、不写事件）；
- digest 变了 → 更新组合内存池 + 策略 ctx.stock_pool + bar_poller.add_codes + 落事件；
- 剔除票：只从 stock_pool 移除（拦新开仓），不涉及持仓（卖出侧语义不变）；
- 读库异常 → 保持上一轮内存池（fail-safe）。
"""
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine import live_engine as le
from core.engine.pool_timeline import build_pool_timeline
from core.models import Base, StockPool, StockPoolMembership, StockPoolStock
from core.services.pool_change_service import compute_digest


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _mk_pool(db, code="P1", codes=("600000.SH",)):
    p = StockPool(code=code, name=code, member_digest=compute_digest(codes))
    db.add(p)
    db.flush()
    for c in codes:
        db.add(StockPoolStock(pool_id=p.id, stock_code=c))
    db.commit()
    return p


class _FakePoller:
    def __init__(self):
        self.added = []
    def add_codes(self, codes):
        self.added.extend(codes)


def _engine(db, port_pool_ids, strategy_pool_ids, digests, poller,
            portfolios, written=None):
    """构造最小引擎替身：digest provider 可注入，避免真实 query 链。"""
    eng = SimpleNamespace(
        session_id=7,
        _db_session_factory=lambda: db,
        _pool_codes_by_portfolio={1: {"600000.SH"}},
        _pool_digest_snapshot=(dict(digests) if digests is not None else None),
        _bar_poller=poller,
        ctx=SimpleNamespace(portfolios=portfolios),
        _emit=(lambda event_type, payload: written.append((event_type, payload))) if written is not None else (lambda event_type, payload: None),
        _port_pool_ids=port_pool_ids,
        _strategy_pool_ids=strategy_pool_ids,
    )
    return eng


def test_no_change_is_noop(db):
    pool = _mk_pool(db, codes=("600000.SH",))
    poller = _FakePoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool={"600000.SH"})
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: compute_digest(["600000.SH"])}, poller, [port])
    le.LiveEngine._refresh_pool_codes(eng)
    assert poller.added == []
    assert strat_ctx.stock_pool == {"600000.SH"}


def test_digest_change_updates_pool_ctx_and_subscription(db):
    old_codes = ("600000.SH",)
    new_codes = ("600000.SH", "000001.SZ")
    pool = _mk_pool(db, codes=new_codes)  # DB 已是新成分+新 digest
    poller = _FakePoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool=set(old_codes))
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    written = []
    eng = _engine(
        db, {1: pool.id}, {11: pool.id},
        {pool.id: compute_digest(old_codes)}, poller, [port], written)
    le.LiveEngine._refresh_pool_codes(eng)
    assert strat_ctx.stock_pool == set(new_codes)
    assert eng._pool_codes_by_portfolio[1] == set(new_codes)
    assert "000001.SZ" in poller.added
    assert any(ev == "risk" and p.get("rule") == "pool_change" for ev, p in written)
    # 快照更新为最新 digest，下一轮不再触发
    assert eng._pool_digest_snapshot[pool.id] == compute_digest(new_codes)


def test_subscription_failure_keeps_digest_for_next_tick_retry(db):
    """add_codes 失败不得推进指纹；下一轮必须重试，避免新票无行情。"""
    class FlakyPoller(_FakePoller):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def add_codes(self, codes):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("subscription busy")
            super().add_codes(codes)

    old_codes = ("600000.SH",)
    new_codes = ("600000.SH", "000001.SZ")
    pool = _mk_pool(db, codes=new_codes)
    poller = FlakyPoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool=set(old_codes))
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    written = []
    old_digest = compute_digest(old_codes)
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: old_digest}, poller, [port], written)

    le.LiveEngine._refresh_pool_codes(eng)
    assert poller.calls == 1
    assert eng._pool_digest_snapshot[pool.id] == old_digest
    assert written == []

    le.LiveEngine._refresh_pool_codes(eng)
    assert poller.calls == 2 and "000001.SZ" in poller.added
    assert eng._pool_digest_snapshot[pool.id] == compute_digest(new_codes)
    assert len(written) == 1


def test_removed_stock_dropped_from_pool_not_from_positions(db):
    """剔除票：从 stock_pool 移除（不再新开仓），持仓本身不受影响。"""
    old_codes = ("600000.SH", "000001.SZ")
    new_codes = ("600000.SH",)
    pool = _mk_pool(db, codes=new_codes)
    pos = SimpleNamespace(quantity=500)
    strat_ctx = SimpleNamespace(
        strategy_id=11, stock_pool=set(old_codes),
        positions={"000001.SZ": pos})
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: compute_digest(old_codes)}, _FakePoller(), [port])
    le.LiveEngine._refresh_pool_codes(eng)
    assert "000001.SZ" not in strat_ctx.stock_pool
    assert strat_ctx.positions["000001.SZ"] is pos  # 持仓未被动


def test_rebind_pool_hot_switch_without_restart(db):
    """运行中换池（挂接改写组合 stock_pool_id）→ 下一轮 tick 自动切到新池。

    实盘挂的是固定版本池，新一期 = 新池行。若只缓存启动时的池映射、且新池
    不在 digest 基线里，换池就得重启会话才生效（等于链路断开）。
    """
    from core.models import Formula, LiveSessionPortfolio, PortfolioStrategy, Strategy

    old_pool = _mk_pool(db, code="SEL_GROWTH_20261210", codes=("600000.SH",))
    new_pool = _mk_pool(db, code="SEL_GROWTH_20261211", codes=("000001.SZ",))
    ps = PortfolioStrategy(name="ps", stock_pool_id=old_pool.id)
    db.add(ps)
    db.flush()
    formula = Formula(name="open_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    st = Strategy(portfolio_id=ps.id, name="s1", formula_id=formula.id,
                  period="1d", role="master")
    db.add(st)
    db.flush()
    db.add(LiveSessionPortfolio(session_id=7, portfolio_strategy_id=ps.id))
    db.commit()

    poller = _FakePoller()
    ps_id, new_id, sid = ps.id, new_pool.id, st.id
    strat_ctx = SimpleNamespace(strategy_id=sid, stock_pool={"600000.SH"}, positions={})
    port = SimpleNamespace(portfolio_id=ps_id, strategies=[strat_ctx])
    eng = _engine(db, {ps_id: old_pool.id}, {sid: old_pool.id},
                  {old_pool.id: compute_digest(["600000.SH"])}, poller, [port])
    eng._pool_codes_by_portfolio = {ps_id: {"600000.SH"}}

    # 换池：bind_session 只改组合绑定，不重启会话
    ps.stock_pool_id = new_id
    db.commit()

    le.LiveEngine._refresh_pool_codes(eng)

    assert eng._port_pool_ids == {ps_id: new_id}
    assert eng._strategy_pool_ids == {sid: new_id}
    assert strat_ctx.stock_pool == {"000001.SZ"}
    assert eng._pool_codes_by_portfolio[ps_id] == {"000001.SZ"}
    assert "000001.SZ" in poller.added


def test_pit_timeline_rebuilt_and_history_union_kept_for_attribution(db):
    """PIT 组合热更新：新区间放行新票；历史成分仍归本组合但不可买入。"""
    old_codes = ("600000.SH",)
    new_codes = ("600000.SH", "000001.SZ")
    pool = _mk_pool(db, codes=new_codes)  # DB 已是新成分+新 digest
    today = date(2026, 12, 10)
    db.add(StockPoolMembership(pool_id=pool.id, stock_code="600000.SH",
                               effective_from=date(2026, 1, 1), source="sync"))
    db.add(StockPoolMembership(pool_id=pool.id, stock_code="000001.SZ",
                               effective_from=today, source="index_sync"))
    # 历史区间已关闭：只用于归属/订阅，不得进入 ctx.stock_pool
    db.add(StockPoolMembership(pool_id=pool.id, stock_code="300001.SZ",
                               effective_from=date(2025, 1, 1),
                               effective_to=date(2026, 6, 1), source="sync"))
    db.commit()
    old_timeline = build_pool_timeline([{
        "stock_code": "600000.SH", "effective_from": date(2026, 1, 1),
        "effective_to": None,
    }])
    assert not old_timeline.contains("000001.SZ", today)

    poller = _FakePoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool=set(old_codes))
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx],
                           pool_pit_enabled=True, pool_timeline=old_timeline)
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: compute_digest(old_codes)}, poller, [port])
    le.LiveEngine._refresh_pool_codes(eng)

    assert port.pool_timeline is not old_timeline
    assert port.pool_timeline.contains("000001.SZ", today)
    assert port.pool_timeline.contains("600000.SH", today)
    # 归属口径保留历史并集，信号口径只有当前成分
    assert eng._pool_codes_by_portfolio[1] == set(new_codes) | {"300001.SZ"}
    assert strat_ctx.stock_pool == set(new_codes)
    assert "300001.SZ" not in strat_ctx.stock_pool
    assert "000001.SZ" in poller.added and "300001.SZ" in poller.added


def test_strategy_without_own_pool_uses_union_of_portfolio_pools(db):
    """无策略级池的策略取组合池**并集**（与装配期/回测同口径）。

    旧实现回落 pids[0]，多池组合里其余池的成分永远进不了 ctx.stock_pool，
    热更新后该策略的可买域会被静默缩小到第一个池。
    """
    from core.models import (Formula, LiveSessionPortfolio, PortfolioPool,
                             PortfolioStrategy, Strategy)

    p1 = _mk_pool(db, code="P1", codes=("600000.SH",))
    p2 = _mk_pool(db, code="P2", codes=("000001.SZ",))
    ps = PortfolioStrategy(name="ps", stock_pool_id=p1.id)
    db.add(ps)
    db.flush()
    db.add_all([PortfolioPool(portfolio_id=ps.id, pool_id=p1.id),
                PortfolioPool(portfolio_id=ps.id, pool_id=p2.id)])
    formula = Formula(name="open_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    st = Strategy(portfolio_id=ps.id, name="s1", formula_id=formula.id,
                  period="1d", role="master")
    db.add(st)
    db.flush()
    db.add(LiveSessionPortfolio(session_id=7, portfolio_strategy_id=ps.id))
    db.commit()

    poller = _FakePoller()
    ps_id, sid = ps.id, st.id
    strat_ctx = SimpleNamespace(strategy_id=sid, stock_pool={"600000.SH"}, positions={})
    port = SimpleNamespace(portfolio_id=ps_id, strategies=[strat_ctx])
    # p2 的基线 digest 与线上不同 → 本轮必触发变更分支
    eng = _engine(db, {ps_id: [p1.id, p2.id]}, {sid: [p1.id, p2.id]},
                  {p1.id: compute_digest(["600000.SH"]),
                   p2.id: compute_digest(["000002.SZ"])}, poller, [port])
    eng._pool_codes_by_portfolio = {ps_id: {"600000.SH"}}
    le.LiveEngine._refresh_pool_codes(eng)

    assert eng._strategy_pool_ids == {sid: [p1.id, p2.id]}
    assert strat_ctx.stock_pool == {"600000.SH", "000001.SZ"}
    assert eng._pool_codes_by_portfolio[ps_id] == {"600000.SH", "000001.SZ"}
    assert "000001.SZ" in poller.added


def test_pit_timeline_hot_rebuild_includes_selection_intervals(db):
    """热更新重建 PIT 时间线时必须并入序列池区间（与启动/回测同源）。"""
    from core.models import (Formula, LiveSessionPortfolio, PortfolioPool,
                             PortfolioStrategy, Strategy)
    from core.models.selection import SelectionPoolInterval, SelectionScheme
    from core.selection.replay import series_pool_code

    p1 = _mk_pool(db, code="P1", codes=("600000.SH",))
    db.add(SelectionScheme(code="growth", name="成长选股", pool_key="growth"))
    db.flush()
    series = StockPool(code=series_pool_code("growth"), name="成长序列")
    db.add(series)
    db.flush()
    db.add(SelectionPoolInterval(pool_key="growth", code="000002.SZ",
                                 effective_from=date(2024, 4, 30),
                                 effective_to=None, source="backfill"))
    db.add(StockPoolMembership(pool_id=p1.id, stock_code="600000.SH",
                               effective_from=date(2026, 1, 1), source="sync"))
    ps = PortfolioStrategy(name="ps", stock_pool_id=p1.id)
    db.add(ps)
    db.flush()
    db.add_all([PortfolioPool(portfolio_id=ps.id, pool_id=p1.id),
                PortfolioPool(portfolio_id=ps.id, pool_id=series.id)])
    formula = Formula(name="open_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    st = Strategy(portfolio_id=ps.id, name="s1", formula_id=formula.id,
                  period="1d", role="master")
    db.add(st)
    db.flush()
    db.add(LiveSessionPortfolio(session_id=7, portfolio_strategy_id=ps.id))
    db.commit()

    today = date(2026, 12, 10)
    old_timeline = build_pool_timeline([{
        "stock_code": "600000.SH", "effective_from": date(2026, 1, 1),
        "effective_to": None,
    }])
    assert not old_timeline.contains("000002.SZ", today)

    strat_ctx = SimpleNamespace(strategy_id=st.id, stock_pool={"600000.SH"}, positions={})
    port = SimpleNamespace(portfolio_id=ps.id, strategies=[strat_ctx],
                           pool_pit_enabled=True, pool_timeline=old_timeline)
    eng = _engine(db, {ps.id: [p1.id, series.id]},
                  {st.id: [p1.id, series.id]},
                  {p1.id: compute_digest(["600000.SH"]),
                   series.id: compute_digest(["000009.SZ"])}, _FakePoller(), [port])
    le.LiveEngine._refresh_pool_codes(eng)

    assert port.pool_timeline is not old_timeline
    assert port.pool_timeline.contains("000002.SZ", date(2025, 6, 30))
    assert port.pool_timeline.contains("600000.SH", today)


def test_pit_timeline_failure_keeps_last_timeline(db, monkeypatch):
    """重建失败沿用旧时间线，不影响本轮池判定。"""
    old_codes = ("600000.SH",)
    new_codes = ("600000.SH", "000001.SZ")
    pool = _mk_pool(db, codes=new_codes)
    db.commit()
    old_timeline = build_pool_timeline([{
        "stock_code": "600000.SH", "effective_from": date(2026, 1, 1),
        "effective_to": None,
    }])

    import core.engine.pool_timeline as pt

    def _boom(_rows):
        raise RuntimeError("membership db broken")

    monkeypatch.setattr(pt, "build_pool_timeline", _boom)
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool=set(old_codes))
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx],
                           pool_pit_enabled=True, pool_timeline=old_timeline)
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: compute_digest(old_codes)}, _FakePoller(), [port])
    le.LiveEngine._refresh_pool_codes(eng)
    assert port.pool_timeline is old_timeline
    assert strat_ctx.stock_pool == set(new_codes)


def test_db_error_keeps_last_pool(db):
    pool = _mk_pool(db, codes=("600000.SH",))
    poller = _FakePoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool={"600000.SH"})
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    eng = _engine(db, {1: pool.id}, {11: pool.id},
                  {pool.id: compute_digest(["600000.SH"])}, poller, [port])
    eng._db_session_factory = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
    le.LiveEngine._refresh_pool_codes(eng)
    assert strat_ctx.stock_pool == {"600000.SH"}
    assert poller.added == []


def test_first_tick_establishes_baseline_without_false_change(db):
    """首轮只建基线：启动时已有的成分不算变更，不误报、不 emit。"""
    pool = _mk_pool(db, codes=("600000.SH",))
    poller = _FakePoller()
    strat_ctx = SimpleNamespace(strategy_id=11, stock_pool={"600000.SH"})
    port = SimpleNamespace(portfolio_id=1, strategies=[strat_ctx])
    written = []
    eng = _engine(db, {1: pool.id}, {11: pool.id}, None, poller, [port], written)
    le.LiveEngine._refresh_pool_codes(eng)
    assert written == []
    assert eng._pool_digest_snapshot[pool.id] == compute_digest(["600000.SH"])
    assert strat_ctx.stock_pool == {"600000.SH"}
