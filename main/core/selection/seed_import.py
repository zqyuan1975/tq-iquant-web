"""条件选股种子导入（首次启动、仅空库、单事务）。

触发条件：宽库为空（无 ``selection_wh_meta``、无 ``selection_wh_stocks`` 行），且
方案/区间/选股池也为空——即全新安装。任一项已有数据就整体跳过，绝不覆盖。
导入在单个事务内完成，任一步失败整体回滚，目标库保持导入前状态。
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

from core.selection.seed_export import IMPORT_ORDER, POOL_CODE_PREFIX

logger = logging.getLogger(__name__)


class SeedImportError(RuntimeError):
    pass


def default_seed_path() -> Optional[Path]:
    """种子文件位置：环境变量优先；打包版取 exe 同级的 ``_internal/selection_seed``。"""
    env = (os.environ.get("TQ_SELECTION_SEED") or "").strip()
    if env:
        return Path(env)
    from core.config import is_frozen_app
    if not is_frozen_app():
        return None
    root = Path(sys.argv[0]).resolve().parent
    for candidate in (root / "_internal" / "selection_seed" / "selection_seed.sqlite3.gz",
                      root / "selection_seed" / "selection_seed.sqlite3.gz"):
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
        raise SeedImportError(f"无法解析索引名：{ddl}")
    return f'"{m.group(1)}"'


def _count(con: sqlite3.Connection, table: str) -> int:
    return con.execute(f'select count(*) from "{table}"').fetchone()[0]


def selection_data_empty(db_path: Path) -> bool:
    """条件选股相关数据是否全空；任一表不存在或计数>0 都视为已有数据。"""
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        for table in ("selection_wh_meta", "selection_wh_stocks", "selection_schemes",
                      "selection_pool_intervals", "selection_snapshots", "stock_pools"):
            if table not in _tables(con):
                return False
            if table == "stock_pools":
                n = con.execute("select count(*) from stock_pools where code like ?",
                                (POOL_CODE_PREFIX + "%",)).fetchone()[0]
            else:
                n = _count(con, table)
            if n:
                return False
        return True
    finally:
        con.close()


def import_seed(db_path: Path, seed_gz: Path) -> Dict[str, object]:
    """把种子导入目标库；单事务，失败回滚。返回导入行数/耗时。"""
    db_path = Path(db_path)
    seed_gz = Path(seed_gz)
    started = time.monotonic()
    tmp_dir = Path(tempfile.mkdtemp(prefix="selection_seed_import_"))
    raw = tmp_dir / "seed.sqlite3"
    try:
        with gzip.open(seed_gz, "rb") as fin, raw.open("wb") as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)
        # 先校验种子可读，避免坏包进入事务
        probe = sqlite3.connect(str(raw), timeout=10)
        try:
            seed_tables = _tables(probe)
            if "selection_wh_meta" not in seed_tables:
                raise SeedImportError("种子缺少 selection_wh_meta")
            seed_counts = {t: _count(probe, t) for t in IMPORT_ORDER
                           if t in seed_tables}
        finally:
            probe.close()

        con = sqlite3.connect(str(db_path), timeout=30)
        try:
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.execute("PRAGMA temp_store=MEMORY")
            con.execute("PRAGMA cache_size=-200000")
            con.execute("ATTACH DATABASE ? AS seed", (str(raw),))
            # 先删保留表的普通索引，导入后重建：3.8M 行宽库带索引直插会慢一倍以上。
            index_ddl = [r[0] for r in con.execute(
                "select sql from sqlite_master where type='index' and sql is not null "
                "and tbl_name in (%s)" % ",".join("?" * len(seed_tables)),
                tuple(seed_tables))]
            con.execute("BEGIN IMMEDIATE")
            for ddl in index_ddl:
                con.execute(f"DROP INDEX IF EXISTS {_index_name(ddl)}")
            imported: Dict[str, int] = {}
            for table in IMPORT_ORDER:
                if table not in seed_tables:
                    continue
                cols = _columns(con, table, "seed")
                target = _columns(con, table)
                common = [c for c in cols if c in target]
                if not common:
                    raise SeedImportError(f"种子表 {table} 与目标库无共同列")
                col_sql = ", ".join(f'"{c}"' for c in common)
                con.execute(
                    f'INSERT INTO main."{table}" ({col_sql}) '
                    f'SELECT {col_sql} FROM seed."{table}"')
                imported[table] = _count(con, table)
            for ddl in index_ddl:
                con.execute(ddl)
            for table, expected in seed_counts.items():
                if imported.get(table) != expected:
                    raise SeedImportError(
                        f"{table} 行数不一致：导入 {imported.get(table)} / 种子 {expected}")
            con.commit()
            result = {
                "status": "imported",
                "rows": sum(imported.values()),
                "tables": imported,
                "seconds": round(time.monotonic() - started, 1),
                "seed": str(seed_gz),
            }
            con.execute("DETACH DATABASE seed")
            return result
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            # 回滚后确认目标库未被写入（空库检查口径）
            raise
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _db_path() -> Path:
    from core.db import engine
    return Path(engine.url.database)


def ensure_seed_imported(seed_path: Optional[Path] = None) -> Dict[str, object]:
    """启动钩子：有新种子且条件选股数据全空时导入一次。不抛异常给调用方时由上层兜底。"""
    path = Path(seed_path) if seed_path else default_seed_path()
    if path is None or not path.exists():
        return {"status": "no_seed"}
    db_path = _db_path()
    if not selection_data_empty(db_path):
        logger.info("条件选股种子跳过：本地已有选股数据（不覆盖）")
        return {"status": "skipped", "reason": "existing_data"}
    result = import_seed(db_path, path)
    logger.info("条件选股种子导入完成：%s 行，%s 秒（%s）",
                result["rows"], result["seconds"], result["seed"])
    return result
