"""权重快照池增量刷新：digest 驱动、本地文件、不占 TQ 通道。"""
from datetime import date
from pathlib import Path

import polars as pl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, PoolChangeAlert, PoolChangeLog, StockPool, StockPoolMembership,
    StockPoolSnapshot, StockPoolStock,
)
from core.services.pool_change_service import compute_digest
from core.services.snapshot_pool_refresh import (
    BUILTIN_WEIGHT_PARQUET, SNAPSHOT_CODES, SNAPSHOT_POOLS, SnapshotRefreshError,
    find_weight_parquet, read_latest_snapshot, refresh_snapshot_pools,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _preset_small_nominal(db, counts=None):
    """测试口径：先按小截面建池并把名义成分数设为测试值（守卫放行）。

    真实名义值（930955=100 / 000824=100 / 000925=50）下 1–2 只的假快照必然被
    守卫拒绝；守卫本身另有专门用例（test_truncated_snapshot_is_rejected）。
    """
    counts = counts or {"930955": 2, "000824": 1, "000925": 1}
    names = {m["index_code"]: m["name"] for m in SNAPSHOT_POOLS}
    for code, n in counts.items():
        db.add(StockPool(code=code, name=names[code], source="tq_index",
                         index_code=code, dynamic_membership=True,
                         member_count=n))
    db.commit()


def _write(path, snap_day, codes_by_index):
    rows = []
    for idx, codes in codes_by_index.items():
        dataset = idx if "." in idx else f"{idx}.CSI"
        for code in codes:
            rows.append((dataset, snap_day, code))
    # 混一条非 A 股成分，验证只保留 SH/SZ/BJ
    rows.append(("930955.CSI", snap_day, "00700.HK"))
    pl.DataFrame(rows, schema=["index_code", "trade_date", "con_code"],
                 orient="row").write_parquet(str(path))


def _base_fixture(path):
    _write(path, "20261130", {
        "930955": ["600000.SH", "000001.SZ"],
        "000824": ["601398.SH"],
        "000925": ["600519.SH"],
    })


def test_refresh_seeds_three_pools_with_snapshot_day(db, tmp_path):
    path = tmp_path / "index_weight_all.parquet"
    _base_fixture(path)
    _preset_small_nominal(db)

    results = refresh_snapshot_pools(db, parquet_path=str(path))

    assert len(results) == 3
    assert {r["index_code"] for r in results} == set(SNAPSHOT_CODES)
    assert all(r["changed"] and r["version"] == 1 for r in results)
    assert all(r["snapshot_day"] == "2026-11-30" for r in results)
    assert all(r["effective_day"] == "2026-11-30" for r in results)
    assert db.query(StockPool).filter_by(source="tq_index").count() == 3
    assert db.query(StockPoolStock).count() == 4
    assert db.query(StockPoolSnapshot).count() == 3
    assert db.query(PoolChangeLog).count() == 3
    membership = db.query(StockPoolMembership).filter_by(stock_code="600000.SH").one()
    assert membership.effective_from == date(2026, 11, 30)
    assert membership.effective_to is None
    assert membership.source == "index_snapshot"
    # 口径标注（2026-12-25）：权重文件月末截面 → month_end_snapshot
    assert membership.quality == "month_end_snapshot"


def test_same_file_does_not_bump_version(db, tmp_path):
    path = tmp_path / "index_weight_all.parquet"
    _base_fixture(path)
    _preset_small_nominal(db)
    refresh_snapshot_pools(db, parquet_path=str(path))

    again = refresh_snapshot_pools(db, parquet_path=str(path))

    assert all(not r["changed"] and r["version"] == 1 for r in again)
    assert db.query(PoolChangeLog).count() == 3  # 重复刷新不写空日志
    assert db.query(StockPoolStock).count() == 4


def test_changed_snapshot_closes_membership_and_bumps_digest(db, tmp_path):
    path = tmp_path / "index_weight_all.parquet"
    _base_fixture(path)
    _preset_small_nominal(db)
    refresh_snapshot_pools(db, parquet_path=str(path))
    pool = db.query(StockPool).filter_by(code="930955").one()
    old_digest = pool.member_digest

    _write(path, "20261231", {
        "930955": ["600000.SH", "000002.SZ"],
        "000824": ["601398.SH"],
        "000925": ["600519.SH"],
    })
    result = refresh_snapshot_pools(
        db, codes=["930955"], parquet_path=str(path))

    assert len(result) == 1
    assert result[0]["changed"] is True
    assert result[0]["version"] == 2
    assert result[0]["added"] == ["000002.SZ"]
    assert result[0]["removed"] == ["000001.SZ"]
    assert result[0]["snapshot_day"] == "2026-12-31"
    db.refresh(pool)
    assert pool.member_digest == compute_digest(["000002.SZ", "600000.SH"])
    assert pool.member_digest != old_digest

    removed = db.query(StockPoolMembership).filter_by(
        pool_id=pool.id, stock_code="000001.SZ").one()
    assert removed.effective_to == date(2026, 12, 31)
    added = db.query(StockPoolMembership).filter_by(
        pool_id=pool.id, stock_code="000002.SZ").one()
    assert added.effective_from == date(2026, 12, 31)
    stayed = db.query(StockPoolMembership).filter_by(
        pool_id=pool.id, stock_code="600000.SH").one()
    assert stayed.effective_from == date(2026, 11, 30)  # 继续在池不重开区间


def test_missing_file_keeps_existing_members(db, tmp_path):
    path = tmp_path / "index_weight_all.parquet"
    _base_fixture(path)
    _preset_small_nominal(db)
    refresh_snapshot_pools(db, parquet_path=str(path))
    before = db.query(StockPoolStock).count()
    path.unlink()

    with pytest.raises(SnapshotRefreshError, match="不存在"):
        refresh_snapshot_pools(db, parquet_path=str(path))

    assert db.query(StockPoolStock).count() == before


def test_truncated_snapshot_is_rejected_and_keeps_old(db, tmp_path):
    """权重文件只含少数成分（截面被截断）→ 拒绝写入、保留旧成分 + 待确认告警。"""
    path = tmp_path / "index_weight_all.parquet"
    _base_fixture(path)
    _preset_small_nominal(db)
    refresh_snapshot_pools(db, parquet_path=str(path))  # 小截面先正常落地
    before = db.query(StockPoolStock).count()
    # 名义值恢复真实值：下一次每池 1 只的截面必然低于下限
    for code, nominal in (("930955", 100), ("000824", 100), ("000925", 50)):
        db.query(StockPool).filter_by(code=code).update(
            {"member_count": nominal})
    db.commit()

    _write(path, "20261231", {
        "930955": ["600000.SH"],
        "000824": ["601398.SH"],
        "000925": ["600519.SH"],
    })
    results = refresh_snapshot_pools(db, parquet_path=str(path))

    assert all(r["status"] == "rejected" for r in results)
    assert db.query(StockPoolStock).count() == before
    alerts = db.query(PoolChangeAlert).all()
    assert {a.source for a in alerts} == {"index_guard"}
    assert all(a.status == "pending" and a.note for a in alerts)


def test_builtin_parquet_is_default_without_desktop_dependency(monkeypatch, tmp_path):
    """配置留空且桌面无权重目录时，默认读项目内置文件，3 个快照池均可读出。"""
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config", lambda: {"pool_change_detect": {"snapshot_parquet": ""}})
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert BUILTIN_WEIGHT_PARQUET.is_file()
    assert find_weight_parquet() == BUILTIN_WEIGHT_PARQUET
    for dataset in ("930955.CSI", "000824.CSI", "000925.CSI"):
        day, codes = read_latest_snapshot(BUILTIN_WEIGHT_PARQUET, dataset)
        assert day == date(2026, 11, 30)
        assert len(codes) >= 50
        assert all(c.endswith((".SH", ".SZ", ".BJ")) for c in codes)

