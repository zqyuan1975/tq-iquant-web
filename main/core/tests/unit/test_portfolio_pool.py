# -*- coding: utf-8 -*-
"""组合多股票池（2026-12-17）：池集合解析 + PIT 区间并集。

核心口径：关联表 portfolio_pools 有行→完整池集合；空表→回落主池（旧行为）。
PIT 不需要新字段——PoolTimeline 以 code 合并区间，多池成员区间自然并集。
"""
from datetime import date

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.engine.pool_timeline import build_pool_timeline as build_timeline_from_rows
from core.models import (
    Base, PortfolioStrategy, StockPool, StockPoolMembership, StockPoolStock,
)
from core.services.backtest_service import build_pool_timeline, _pool_stocks
from core.services.portfolio_pool_service import (
    normalize_pool_ids, portfolio_pool_ids, replace_portfolio_pools,
)


def _db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _mk(db, name="p"):
    ps = PortfolioStrategy(name=name, stock_pool_id=1)
    db.add(ps)
    db.flush()
    return ps


def _pool(db, pid, code):
    db.add(StockPool(id=pid, code=code, name=code))
    db.flush()


def test_normalize_pool_ids_dedupe_and_primary_first():
    assert normalize_pool_ids([3, 1, 3, 2], primary=2) == [2, 3, 1]
    assert normalize_pool_ids(["4", None, "", 4, 5]) == [4, 5]
    assert normalize_pool_ids([], primary=7) == [7]


def test_resolver_falls_back_to_primary_when_no_rows():
    db = _db()
    ps = _mk(db)
    assert portfolio_pool_ids(db, ps) == [1]


def test_resolver_returns_full_set_in_order():
    db = _db()
    _pool(db, 1, "P1")
    _pool(db, 2, "P2")
    _pool(db, 3, "P3")
    ps = _mk(db)
    final = replace_portfolio_pools(db, ps.id, [2, 3, 1])
    assert final == [2, 3, 1]
    assert portfolio_pool_ids(db, ps) == [2, 3, 1]
    # 主池同步为第一项：旧字段只读路径拿到有效池
    assert ps.stock_pool_id == 2


def test_replace_is_idempotent_and_reorderable():
    db = _db()
    for pid in (1, 2, 3):
        _pool(db, pid, f"P{pid}")
    ps = _mk(db)
    replace_portfolio_pools(db, ps.id, [1, 2])
    replace_portfolio_pools(db, ps.id, [3, 1])
    assert portfolio_pool_ids(db, ps) == [3, 1]


def test_pool_stocks_and_composition_union_across_pools():
    """回测选股域 = 所有绑定池的成分并集（去重保序）。"""
    db = _db()
    for pid in (1, 2):
        _pool(db, pid, f"P{pid}")
    ps = _mk(db)
    replace_portfolio_pools(db, ps.id, [2, 1])
    db.add_all([
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolStock(pool_id=2, stock_code="000002.SZ"),
        StockPoolStock(pool_id=2, stock_code="000001.SZ"),
    ])
    db.flush()
    assert set(_pool_stocks(db=db, ps=ps)) == {"000001.SZ", "000002.SZ"}


def test_pit_timeline_unions_intervals_from_multiple_pools():
    """PIT 核心：两池各自一段区间，按 code 合并后同票两段都生效。"""
    db = _db()
    for pid in (1, 2):
        _pool(db, pid, f"P{pid}")
    ps = _mk(db)
    replace_portfolio_pools(db, ps.id, [1, 2])
    db.add_all([
        StockPoolMembership(pool_id=1, stock_code="600000.SH",
                            effective_from=date(2024, 1, 1),
                            effective_to=date(2024, 6, 30)),
        StockPoolMembership(pool_id=2, stock_code="600000.SH",
                            effective_from=date(2024, 7, 1),
                            effective_to=date(2024, 12, 31)),
        StockPoolMembership(pool_id=2, stock_code="000001.SZ",
                            effective_from=date(2024, 1, 1),
                            effective_to=None),
    ])
    db.flush()
    tl = build_pool_timeline(db, ps)
    day = date(2024, 3, 1)
    assert tl.contains("600000.SH", day) is True   # 来自池1
    assert tl.contains("000001.SZ", day) is True   # 来自池2
    assert tl.contains("600000.SH", date(2024, 9, 1)) is True   # 来自池2
    assert tl.contains("600000.SH", date(2025, 1, 1)) is False  # 两段都结束
    assert tl.codes == ("000001.SZ", "600000.SH")


def test_pit_signal_universe_includes_historical_codes_of_all_pools():
    """历史成分（当前成分表已剔除）仍须能取行情/出信号。"""
    db = _db()
    for pid in (1, 2):
        _pool(db, pid, f"P{pid}")
    ps = _mk(db)
    replace_portfolio_pools(db, ps.id, [1, 2])
    db.add_all([
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolMembership(pool_id=2, stock_code="000002.SZ",
                            effective_from=date(2023, 1, 1),
                            effective_to=date(2023, 12, 31)),
    ])
    db.flush()
    codes = _pool_stocks(ps, db, include_historical=True)
    assert set(codes) == {"000001.SZ", "000002.SZ"}
