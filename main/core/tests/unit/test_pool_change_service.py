"""股票池成分变更检测（pool_change_v1）单测。"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base, PoolChangeLog, StockPool, StockPoolStock
from core.services import pool_change_service as svc


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _mk_pool(db, code="TQCS"):
    p = StockPool(code=code, name=code)
    db.add(p)
    db.flush()
    return p


def _set_stocks(db, pool_id, codes):
    db.query(StockPoolStock).filter_by(pool_id=pool_id).delete()
    for c in codes:
        db.add(StockPoolStock(pool_id=pool_id, stock_code=c))
    db.commit()


def _sync(db, pool_id, codes, source="sync"):
    """模拟真实同步时序：替换成分表前先算 diff，之后再全量替换。"""
    result = svc.record_change(db, pool_id, codes, source=source)
    _set_stocks(db, pool_id, codes)
    return result


def test_digest_is_order_independent_and_stable():
    assert svc.compute_digest(["600000.SH", "000001.SZ"]) == \
           svc.compute_digest(["000001.SZ", "600000.SH"])
    assert svc.compute_digest(["000001.SZ"]) != svc.compute_digest(["000001.SZ", "600000.SH"])


def test_first_sync_records_baseline_with_change_log(db):
    p = _mk_pool(db)
    result = _sync(db, p.id, ["600000.SH", "000001.SZ"])
    assert result["changed"] is True
    assert result["version"] == 1
    assert result["added"] == ["000001.SZ", "600000.SH"]
    assert result["removed"] == []
    db.refresh(p)
    assert p.member_version == 1
    assert len(p.member_digest) == 64
    assert db.query(PoolChangeLog).count() == 1


def test_second_sync_no_change_is_noop(db):
    p = _mk_pool(db)
    _sync(db, p.id, ["600000.SH", "000001.SZ"])
    before_version = p.member_version
    result = _sync(db, p.id, ["000001.SZ", "600000.SH"])
    assert result["changed"] is False
    assert result["version"] == before_version
    assert db.query(PoolChangeLog).count() == 1  # 无变化零写入


def test_added_and_removed_diff(db):
    p = _mk_pool(db)
    _sync(db, p.id, ["A", "B", "C"])
    result = _sync(db, p.id, ["B", "C", "D"])
    assert result["changed"] is True
    assert result["added"] == ["D"]
    assert result["removed"] == ["A"]
    log = db.query(PoolChangeLog).order_by(PoolChangeLog.id.desc()).first()
    assert log.count_before == 3 and log.count_after == 3
    assert log.version == 2


def test_version_increments_monotonically(db):
    p = _mk_pool(db)
    for codes in (["A"], ["A", "B"], ["B"], []):
        _sync(db, p.id, codes)
    db.refresh(p)
    assert p.member_version == 4  # 空池也算一次有效变更
    logs = db.query(PoolChangeLog).order_by(PoolChangeLog.id).all()
    assert [x.version for x in logs] == [1, 2, 3, 4]


def test_legacy_null_digest_same_members_only_initializes_baseline(db):
    """已有成分但缺指纹的老池，同成分重同步不得制造空版本和空日志。"""
    p = _mk_pool(db)
    _set_stocks(db, p.id, ["A", "B"])
    result = svc.record_change(db, p.id, ["B", "A"], source="sync")
    db.commit()
    db.refresh(p)
    assert result["changed"] is False and result["version"] == 0
    assert result["added"] == [] and result["removed"] == []
    assert result["count_before"] == result["count_after"] == 2
    assert p.member_digest == svc.compute_digest(["A", "B"])
    assert p.member_version == 0
    assert db.query(PoolChangeLog).count() == 0


def test_get_change_history_newest_first_and_source(db):
    p = _mk_pool(db)
    _sync(db, p.id, ["A"], source="sync")
    _sync(db, p.id, ["A", "B"], source="index_sync")
    rows = svc.get_change_history(db, p.id, limit=10)
    assert len(rows) == 2
    assert rows[0]["version"] == 2
    assert rows[0]["source"] == "index_sync"
    assert rows[0]["added"] == ["B"]


def test_empty_codes_yields_empty_digest_not_none(db):
    p = _mk_pool(db)
    result = _sync(db, p.id, [])
    assert result["changed"] is True
    db.refresh(p)
    assert p.member_digest == svc.compute_digest([])


def test_baseline_writes_digest_without_change_log(db):
    p = _mk_pool(db)
    result = svc.record_change(db, p.id, ["A", "B"], source="baseline", baseline=True)
    assert result["changed"] is True
    db.commit()
    db.refresh(p)
    assert p.member_version == 1
    assert p.member_digest == svc.compute_digest(["A", "B"])
    assert db.query(PoolChangeLog).count() == 0  # 基线不写历史
