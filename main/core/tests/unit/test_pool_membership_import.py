"""成分区间导入的解析规则与落库（纯函数 + 内存 SQLite，不依赖 dev.db）。"""

from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base, StockPool, StockPoolMembership
from core.services.pool_membership_import import (
    import_membership_csv, import_memberships, parse_membership_rows,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_parse_open_ended_and_closed():
    rows = [
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04",
         "out_date": "2099-12-31", "quality": "pit_complete"},
        {"index_code": "000905", "code": "000001.SZ", "in_date": "2018-06-11",
         "out_date": "2020-12-14", "quality": "pit_complete"},
    ]
    parsed = parse_membership_rows(rows)
    assert len(parsed["rows"]) == 2
    assert parsed["skipped"] == []
    first = parsed["rows"][0]
    assert first["from"] == date(2016, 1, 4)
    assert first["to"] is None          # 2099 哨兵 → 开放区间
    assert parsed["rows"][1]["to"] == date(2020, 12, 14)


def test_parse_skips_invalid_and_duplicate():
    rows = [
        {"index_code": "000905", "code": "", "in_date": "2016-01-04"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "bad-date"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2020-01-02",
         "out_date": "2019-01-02"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04"},
    ]
    parsed = parse_membership_rows(rows)
    assert len(parsed["rows"]) == 1
    reasons = [s["reason"] for s in parsed["skipped"]]
    assert "缺少 index_code/code/in_date" in reasons
    assert "调出日早于纳入日" in reasons
    assert "重复区间" in reasons


def test_parse_index_code_fallback():
    parsed = parse_membership_rows(
        [{"code": "600000.SH", "in_date": "2016-01-04"}], index_code="000300"
    )
    assert parsed["rows"][0]["index_code"] == "000300"


def test_parse_in_date_only_quality_kept():
    parsed = parse_membership_rows(
        [{"index_code": "399370", "code": "000001.SZ", "in_date": "2010-06-01",
          "out_date": "", "quality": "in_date_only"}]
    )
    assert parsed["rows"][0]["quality"] == "in_date_only"
    assert parsed["rows"][0]["to"] is None


def _seed_pool(db):
    pool = StockPool(code="IDXTEST", name="idx", source="tq_index",
                     index_code="000905")
    db.add(pool)
    db.commit()
    return pool


def test_import_writes_quality_and_import_batch_columns(db):
    """2026-12-24：CSV quality 同时落 note（兼容）与 quality 列；批次落 import_batch。"""
    pool = _seed_pool(db)
    parsed = parse_membership_rows([
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04",
         "out_date": "2099-12-31", "quality": "pit_complete"},
        {"index_code": "000905", "code": "000001.SZ", "in_date": "2018-06-11",
         "out_date": "", "quality": "in_date_only"},
    ])
    stats = import_memberships(db, parsed["rows"], import_batch="000905_members.csv")
    assert stats["000905"]["imported"] == 2

    rows = {m.stock_code: m for m in db.query(StockPoolMembership)
            .filter(StockPoolMembership.pool_id == pool.id).all()}
    assert rows["600000.SH"].quality == "pit_complete"
    assert rows["000001.SZ"].quality == "in_date_only"
    assert {m.import_batch for m in rows.values()} == {"000905_members.csv"}
    # 老口径保留：note 仍写 quality，source 仍是粗粒度 index_history
    assert rows["600000.SH"].note == "pit_complete"
    assert {m.source for m in rows.values()} == {"index_history"}


def test_import_csv_uses_file_name_as_batch_and_updates_existing(db, tmp_path):
    """重复导入同一 (code, in_date)：更新区间/口径，批次跟随最新文件名。"""
    pool = _seed_pool(db)
    csv_path = tmp_path / "000905_members.csv"
    csv_path.write_text(
        "index_code,code,in_date,out_date,quality\n"
        "000905,600000.SH,2016-01-04,2019-01-04,pit_complete\n",
        encoding="utf-8")
    import_membership_csv(db, str(csv_path))

    first = db.query(StockPoolMembership).filter(
        StockPoolMembership.pool_id == pool.id).one()
    assert first.quality == "pit_complete"
    assert first.import_batch == "000905_members.csv"
    assert first.effective_to == date(2019, 1, 4)

    # 同一区间改口径 / 延长区间 → 走更新分支，不新增行
    csv_path.write_text(
        "index_code,code,in_date,out_date,quality\n"
        "000905,600000.SH,2016-01-04,2099-12-31,in_date_only\n",
        encoding="utf-8")
    import_membership_csv(db, str(csv_path))

    rows = db.query(StockPoolMembership).filter(
        StockPoolMembership.pool_id == pool.id).all()
    assert len(rows) == 1
    assert rows[0].quality == "in_date_only"
    assert rows[0].effective_to is None
    assert rows[0].import_batch == "000905_members.csv"


# ---------------------------------------------------------------------------
# 逐期行数校验 + replace_snapshot 默认不删增量（2026-12-25）
# ---------------------------------------------------------------------------

def _rows(index_code: str, day: date, n: int, prefix: str = "6") -> list:
    return [{"index_code": index_code, "code": f"{prefix}{i:05d}.SH",
             "from": day, "to": None, "quality": None} for i in range(n)]


def _seed_nominal_pool(db, member_count: int = 500):
    pool = StockPool(code="IDXG", name="idx", source="tq_index",
                     index_code="000905", member_count=member_count)
    db.add(pool)
    db.commit()
    return pool


def test_period_row_guard_rejects_truncated_period(db):
    """某期行数远低于名义成分数 → 整期拒绝，其它期照常导入。"""
    pool = _seed_nominal_pool(db, 500)
    full = _rows("000905", date(2020, 1, 2), 500)
    truncated = _rows("000905", date(2020, 6, 1), 25, prefix="0")

    stats = import_memberships(db, full + truncated)

    assert stats["000905"]["imported"] == 500
    rejected = stats["000905"]["rejected_periods"]
    assert rejected[0]["period"] == "2020-06-01"
    assert rejected[0]["rows"] == 25
    assert "500" in rejected[0]["reason"]
    # 被拒期次一行没写
    assert (db.query(StockPoolMembership)
            .filter(StockPoolMembership.pool_id == pool.id,
                    StockPoolMembership.effective_from == date(2020, 6, 1))
            .count()) == 0


def test_period_row_guard_rejects_oversized_period(db):
    """某期行数高于名义×105% 同样整期拒绝（脏文件/重复行合并异常）。"""
    pool = _seed_nominal_pool(db, 100)

    stats = import_memberships(db, _rows("000905", date(2020, 1, 2), 130))

    assert stats["000905"]["rejected"] is True
    assert stats["000905"]["imported"] == 0
    assert db.query(StockPoolMembership).filter_by(pool_id=pool.id).count() == 0


def test_all_periods_rejected_keeps_snapshot_rows(db):
    """整批被拒时不删 index_sync 增量行（不会因为一次坏文件把增量段清空）。"""
    pool = _seed_nominal_pool(db, 500)
    db.add(StockPoolMembership(pool_id=pool.id, stock_code="600000.SH",
                               effective_from=date(2026, 12, 1),
                               effective_to=None, source="index_sync"))
    db.commit()

    stats = import_memberships(
        db, _rows("000905", date(2020, 1, 2), 3), replace_snapshot=True)

    assert stats["000905"]["rejected"] is True
    assert (db.query(StockPoolMembership)
            .filter_by(pool_id=pool.id, source="index_sync").count()) == 1


def test_replace_snapshot_default_false_keeps_increment_rows(db):
    """默认不删增量行；显式 replace_snapshot=True 只删 index_snapshot/index_sync。"""
    pool = _seed_nominal_pool(db, 2)
    for i, source in enumerate(("index_sync", "index_snapshot", "manual",
                                "backfill")):
        db.add(StockPoolMembership(
            pool_id=pool.id, stock_code=f"60001{i}.SH",
            effective_from=date(2026, 12, 1), effective_to=None,
            source=source))
    db.commit()

    import_memberships(db, _rows("000905", date(2020, 1, 2), 2))
    sources = {m.source for m in db.query(StockPoolMembership)
               .filter_by(pool_id=pool.id).all()}
    assert {"index_sync", "index_snapshot", "manual", "backfill",
            "index_history"} <= sources

    import_memberships(db, _rows("000905", date(2020, 1, 2), 2),
                       replace_snapshot=True)
    sources = {m.source for m in db.query(StockPoolMembership)
               .filter_by(pool_id=pool.id).all()}
    assert "index_sync" not in sources and "index_snapshot" not in sources
    assert {"manual", "backfill", "index_history"} <= sources

