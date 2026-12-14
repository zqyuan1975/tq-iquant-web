"""条件选股种子的导出/导入测试（临时库，不接触生产数据）。"""
from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import pytest

from core.selection.seed_export import export_seed
from core.selection.seed_import import (
    SeedImportError,
    import_seed,
    selection_data_empty,
)

DDL = [
    "create table selection_schemes(id integer primary key, pool_key text unique, "
    "name text, enabled int)",
    "create table selection_scheme_versions(id integer primary key, scheme_id int, "
    "version int)",
    "create table selection_wh_meta(id integer primary key, as_of text, stock_count int)",
    "create table selection_wh_stocks(code text primary key, name text)",
    "create table selection_wh_daily(code text, trade_date text, close real)",
    "create index ix_wh_daily_code on selection_wh_daily(code)",
    "create table selection_snapshots(id integer primary key, trade_date text)",
    "create table selection_snapshot_stocks(id integer primary key, snapshot_id int, "
    "code text)",
    "create table selection_pool_intervals(id integer primary key, pool_key text, "
    "stock_code text)",
    "create table stock_pools(id integer primary key, name text, code text unique)",
    "create table stock_pool_stocks(id integer primary key, pool_id int, stock_code text)",
    "create table stock_pool_memberships(id integer primary key, pool_id int, "
    "stock_code text, source text)",
    "create table accounts(id integer primary key, secret text)",
]


def _make_db(path: Path, ddl=DDL) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    for stmt in ddl:
        con.execute(stmt)
    con.commit()
    return con


def _seed_source(path: Path) -> None:
    con = _make_db(path)
    con.executemany("insert into selection_schemes values(?,?,?,?)", [
        (1, "growth", "成长", 1), (2, "value", "价值", 1)])
    con.execute("insert into selection_scheme_versions values(1,1,1)")
    con.execute("insert into selection_wh_meta values(1,'2026-11-24',2)")
    con.executemany("insert into selection_wh_stocks values(?,?)",
                    [("000001.SZ", "平安银行"), ("600000.SH", "浦发银行")])
    con.executemany("insert into selection_wh_daily values(?,?,?)",
                    [("000001.SZ", "2026-11-24", 10.0), ("600000.SH", "2026-11-24", 9.0)])
    con.execute("insert into selection_snapshots values(1,'2026-11-24')")
    con.execute("insert into selection_snapshot_stocks values(1,1,'000001.SZ')")
    con.execute("insert into selection_pool_intervals values(1,'growth','000001.SZ')")
    con.executemany("insert into stock_pools values(?,?,?)", [
        (5, "成长选股序列", "SEL_GROWTH"), (1, "成长精选", "CCJX")])
    con.executemany("insert into stock_pool_stocks values(?,?,?)", [
        (1, 5, "000001.SZ"), (2, 1, "600000.SH")])
    con.executemany("insert into stock_pool_memberships values(?,?,?,?)", [
        (1, 5, "000001.SZ", "sync"), (2, 1, "600000.SH", "manual")])
    con.execute("insert into accounts values(1,'实盘账户密钥')")
    con.commit()
    con.close()


def test_export_only_selection_scope(tmp_path: Path):
    src = tmp_path / "src.db"
    _seed_source(src)
    out = tmp_path / "seed.sqlite3.gz"
    stats = export_seed(src, out)

    raw = tmp_path / "seed.sqlite3"
    with gzip.open(out, "rb") as fin, raw.open("wb") as fout:
        fout.write(fin.read())
    con = sqlite3.connect(str(raw))
    tables = {r[0] for r in con.execute(
        "select name from sqlite_master where type='table'")}
    assert "accounts" not in tables
    assert {"selection_schemes", "selection_wh_daily", "stock_pools"} <= tables
    assert con.execute("select count(*) from selection_schemes").fetchone()[0] == 2
    # 全量股票池随包：SEL_ 选股发布池与手工/通达信导入池都保留（不再按 source/前缀过滤）
    assert con.execute("select count(*) from stock_pools").fetchone()[0] == 2
    codes = {r[0] for r in con.execute("select code from stock_pools")}
    assert codes == {"SEL_GROWTH", "CCJX"}
    assert con.execute("select count(*) from stock_pool_stocks").fetchone()[0] == 2
    assert con.execute("select count(*) from stock_pool_memberships").fetchone()[0] == 2
    con.close()
    assert stats["counts"]["selection_wh_daily"] == 2
    assert stats["gz_bytes"] > 0


def test_export_includes_index_pool_history(tmp_path: Path):
    ddl = list(DDL)
    ddl[9] = ("create table stock_pools(id integer primary key, name text, "
              "code text unique, source text, index_code text)")
    src = tmp_path / "src.db"
    con = _make_db(src, ddl)
    con.executemany("insert into selection_schemes values(?,?,?,?)", [
        (1, "growth", "成长", 1), (2, "value", "价值", 1)])
    con.execute("insert into selection_scheme_versions values(1,1,1)")
    con.execute("insert into selection_wh_meta values(1,'2026-11-24',2)")
    con.executemany("insert into selection_wh_stocks values(?,?)",
                    [("000001.SZ", "平安银行"), ("600000.SH", "浦发银行")])
    con.executemany("insert into selection_wh_daily values(?,?,?)",
                    [("000001.SZ", "2026-11-24", 10.0),
                     ("600000.SH", "2026-11-24", 9.0)])
    con.execute("insert into selection_snapshots values(1,'2026-11-24')")
    con.execute("insert into selection_snapshot_stocks values(1,1,'000001.SZ')")
    con.execute("insert into selection_pool_intervals values(1,'growth','000001.SZ')")
    con.executemany("insert into stock_pools values(?,?,?,?,?)", [
        (5, "成长选股序列", "SEL_GROWTH", None, None),
        (1, "成长精选", "CCJX", None, None),
        (6, "沪深300成分股", "000300", "tq_index", "000300"),
        (7, "手工板块", "CCJX2", "tdx", None),
    ])
    con.executemany("insert into stock_pool_stocks values(?,?,?)", [
        (1, 5, "000001.SZ"), (2, 1, "600000.SH"), (3, 6, "600000.SH")])
    con.executemany("insert into stock_pool_memberships values(?,?,?,?)", [
        (1, 5, "000001.SZ", "sync"), (2, 1, "600000.SH", "manual"),
        (3, 6, "600000.SH", "index_history"), (4, 7, "000002.SZ", "manual")])
    con.execute("insert into accounts values(1,'实盘账户密钥')")
    con.commit()
    con.close()

    out = tmp_path / "seed.sqlite3.gz"
    export_seed(src, out)
    raw = tmp_path / "seed.sqlite3"
    with gzip.open(out, "rb") as fin, raw.open("wb") as fout:
        fout.write(fin.read())
    con = sqlite3.connect(str(raw))
    codes = {r[0] for r in con.execute("select code from stock_pools")}
    sources = {r[0] for r in con.execute(
        "select distinct source from stock_pool_memberships")}
    # 全量股票池随包：SEL_ 选股池、tq_index 指数池以及手工/通达信导入池全部保留
    assert {"SEL_GROWTH", "CCJX", "000300", "CCJX2"} <= codes
    assert con.execute("select count(*) from stock_pools").fetchone()[0] == 4
    assert "index_history" in sources
    assert "manual" in sources
    assert con.execute(
        "select count(*) from stock_pools where source='tq_index'"
    ).fetchone()[0] == 1
    assert con.execute(
        "select count(*) from stock_pool_memberships where source='index_history'"
    ).fetchone()[0] == 1
    con.close()


def test_import_into_empty_db(tmp_path: Path):
    src = tmp_path / "src.db"
    _seed_source(src)
    seed = tmp_path / "seed.sqlite3.gz"
    export_seed(src, seed)

    dst = tmp_path / "dst.db"
    _make_db(dst).close()
    assert selection_data_empty(dst)
    result = import_seed(dst, seed)
    assert result["status"] == "imported"
    assert not selection_data_empty(dst)

    con = sqlite3.connect(str(dst))
    assert con.execute("select count(*) from selection_schemes").fetchone()[0] == 2
    assert con.execute("select count(*) from selection_pool_intervals").fetchone()[0] == 1
    assert con.execute("select count(*) from stock_pool_stocks").fetchone()[0] == 2
    assert con.execute("select count(*) from accounts").fetchone()[0] == 0
    con.close()


def test_import_remaps_pool_ids_by_code(tmp_path: Path):
    """目标库自带同 code 不同 id 的池（迁移预置指数池）时，按 code 重映射而非主键冲突。"""
    src = tmp_path / "src.db"
    _seed_source(src)
    seed = tmp_path / "seed.sqlite3.gz"
    export_seed(src, seed)

    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    # 模拟新库由迁移预置的池：code 与种子相同，id 却占用 1（种子源库里是 5）
    con.execute("insert into stock_pools values(1,'成长选股序列','SEL_GROWTH')")
    con.execute("insert into stock_pool_stocks values(1,1,'000001.SZ')")
    con.commit()
    con.close()

    result = import_seed(dst, seed)
    assert result["status"] == "imported"

    con = sqlite3.connect(str(dst))
    try:
        assert con.execute(
            "select count(*) from stock_pools where code='SEL_GROWTH'").fetchone()[0] == 1
        stocks = set(con.execute(
            "select p.code, s.stock_code from stock_pool_stocks s "
            "join stock_pools p on p.id = s.pool_id").fetchall())
        assert stocks == {("SEL_GROWTH", "000001.SZ"), ("CCJX", "600000.SH")}
        members = set(con.execute(
            "select p.code, m.stock_code, m.source from stock_pool_memberships m "
            "join stock_pools p on p.id = m.pool_id").fetchall())
        assert members == {("SEL_GROWTH", "000001.SZ", "sync"),
                           ("CCJX", "600000.SH", "manual")}
        # 无孤儿引用：所有依赖行的 pool_id 都能在 stock_pools 命中
        assert con.execute(
            "select count(*) from stock_pool_stocks where pool_id not in "
            "(select id from stock_pools)").fetchone()[0] == 0
    finally:
        con.close()


def test_skip_when_data_exists(tmp_path: Path):
    src = tmp_path / "src.db"
    _seed_source(src)
    seed = tmp_path / "seed.sqlite3.gz"
    export_seed(src, seed)

    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("insert into selection_schemes values(99,'mine','已有方案',1)")
    con.commit()
    con.close()
    assert not selection_data_empty(dst)


def test_corrupt_seed_rolls_back(tmp_path: Path):
    dst = tmp_path / "dst.db"
    _make_db(dst).close()
    bad = tmp_path / "bad.sqlite3.gz"
    bad.write_bytes(b"not a gzip")
    with pytest.raises(Exception):
        import_seed(dst, bad)
    con = sqlite3.connect(str(dst))
    assert con.execute("select count(*) from selection_schemes").fetchone()[0] == 0
    con.close()


def test_midway_failure_rolls_back(tmp_path: Path):
    src = tmp_path / "src.db"
    _seed_source(src)
    seed = tmp_path / "seed.sqlite3.gz"
    export_seed(src, seed)

    ddl = list(DDL)
    ddl[4] = ("create table selection_wh_daily(code text, trade_date text, close real, "
              "required_col text not null)")
    dst = tmp_path / "dst.db"
    _make_db(dst, ddl).close()
    with pytest.raises((SeedImportError, sqlite3.Error)):
        import_seed(dst, seed)
    con = sqlite3.connect(str(dst))
    # 事务回滚：先插入的方案/宽库元数据都不应留下
    assert con.execute("select count(*) from selection_schemes").fetchone()[0] == 0
    assert con.execute("select count(*) from selection_wh_meta").fetchone()[0] == 0
    con.close()


def test_import_preserves_null_pool_refs(tmp_path: Path):
    """回归：池软引用列（如 selection_snapshots.published_pool_id）为 NULL 的行，
    导入后必须原样保留。

    旧实现重映射引用列时用 INNER JOIN 连 temp.seed_pool_map，ref 为 NULL 的行（未
    发布到池的选股快照）被静默丢弃，导致「导入行数 < 种子行数」而整批回滚——真实
    dev.db 的 selection_snapshots 首次触发此 latent bug。改用 LEFT JOIN + COALESCE
    后 NULL 行保留原值，本用例锁定该行为。
    """
    ddl = list(DDL)
    # selection_snapshots 增加 published_pool_id（指向 stock_pools.id 的软引用，可为 NULL）
    ddl[6] = ("create table selection_snapshots(id integer primary key, trade_date text, "
              "published_pool_id integer)")

    src = tmp_path / "src.db"
    con = _make_db(src, ddl)
    con.execute("insert into selection_schemes values(1,'growth','成长',1)")
    con.execute("insert into selection_wh_meta values(1,'2026-11-24',1)")
    con.execute("insert into selection_wh_stocks values(?,?)", ("000001.SZ", "平安银行"))
    con.executemany("insert into stock_pools values(?,?,?)", [
        (5, "成长选股序列", "SEL_GROWTH"), (1, "成长精选", "CCJX")])
    con.execute("insert into stock_pool_memberships values(1,5,'000001.SZ','sync')")
    # 一行引用种子池（id=5），一行未发布到池（published_pool_id 为 NULL）
    con.executemany(
        "insert into selection_snapshots(id, trade_date, published_pool_id) values(?,?,?)",
        [(1, "2026-11-24", 5), (2, "2026-11-24", None)])
    con.commit()
    con.close()

    seed = tmp_path / "seed.sqlite3.gz"
    export_seed(src, seed)

    dst = tmp_path / "dst.db"
    _make_db(dst, ddl).close()
    result = import_seed(dst, seed)
    assert result["status"] == "imported"

    con = sqlite3.connect(str(dst))
    try:
        # 两行都保留：NULL 行不被 JOIN 丢弃
        assert con.execute("select count(*) from selection_snapshots").fetchone()[0] == 2
        assert con.execute(
            "select count(*) from selection_snapshots where published_pool_id is null"
        ).fetchone()[0] == 1
        # 引用行被重映射到目标库 SEL_GROWTH 的新 id（而非种子里的 5）
        target_pool_id = con.execute(
            "select id from stock_pools where code='SEL_GROWTH'").fetchone()[0]
        assert target_pool_id != 5
        assert con.execute(
            "select count(*) from selection_snapshots where published_pool_id = ?",
            (target_pool_id,)).fetchone()[0] == 1
        # 不存在指向种子原 id 的悬空引用
        assert con.execute(
            "select count(*) from selection_snapshots where published_pool_id = 5"
        ).fetchone()[0] == 0
    finally:
        con.close()
