"""股票池成分 / PIT 成员区间一致性（2026-12-22）。

覆盖：
- 池里有票但没有任何开放区间 → 以快照成员为证据补齐（不早于历史区间、不落到未来）；
- 同步写区间时按快照证据（最早出现日）开区间，而不是统一按同步日；
- 只读一致性检查能报出这类差异（供启动期告警），且检查本身不写库。
"""
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, StockPool, StockPoolMembership, StockPoolSnapshot, StockPoolStock,
)
from core.services import stock_pool_service as svc


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _pool(db, code="000926", source="tq_index", codes=("001280.SZ",)):
    p = StockPool(code=code, name=code, source=source)
    db.add(p)
    db.flush()
    for c in codes:
        db.add(StockPoolStock(pool_id=p.id, stock_code=c))
    db.commit()
    return p


def _snapshot(db, pool_id, day, codes):
    db.add(StockPoolSnapshot(
        pool_id=pool_id, snapshot_date=day,
        stock_codes=[{"stock_code": c, "stock_name": ""} for c in codes]))
    db.commit()


def test_backfill_uses_earliest_snapshot_evidence(db):
    """当前成分缺区间 → 按最早快照日补齐（不是「今天」），历史 PIT 才不失真。"""
    p = _pool(db, codes=("600000.SH", "001280.SZ"))
    _snapshot(db, p.id, date(2024, 5, 31), ["600000.SH", "001280.SZ"])
    _snapshot(db, p.id, date(2026, 11, 28), ["600000.SH", "001280.SZ"])
    db.add(StockPoolMembership(pool_id=p.id, stock_code="600000.SH",
                               effective_from=date(2024, 1, 1),
                               effective_to=None, source="index_sync"))
    db.commit()

    result = svc.backfill_open_memberships(db, pool_ids=[p.id], day=date(2026, 12, 18))
    db.commit()

    assert result["added"] == 1
    row = (db.query(StockPoolMembership)
           .filter_by(pool_id=p.id, stock_code="001280.SZ").one())
    assert row.effective_from == date(2024, 5, 31)
    assert row.effective_to is None
    assert row.source == "backfill"


def test_sync_memberships_uses_earliest_snapshot_evidence(db):
    """同步新开区间按「最早快照日」而不是同步日（老库补区间不失真）。"""
    p = _pool(db, codes=())
    _snapshot(db, p.id, date(2024, 5, 31), ["001280.SZ"])
    _snapshot(db, p.id, date(2026, 11, 28), ["001280.SZ"])

    out = svc.sync_memberships(db, p.id, ["001280.SZ"], source="index_sync",
                               day=date(2026, 12, 18))
    db.commit()

    assert out["added"] == 1
    row = (db.query(StockPoolMembership)
           .filter_by(pool_id=p.id, stock_code="001280.SZ").one())
    assert row.effective_from == date(2024, 5, 31)
    assert row.effective_to is None
    assert row.source == "index_sync"


def test_backfill_avoids_overlap_and_future_start(db):
    """既有已关闭区间不得被新开区间重叠；起始日也不得落到未来。"""
    p = _pool(db)
    _snapshot(db, p.id, date(2024, 5, 31), ["001280.SZ"])
    db.add(StockPoolMembership(pool_id=p.id, stock_code="001280.SZ",
                               effective_from=date(2024, 1, 1),
                               effective_to=date(2026, 12, 1), source="index_sync"))
    db.commit()

    svc.backfill_open_memberships(db, pool_ids=[p.id], day=date(2026, 12, 10))
    db.commit()

    rows = (db.query(StockPoolMembership)
            .filter_by(pool_id=p.id, stock_code="001280.SZ")
            .order_by(StockPoolMembership.effective_from).all())
    assert len(rows) == 2
    # 与已关闭区间首尾相接：2026-12-01 结束 → 12-02 开始（且不晚于 day）
    assert rows[1].effective_from == date(2026, 12, 2)
    assert rows[1].effective_to is None


def test_membership_consistency_check_is_readonly_and_reports(db, caplog):
    p = _pool(db, codes=("600000.SH", "001280.SZ"))
    db.add(StockPoolMembership(pool_id=p.id, stock_code="600000.SH",
                               effective_from=date(2024, 1, 1),
                               effective_to=None, source="index_sync"))
    db.commit()

    issues = svc.membership_consistency_issues(db)
    assert issues == [{
        "pool_id": p.id, "pool_code": "000926", "pool_name": "000926",
        "current": 2, "missing_count": 1, "samples": ["001280.SZ"],
    }]
    # 只读：检查后仍无该票区间
    assert (db.query(StockPoolMembership)
            .filter_by(pool_id=p.id, stock_code="001280.SZ").count()) == 0

    with caplog.at_level("WARNING"):
        svc.startup_membership_consistency_check(session_factory=lambda: db)
    assert any("001280.SZ" in r.getMessage() and "无开放区间" in r.getMessage()
               for r in caplog.records)
