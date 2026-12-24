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
    """业务种子覆盖的所有表是否都为空；缺主表或任一行存在都视为已有数据。

    2026-12-21 P3：此前只检查 portfolio_strategies/strategies/backtest_records 三张
    主表，用户清空主表但保留 chan_review_* 等子表时会被误判为「全新安装」并再次
    导入，遇到残留唯一键直接冲突回滚、每次启动重试。改为覆盖 BUSINESS_TABLES
    全部实际存在的表，任一有行即跳过导入。缺表（老 schema 尚未迁移出该表）仍按
    主表缺失判定，避免把正常老库误当空库。
    """
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        tabs = _tables(con)
        for table in ("portfolio_strategies", "strategies", "backtest_records"):
            if table not in tabs:
                return False
        for table in BUSINESS_TABLES:
            if table in tabs and con.execute(
                    f'select count(*) from "{table}"').fetchone()[0]:
                return False
        return True
    finally:
        con.close()


def _backfill_pool_components(con: sqlite3.Connection) -> Dict[str, object]:
    """补建空壳池后，从随包选股种子按池 id 回填成分（best-effort，不阻断导入）。

    降级场景：选股种子因 schema 不一致未导入，业务种子按 code 元数据补建了池，
    但只写 pool 行没有成分 → 重算回测为空（2026-12-21 P2）。两份种子同源导出
    （源码库 dev.db），business_pool_map.seed_pool_id 即选股种子的 pool_id，
    可直接按 id 关联；target_id 是目标库补建后新分配的池 id。

    实现约束：本函数在业务种子的 `BEGIN IMMEDIATE` 事务内调用，主连接不得再
    ATTACH/DETACH——SQLite 在事务中拒绝 DETACH（`database ... is locked`），
    且被 ATTACH 的文件在 Windows 上无法删除，会遗留 GB 级临时解压物。改用
    第二连接只读种子、分批 INSERT 到主连接，全程无挂载（2026-12-21 复核）。
    回填包在 try/except 内，任何失败只告警——补建本就是降级，绝不因成分回填
    失败让业务种子整批回滚。
    """
    try:
        from core.selection.seed_import import default_seed_path as sel_default
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"selection module unavailable: {exc}"}
    seed_gz = sel_default()
    if seed_gz is None or not Path(seed_gz).exists():
        return {"ok": False, "reason": "no_selection_seed"}
    tmp_dir = Path(tempfile.mkdtemp(prefix="biz_pool_bf_"))
    raw = tmp_dir / "selection.db"
    reader: Optional[sqlite3.Connection] = None
    filled: Dict[str, int] = {}
    try:
        with gzip.open(seed_gz, "rb") as fin, raw.open("wb") as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)

        # 映射：种子池 id → 目标库新建池 id（此时 biz_pool_map 已重算完）。
        id_map = {int(s): int(t) for s, t in con.execute(
            "select seed_pool_id, target_id from temp.biz_pool_map "
            "where target_id is not null")}
        if not id_map:
            logger.warning("补建池成分回填跳过：池映射为空")
            return {"ok": True, "filled": filled}

        reader = sqlite3.connect(f"{raw.as_uri()}?mode=ro", uri=True, timeout=30)
        sel_tabs = {r[0] for r in reader.execute(
            "select name from sqlite_master where type='table'")}
        for table, cols in (
            ("stock_pool_stocks", "stock_code, stock_name"),
            ("stock_pool_memberships",
             "stock_code, effective_from, effective_to, source, note"),
        ):
            if table not in sel_tabs:
                filled[table] = 0
                continue
            col_list = cols.split(", ")
            placeholders = ",".join("?" * (len(col_list) + 1))
            insert_sql = (
                f'INSERT OR IGNORE INTO main."{table}" '
                f'(pool_id, {cols}) VALUES ({placeholders})')
            # 目标库可能已有同池行（历史残留），保持原 SQL 的「整池已存在则跳过」语义。
            existing = {r[0] for r in con.execute(
                f'select distinct pool_id from main."{table}"')}
            batch: List[tuple] = []
            inserted = 0
            for row in reader.execute(
                    f'SELECT pool_id, {cols} FROM "{table}"'):
                target = id_map.get(int(row[0]))
                if target is None or target in existing:
                    continue
                batch.append((target,) + tuple(row[1:]))
                if len(batch) >= 1000:
                    before = con.total_changes
                    con.executemany(insert_sql, batch)
                    inserted += con.total_changes - before
                    batch.clear()
            if batch:
                before = con.total_changes
                con.executemany(insert_sql, batch)
                inserted += con.total_changes - before
            filled[table] = inserted
        logger.warning("补建池成分回填：%s（来源 %s）", filled, seed_gz)
        return {"ok": True, "filled": filled}
    except Exception as exc:  # noqa: BLE001 — 降级路径，回填失败不影响业务种子
        logger.warning("补建池成分回填失败（不影响业务种子）：%s", exc)
        return {"ok": False, "reason": str(exc)}
    finally:
        if reader is not None:
            reader.close()          # 必须先断开只读连接，Windows 下才能删文件
        shutil.rmtree(tmp_dir, ignore_errors=True)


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
            # 2026-12-25 封装口径起业务种子不再带回测结果（backtest_* 整表剔除），
            # 因此不得再要求种子里有 backtest_records；只要带组合策略层即可导入。
            if "portfolio_strategies" not in seed_tables:
                raise BusinessSeedError("业务种子缺少 portfolio_strategies")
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
                # 先重算映射：新建池此时才拿到目标库 id。回填必须在其后，否则
                # biz_pool_map.target_id 全为 NULL，JOIN 恒 0 行（2026-12-21 P2-4b）。
                con.execute("DELETE FROM temp.biz_pool_map")
                con.execute(
                    "INSERT INTO temp.biz_pool_map(seed_pool_id, code, target_id) "
                    f"SELECT m.seed_pool_id, m.code, p.id FROM seed.{POOL_MAP_TABLE} m "
                    "LEFT JOIN main.stock_pools p ON p.code = m.code")
                unresolved = con.execute(
                    "select count(*) from temp.biz_pool_map where target_id is null"
                ).fetchone()[0]
                if created and not unresolved:
                    # 补建的是空壳池：从选股种子回填成分，避免「有池无成分、
                    # 重算回测为空」。best-effort，失败只告警不回滚。
                    _backfill_pool_components(con)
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
                # 用本次 INSERT 的影响行数（changes()）而非全表 count：目标库可能残留
                # 上一轮导入的子表行（如用户清空回测主表但保留 chan_review_*），全表
                # count 会把残留算进来导致误判不符、整批回滚并每次重试（2026-12-21 P3）。
                imported[table] = con.execute("select changes()").fetchone()[0]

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
    # 2026-12-21 P2：业务种子必须遵循安装时的数据组勾选。
    # ① 业务种子属于「回测与策略」组：用户未勾选时首启不得把 8 条预置策略/回测
    #    灌回刚被 apply_group_selection 清空的库；
    # ② 业务种子依赖选股种子按 code 建好池与成分：未勾选「条件选股历史」时选股
    #    种子被抑制，业务种子也跳过，否则走「补建空壳池」降级路径，产生有池无
    #    成分、重算回测为空的静默错误。
    from core.base_data import data_group_checked, seed_import_suppressed
    if not data_group_checked(db_path, "backtest"):
        logger.warning("业务种子跳过：安装时未勾选「回测与策略」数据组")
        return {"status": "skipped", "reason": "group_unchecked_at_install"}
    if seed_import_suppressed(db_path):
        logger.warning("业务种子跳过：安装时未勾选「条件选股历史」（依赖其池与成分）")
        return {"status": "skipped", "reason": "selection_group_unchecked"}
    if not business_tables_empty(db_path):
        logger.info("业务种子跳过：本地已有组合策略或回测数据（不覆盖）")
        return {"status": "skipped", "reason": "existing_data"}
    result = import_business_seed(db_path, path)
    if result.get("status") == "skipped":
        logger.info("业务种子跳过：%s", result.get("reason"))
        return result
    logger.info("业务种子导入完成：%s 行，%s 秒（%s）",
                result["rows"], result["seconds"], result["seed"])
    return result
