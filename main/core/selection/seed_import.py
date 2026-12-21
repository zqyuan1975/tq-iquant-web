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

#: 种子里的池 id 取自导出源库（dev.db），与目标库无关；而迁移建库会预置一批同
#: ``code`` 的指数池（id 从 1 起），带 id 直插必然 ``UNIQUE constraint failed:
#: stock_pools.id`` 并整批回滚。因此导入时按 ``code`` 重建 id 映射，并同步改写
#: 下列软引用列（无数据库级外键，靠代码约定指向 ``stock_pools.id``）。
POOL_REF_COLUMNS = {
    "stock_pool_stocks": "pool_id",
    "stock_pool_memberships": "pool_id",
    "selection_snapshots": "published_pool_id",
}
#: 这两张引用表的主键无人引用，重映射时交给目标库重新分配，避免与残留行主键冲突；
#: ``selection_snapshots`` 的 id 被 ``selection_snapshot_stocks.snapshot_id`` 引用，必须保留。
POOL_REF_REASSIGN_ID = ("stock_pool_stocks", "stock_pool_memberships")
POOL_MAP_TABLE = "seed_pool_map"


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


def _alembic_versions(con: sqlite3.Connection) -> str:
    """迁移版本（多 head 时逗号连接）；读不到返回空串。"""
    try:
        rows = con.execute("select version_num from alembic_version").fetchall()
    except sqlite3.Error:
        return ""
    return ",".join(sorted({str(r[0]) for r in rows if r[0]}))


def _read_seed_meta(con: sqlite3.Connection) -> Dict[str, str]:
    """种子自描述表（schema_version / as_of）；老种子没有该表则返回空。"""
    try:
        rows = con.execute("select key, value from seed_meta").fetchall()
    except sqlite3.Error:
        return {}
    return {str(k): "" if v is None else str(v) for k, v in rows}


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


def _copy_coverage(db_path: Path, seed_gz: Path) -> bool:
    """公司行为覆盖台账随种子落到 <数据根>/（目标已存在则不覆盖）。

    清单与 dev.db 同目录（corporate_action_sync.coverage_path），记录每只票最近一次
    同步结果；缺了它，exact 档会把「已同步但无事件」误判为未回填。
    """
    from core.services.corporate_action_sync import COVERAGE_FILE_NAME

    src = Path(seed_gz).parent / COVERAGE_FILE_NAME
    if not src.exists():
        return False
    dst = Path(db_path).parent / COVERAGE_FILE_NAME
    if dst.exists():
        return False
    shutil.copy2(src, dst)
    return True


#: 随包的缠论文件型资源目录（与种子同目录），首启复制到数据根 data/ 下（目标已存在则不覆盖）。
CHAN_PACKAGED_DIRS = ("chan", "chan_reports")


def copy_packaged_sidecar_files(db_path: Path, seed_gz: Path) -> Dict[str, object]:
    """把随包的文件型资源（公司行为覆盖台账 + 缠论文件）落到数据根；目标已存在则跳过。

    供首启全量导入（import_seed）与升级缺口补齐（base_data.apply_seed_priority）共用，
    保证两条路径下文件型资源都能开箱就位。
    """
    result: Dict[str, object] = {
        "coverage_copied": _copy_coverage(db_path, seed_gz),
        "chan_dirs": [],
    }
    seed_dir = Path(seed_gz).parent
    data_dir = Path(db_path).parent
    for name in CHAN_PACKAGED_DIRS:
        src = seed_dir / name
        dst = data_dir / name
        if not src.exists() or dst.exists():
            continue
        try:
            shutil.copytree(src, dst)
            result["chan_dirs"].append(name)
        except OSError:
            logger.warning("缠论文件资源复制失败：%s → %s（忽略）", src, dst)
    return result


def _import_stock_pools_with_map(con: sqlite3.Connection, seed_tables: set) -> None:
    """按 ``code`` 重建种子池 id → 目标库 id 的映射，并先导入 stock_pools。

    目标库由迁移建库时可能已存在同 ``code`` 的指数池（id 与源库不同）。这里以种子
    为准：先清掉目标库同 code 的池及其引用行，再插入种子池（不写 id，由目标库分配），
    最后按 code 回填映射表 ``temp.seed_pool_map``。
    """
    con.execute(f"DROP TABLE IF EXISTS temp.{POOL_MAP_TABLE}")
    con.execute(
        f"CREATE TEMP TABLE {POOL_MAP_TABLE} "
        "(seed_id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL)")
    # 目标库已有的同 code 池：种子版本为准，先删依赖行（外键已关，不会级联）
    for table, column in POOL_REF_COLUMNS.items():
        if table not in seed_tables:
            continue
        con.execute(
            f'DELETE FROM main."{table}" WHERE "{column}" IN ('
            f'SELECT m.id FROM main."stock_pools" m '
            f'JOIN seed."stock_pools" s ON s.code = m.code)')
    con.execute(
        'DELETE FROM main."stock_pools" WHERE code IN (SELECT code FROM seed."stock_pools")')
    target_cols = _columns(con, "stock_pools")
    cols = [c for c in _columns(con, "stock_pools", "seed")
            if c != "id" and c in target_cols]
    if not cols:
        raise SeedImportError("种子表 stock_pools 与目标库无共同列")
    col_sql = ", ".join(f'"{c}"' for c in cols)
    con.execute(
        f'INSERT INTO main."stock_pools" ({col_sql}) '
        f'SELECT {col_sql} FROM seed."stock_pools"')
    con.execute(
        f'INSERT INTO temp.{POOL_MAP_TABLE} (seed_id, target_id) '
        f'SELECT s.id, m.id FROM seed."stock_pools" s '
        f'JOIN main."stock_pools" m ON m.code = s.code')
    mapped = con.execute(f"SELECT COUNT(*) FROM temp.{POOL_MAP_TABLE}").fetchone()[0]
    expected = con.execute('SELECT COUNT(*) FROM seed."stock_pools"').fetchone()[0]
    if mapped != expected:
        raise SeedImportError(f"股票池 id 映射不完整：{mapped} / {expected}（code 冲突）")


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
            seed_meta = _read_seed_meta(probe)
        finally:
            probe.close()

        con = sqlite3.connect(str(db_path), timeout=30)
        try:
            # schema 版本闸：种子导出后若库结构已迁移，整表列可能对不上，宁可跳过
            # （本地重算/重下）也不要把半截数据写进目标库。
            seed_schema = seed_meta.get("schema_version", "")
            target_schema = _alembic_versions(con)
            if seed_schema and target_schema and seed_schema != target_schema:
                logger.warning(
                    "条件选股种子跳过：schema_version 不一致（种子 %s / 目标 %s）。"
                    "请重导种子，或让本地按当日重算。", seed_schema, target_schema)
                return {
                    "status": "skipped",
                    "reason": "schema_version_mismatch",
                    "seed_schema_version": seed_schema,
                    "target_schema_version": target_schema,
                    "seed": str(seed_gz),
                }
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
            if "stock_pools" in seed_tables:
                # 池 id 与目标库无关：先按 code 建映射并导入池表（见函数说明）
                _import_stock_pools_with_map(con, seed_tables)
                imported["stock_pools"] = _count(con, "stock_pools")
            for table in IMPORT_ORDER:
                if table not in seed_tables or table == "stock_pools":
                    continue
                cols = _columns(con, table, "seed")
                target = _columns(con, table)
                common = [c for c in cols if c in target]
                if not common:
                    raise SeedImportError(f"种子表 {table} 与目标库无共同列")
                ref_col = POOL_REF_COLUMNS.get(table)
                if ref_col and ref_col in common and "stock_pools" in seed_tables:
                    # 引用池的列按映射改写；主键按需交给目标库分配。
                    # LEFT JOIN + COALESCE：ref 为 NULL（如未发布到池的选股快照）或
                    # 引用的池不在映射内时，保留原值而非丢行——INNER JOIN 会静默丢弃
                    # 这些行，导致「导入行数 < 种子行数」而整批回滚。
                    others = [c for c in common
                              if c != ref_col and not (c == "id" and table in POOL_REF_REASSIGN_ID)]
                    ins_cols = ", ".join(f'"{c}"' for c in [ref_col] + others)
                    sel_cols = ", ".join(f't."{c}"' for c in others)
                    con.execute(
                        f'INSERT INTO main."{table}" ({ins_cols}) '
                        f'SELECT COALESCE(m.target_id, t."{ref_col}")'
                        f'{", " + sel_cols if sel_cols else ""} '
                        f'FROM seed."{table}" t '
                        f'LEFT JOIN temp.{POOL_MAP_TABLE} m ON m.seed_id = t."{ref_col}"')
                else:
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
            sidecar = copy_packaged_sidecar_files(db_path, seed_gz)
            result = {
                "status": "imported",
                "rows": sum(imported.values()),
                "tables": imported,
                "seconds": round(time.monotonic() - started, 1),
                "seed": str(seed_gz),
                "schema_version": seed_schema,
                "as_of": seed_meta.get("as_of", ""),
                "coverage_copied": sidecar["coverage_copied"],
                "chan_dirs": sidecar["chan_dirs"],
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
    from core.base_data import seed_import_suppressed
    if seed_import_suppressed(db_path):
        logger.warning("条件选股种子跳过：安装时未勾选「条件选股历史」数据组")
        return {"status": "skipped", "reason": "group_unchecked_at_install"}
    if not selection_data_empty(db_path):
        logger.info("条件选股种子跳过：本地已有选股数据（不覆盖）")
        return {"status": "skipped", "reason": "existing_data"}
    result = import_seed(db_path, path)
    if result.get("status") == "skipped":
        logger.info("条件选股种子跳过：%s", result.get("reason"))
        return result
    logger.info("条件选股种子导入完成：%s 行，%s 秒（%s）",
                result["rows"], result["seconds"], result["seed"])
    return result
