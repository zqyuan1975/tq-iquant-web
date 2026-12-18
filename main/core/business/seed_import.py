"""业务种子导入（首次启动、仅业务表空、单事务，不覆盖已有数据）。

触发条件：目标库 ``backtest_records`` 与 ``portfolio_strategies`` 均为空——
即全新安装。任一表已有数据就整体跳过，绝不覆盖用户自建的组合策略/回测。

导入时按种子内的 ``business_pool_map``（源码库池 id→code）把组合策略与多池关联
的池 id 重映射到目标库实际 id（条件选股种子已按 code 导入池并重分配 id），
避免跨库 id 错位。组合策略 id、策略 id、回测记录 id 均保留种子原值（业务层
无同 code 冲突；子表按 backtest_record_id / portfolio_id 引用天然对齐）。
"""
from __future__ import annotations

import gzip
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

from core.business.seed_export import (
    BUSINESS_TABLES, POOL_MAP_TABLE, POOL_REF_COLUMNS, SEED_META_TABLE,
)

logger = logging.getLogger(__name__)

ENV_SEED = "TQ_BUSINESS_SEED"


class BusinessSeedError(RuntimeError):
    pass


def default_seed_path() -> Optional[Path]:
    """业务种子位置：环境变量优先；打包版取 exe 同级 ``_internal/business_seed``。"""
    env = (os.environ.get(ENV_SEED) or "").strip()
    if env:
        return Path(env)
    from core.config import is_frozen_app
    if not is_frozen_app():
        return None
    root = Path(sys.argv[0]).resolve().parent
    for candidate in (root / "_internal" / "business_seed" / "business_seed.sqlite3.gz",
                      root / "business_seed" / "business_seed.sqlite3.gz"):
        if candidate.exists():
            return candidate
    return None


def _tables(con: sqlite3.Connection) -> set:
    return {r[0] for r in con.execute(
        "select name from sqlite_master where type='table'")}


def _columns(con: sqlite3.Connection, table: str, db: str = "main") -> List[str]:
    return [r[1] for r in con.execute(f'PRAGMA {db}.table_info("{table}")')]


def _index_name(ddl: str) -> str:
    import re
    m = re.search(r'INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([^"\s(]+)"?', ddl, re.I)
    if not m:
        raise BusinessSeedError(f"无法解析索引名：{ddl}")
    return f'"{m.group(1)}"'


def _alembic_versions(con: sqlite3.Connection) -> str:
    try:
        rows = con.execute("select version_num from alembic_version").fetchall()
    except sqlite3.Error:
        return ""
    return ",".join(sorted({str(r[0]) for r in rows if r[0]}))


def _read_meta(con: sqlite3.Connection) -> Dict[str, str]:
    try:
        rows = con.execute(f"select key, value from {SEED_META_TABLE}").fetchall()
    except sqlite3.Error:
        return {}
    return {str(k): "" if v is None else str(v) for k, v in rows}


def business_tables_empty(db_path: Path) -> bool:
    """组合策略与回测主表是否都为空；缺表或任一行存在都视为已有数据。"""
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        tabs = _tables(con)
        for table in ("portfolio_strategies", "strategies", "backtest_records"):
            if table not in tabs:
                return False
            if con.execute(f'select count(*) from "{table}"').fetchone()[0]:
                return False
        return True
    finally:
        con.close()


def import_business_seed(db_path: Path, seed_gz: Path) -> Dict[str, object]:
    """把业务种子导入目标库；单事务，失败整体回滚。"""
    db_path = Path(db_path)
    seed_gz = Path(seed_gz)
    started = time.monotonic()
    tmp_dir = Path(tempfile.mkdtemp(prefix="business_seed_import_"))
    raw = tmp_dir / "seed.sqlite3"
    try:
        with gzip.open(seed_gz, "rb") as fin, raw.open("wb") as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)
        probe = sqlite3.connect(str(raw), timeout=10)
        try:
            seed_tables = _tables(probe)
            if SEED_META_TABLE not in seed_tables:
                raise BusinessSeedError("业务种子缺少自描述表 business_seed_meta")
            if POOL_MAP_TABLE not in seed_tables:
                raise BusinessSeedError("业务种子缺少池映射表 business_pool_map")
            tables = [t for t in BUSINESS_TABLES if t in seed_tables]
            if "backtest_records" not in tables:
                raise BusinessSeedError("业务种子缺少 backtest_records")
            seed_counts = {t: probe.execute(f'select count(*) from "{t}"').fetchone()[0]
                           for t in tables}
            meta = _read_meta(probe)
        finally:
            probe.close()

        con = sqlite3.connect(str(db_path), timeout=30)
        try:
            seed_schema = meta.get("schema_version", "")
            target_schema = _alembic_versions(con)
            if seed_schema and target_schema and seed_schema != target_schema:
                logger.warning(
                    "业务种子跳过：schema_version 不一致（种子 %s / 目标 %s）",
                    seed_schema, target_schema)
                return {"status": "skipped", "reason": "schema_version_mismatch",
                        "seed_schema_version": seed_schema,
                        "target_schema_version": target_schema}

            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.execute("PRAGMA temp_store=MEMORY")
            con.execute("PRAGMA cache_size=-200000")
            con.execute("ATTACH DATABASE ? AS seed", (str(raw),))

            index_ddl = [r[0] for r in con.execute(
                "select sql from sqlite_master where type='index' and sql is not null "
                "and tbl_name in (%s)" % ",".join("?" * len(tables)),
                tuple(tables))]
            con.execute("BEGIN IMMEDIATE")
            for ddl in index_ddl:
                con.execute(f"DROP INDEX IF EXISTS {_index_name(ddl)}")

            # 目标库池 id 映射：源码池 id → code → 目标库 id。
            # 必须在 BEGIN 之后建临时表，否则 DROP/CREATE 会隐式开事务导致 BEGIN 嵌套失败。
            con.execute("DROP TABLE IF EXISTS temp.biz_pool_map")
            con.execute("CREATE TEMP TABLE biz_pool_map "
                        "(seed_pool_id INTEGER PRIMARY KEY, code TEXT, target_id INTEGER)")
            con.execute(
                "INSERT INTO temp.biz_pool_map(seed_pool_id, code, target_id) "
                f"SELECT m.seed_pool_id, m.code, p.id FROM seed.{POOL_MAP_TABLE} m "
                "LEFT JOIN main.stock_pools p ON p.code = m.code")
            unresolved = con.execute(
                "select count(*) from temp.biz_pool_map where target_id is null"
            ).fetchone()[0]
            if unresolved:
                # 选股种子可能因 schema 版本不一致被跳过，目标库没有这些池：
                # 按种子自带的池元数据补建（仅补缺的 code），再重算映射。
                # 只写 code/name/source 等共有列，id 交给目标库分配。
                pool_cols = [c for c in _columns(con, "stock_pools")
                             if c != "id" and c != "code"]
                seed_pool_cols = _columns(con, POOL_MAP_TABLE, "seed")
                usable = [c for c in pool_cols if c in seed_pool_cols]
                created = 0
                for seed_id, code, name, source in con.execute(
                        f"SELECT seed_pool_id, code, name, source FROM seed.{POOL_MAP_TABLE} "
                        "WHERE code NOT IN (SELECT code FROM main.stock_pools)"):
                    values = {"code": code, "name": name, "source": source}
                    cols = ["code"] + usable
                    ph = ",".join("?" * len(cols))
                    con.execute(
                        f'INSERT INTO main."stock_pools" ({", ".join(chr(34) + c + chr(34) for c in cols)}) '
                        f"VALUES ({ph})", [values.get(c) for c in cols])
                    created += 1
                if created:
                    logger.warning(
                        "业务种子补建 %s 个股票池（选股种子未导入或 schema 不一致）", created)
                con.execute("DELETE FROM temp.biz_pool_map")
                con.execute(
                    "INSERT INTO temp.biz_pool_map(seed_pool_id, code, target_id) "
                    f"SELECT m.seed_pool_id, m.code, p.id FROM seed.{POOL_MAP_TABLE} m "
                    "LEFT JOIN main.stock_pools p ON p.code = m.code")
                unresolved = con.execute(
                    "select count(*) from temp.biz_pool_map where target_id is null"
                ).fetchone()[0]
            if unresolved:
                raise BusinessSeedError(
                    f"业务种子池映射失败：{unresolved} 个池 code 无法补建或匹配")

            imported: Dict[str, int] = {}
            for table in tables:
                src_cols = _columns(con, table, "seed")
                dst_cols = _columns(con, table)
                common = [c for c in src_cols if c in dst_cols]
                if not common:
                    raise BusinessSeedError(f"业务种子表 {table} 与目标库无共同列")
                ref_col = POOL_REF_COLUMNS.get(table)
                if ref_col and ref_col in common:
                    others = [c for c in common if c != ref_col]
                    col_sql = ", ".join(f'"{c}"' for c in [ref_col] + others)
                    sel_sql = ", ".join(
                        [f'COALESCE(m.target_id, t."{ref_col}")'] +
                        [f't."{c}"' for c in others])
                    con.execute(
                        f'INSERT INTO main."{table}" ({col_sql}) '
                        f'SELECT {sel_sql} FROM seed."{table}" t '
                        f'LEFT JOIN temp.biz_pool_map m ON m.seed_pool_id = t."{ref_col}"')
                else:
                    col_sql = ", ".join(f'"{c}"' for c in common)
                    con.execute(
                        f'INSERT INTO main."{table}" ({col_sql}) '
                        f'SELECT {col_sql} FROM seed."{table}"')
                imported[table] = con.execute(
                    f'select count(*) from main."{table}"').fetchone()[0]

            for ddl in index_ddl:
                con.execute(ddl)
            for table, expected in seed_counts.items():
                if imported.get(table) != expected:
                    raise BusinessSeedError(
                        f"{table} 行数不一致：导入 {imported.get(table)} / 种子 {expected}")
            con.commit()
            con.execute("DETACH DATABASE seed")
            result = {
                "status": "imported",
                "rows": sum(imported.values()),
                "tables": imported,
                "seconds": round(time.monotonic() - started, 1),
                "seed": str(seed_gz),
                "schema_version": seed_schema,
            }
            return result
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def ensure_business_seed_imported(seed_path: Optional[Path] = None) -> Dict[str, object]:
    """启动钩子：有业务种子且业务主表为空时导入一次；失败只告警不阻断启动。"""
    path = Path(seed_path) if seed_path else default_seed_path()
    if path is None or not path.exists():
        return {"status": "no_seed"}
    from core.db import engine
    db_path = Path(engine.url.database)
    if not business_tables_empty(db_path):
        logger.info("业务种子跳过：本地已有组合策略或回测数据（不覆盖）")
        return {"status": "skipped", "reason": "existing_data"}
    result = import_business_seed(db_path, path)
    logger.info("业务种子导入完成：%s 行，%s 秒（%s）",
                result["rows"], result["seconds"], result["seed"])
    return result
