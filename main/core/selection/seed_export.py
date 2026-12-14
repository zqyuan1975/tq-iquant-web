"""随包基础数据种子导出（只读源库）。

从生产库**只读**导出一份 SQLite 种子文件，供封装版首次启动导入。范围白名单
（实盘账户、持仓、订单、决策事件、成交、回测、分钟库、日志一律不进入种子）：
- 全部 ``selection_*`` 表（方案/版本/行业成员/宽库/快照/回放产物/历史池区间）；
- **全部** ``stock_pools`` 及其成分 ``stock_pool_stocks`` 与 PIT 历史成员关系
  ``stock_pool_memberships``（含 SEL_ 选股发布池、tq_index 指数成分池，以及手工/
  通达信导入池），让新装版开箱即有与构建机一致的票池与历史调仓区间；
- ``corporate_actions`` / ``corporate_action_diagnostics``（精确复权记账依赖）；
- ``CHAN_TABLES``：缠论命令单/回测/审计 + 行业指数定义与看板快照。

缠论文件型资源（``data/chan``、``data/chan_reports``）由 build_package.py 随种子
目录一并打包，首启由 seed_import 复制到数据根。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List

SELECTION_PREFIX = "selection_"
POOL_TABLES = ("stock_pools", "stock_pool_stocks", "stock_pool_memberships")
#: 条件选股发布池前缀（selection_data_empty 用它判定本地是否已有选股池数据）。
POOL_CODE_PREFIX = "SEL_"
INDEX_POOL_SOURCE = "tq_index"
#: 缠论与行业指数表（2026-12-15 起随最新封装规则一并随包）：行业指数定义 + 运行记录 +
#: 看板快照 + 缠论命令单/回测/审计。重下需数分钟，新装版开箱即用。
CHAN_TABLES = (
    "board_industries",
    "board_runs",
    "board_industry_snapshots",
    "board_stock_snapshots",
    "chan_order_sheet",
    "chan_backtest_run",
    "chan_audit_log",
)
#: 白名单外的必带基础数据：
#: - corporate_actions / corporate_action_diagnostics：精确复权记账依赖，缺了 exact
#:   档会把全市场标 corporate_actions_missing；
#: - CHAN_TABLES：缠论与行业指数（见上）。
EXTRA_TABLES = (
    "corporate_actions",
    "corporate_action_diagnostics",
) + CHAN_TABLES
#: 种子自描述元数据表（只存在于种子文件内，导入时读取、不写入目标库）。
SEED_META_TABLE = "seed_meta"
#: as_of 取值来源（种子覆盖到哪一天，导入端/装机后可核对）。
AS_OF_SOURCES = (
    ("selection_wh_daily", "trade_date"),
    ("board_industry_snapshots", "as_of"),
    ("board_stock_snapshots", "as_of"),
    ("board_industries", "last_seen"),
    ("board_runs", "as_of"),
    ("corporate_actions", "ex_date"),
    ("stock_pool_memberships", "effective_from"),
)
# 导入时的父表→子表顺序（SQLite 默认不校验外键，顺序只为可读性）
IMPORT_ORDER = (
    "selection_schemes",
    "selection_scheme_versions",
    "selection_sector_membership",
    "selection_factor_validations",
    "selection_wh_meta",
    "selection_wh_stocks",
    "selection_wh_fin",
    "selection_wh_dividend",
    "selection_wh_daily",
    "selection_wh_build_progress",
    "selection_snapshots",
    "selection_snapshot_stocks",
    "selection_gp_snapshots",
    "selection_pool_intervals",
    "selection_pool_recalls",
    "selection_runs",
    "stock_pools",
    "stock_pool_stocks",
    "stock_pool_memberships",
    "corporate_actions",
    "corporate_action_diagnostics",
    "board_industries",
    "board_runs",
    "board_industry_snapshots",
    "board_stock_snapshots",
    "chan_order_sheet",
    "chan_backtest_run",
    "chan_audit_log",
)


def _readonly_connect(path: Path) -> sqlite3.Connection:
    uri = "file:" + path.resolve().as_posix() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def _table_names(con: sqlite3.Connection) -> List[str]:
    return [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' "
        "and name not like 'sqlite_%'")]


def _drop_objects(con: sqlite3.Connection, *, keep: set) -> None:
    """清掉白名单外的表/视图/触发器，并去掉保留表的非主键索引（种子只需数据）。"""
    for kind in ("view", "trigger"):
        for (name,) in con.execute(
                f"select name from sqlite_master where type='{kind}'").fetchall():
            con.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
    for name in _table_names(con):
        if name not in keep:
            con.execute(f'DROP TABLE IF EXISTS "{name}"')
    for (name,) in con.execute(
            "select name from sqlite_master where type='index' "
            "and name not like 'sqlite_%'").fetchall():
        con.execute(f'DROP INDEX IF EXISTS "{name}"')


def _counts(con: sqlite3.Connection, tables: List[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for t in tables:
        try:
            out[t] = con.execute(f'select count(*) from "{t}"').fetchone()[0]
        except sqlite3.Error:
            continue
    return out


def _alembic_versions(con: sqlite3.Connection) -> str:
    """源库 Alembic 版本（迁移 head），导入端据此判断 schema 是否匹配。"""
    try:
        rows = con.execute("select version_num from alembic_version").fetchall()
    except sqlite3.Error:
        return ""
    return ",".join(sorted({str(r[0]) for r in rows if r[0]}))


def _as_of_map(con: sqlite3.Connection, tables: List[str]) -> Dict[str, str]:
    """各表数据覆盖到哪一天（装机后可核对种子是否落后）。"""
    out: Dict[str, str] = {}
    for table, column in AS_OF_SOURCES:
        if table not in tables:
            continue
        try:
            value = con.execute(
                f'select max("{column}") from "{table}"').fetchone()[0]
        except sqlite3.Error:
            continue
        out[table] = "" if value is None else str(value)
    return out


def _write_seed_meta(con: sqlite3.Connection, meta: Dict[str, str]) -> None:
    """把 schema_version / as_of 写进种子自描述表（只存在于种子文件内）。"""
    con.execute(
        f'CREATE TABLE IF NOT EXISTS "{SEED_META_TABLE}" '
        "(key TEXT PRIMARY KEY, value TEXT)")
    con.executemany(
        f'INSERT OR REPLACE INTO "{SEED_META_TABLE}"(key, value) VALUES (?, ?)',
        sorted(meta.items()))


def export_seed(source: Path, out_gz: Path, *, keep_raw: bool = False,
                compresslevel: int = 6) -> dict:
    """导出种子到 ``out_gz``（gzip 压缩的 SQLite），返回体积/行数/哈希统计。"""
    source = Path(source)
    out_gz = Path(out_gz)
    if not source.exists():
        raise FileNotFoundError(f"源库不存在：{source}")
    out_gz.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path(tempfile.mkdtemp(prefix="selection_seed_"))
    raw_path = tmp_dir / "selection_seed.sqlite3"
    src = _readonly_connect(source)
    dst = sqlite3.connect(raw_path)
    try:
        src.backup(dst)
        src.close()
        # 迁移版本必须在 _drop_objects 之前读（alembic_version 不在白名单内，会被删）。
        schema_version = _alembic_versions(dst)
        dst.execute("PRAGMA foreign_keys=OFF")
        keep = {t for t in _table_names(dst) if t.startswith(SELECTION_PREFIX)}
        keep.update(t for t in POOL_TABLES if t in _table_names(dst))
        keep.update(t for t in EXTRA_TABLES if t in _table_names(dst))
        _drop_objects(dst, keep=keep)
        # 全量随包（2026-12-15 起按最新封装规则）：不再按 source/前缀过滤股票池，
        # SEL_ 选股发布池、tq_index 指数成分池以及手工/通达信导入池及其 PIT 历史
        # 成员关系全部随包，新装版开箱即有与构建机一致的票池与历史调仓区间。
        # 仅清理源库中可能存在的孤儿引用行（pool_id 指向不存在的池），保证无悬空引用。
        if "stock_pools" in keep:
            if "stock_pool_stocks" in keep:
                dst.execute("DELETE FROM stock_pool_stocks WHERE pool_id NOT IN "
                            "(SELECT id FROM stock_pools)")
            if "stock_pool_memberships" in keep:
                dst.execute("DELETE FROM stock_pool_memberships WHERE pool_id NOT IN "
                            "(SELECT id FROM stock_pools)")
        dst.commit()
        dst.execute("VACUUM")
        dst.commit()
        tables = [t for t in IMPORT_ORDER if t in keep]
        counts = _counts(dst, tables)
        as_of = _as_of_map(dst, tables)
        meta = {
            "schema_version": schema_version,
            "as_of": json.dumps(as_of, ensure_ascii=False, sort_keys=True),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source": Path(source).name,
        }
        _write_seed_meta(dst, meta)
        dst.commit()
        dst.close()
        with raw_path.open("rb") as f:
            digest = hashlib.sha256()
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        with raw_path.open("rb") as fin, gzip.open(out_gz, "wb",
                                                   compresslevel=compresslevel) as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)
        stats = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source": str(source),
            "seed": str(out_gz),
            "raw_bytes": raw_path.stat().st_size,
            "gz_bytes": out_gz.stat().st_size,
            "sha256": digest.hexdigest(),
            "tables": tables,
            "counts": counts,
            "rows": sum(counts.values()),
            "schema_version": schema_version,
            "as_of": as_of,
        }
        if keep_raw:
            raw_copy = out_gz.with_suffix(".sqlite3")
            shutil.copy2(raw_path, raw_copy)
            stats["raw_copy"] = str(raw_copy)
        return stats
    finally:
        try:
            dst.close()
        except sqlite3.Error:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def write_manifest(stats: dict, path: Path) -> None:
    """把导出统计写成 json（随包可查，不参与导入）。"""
    Path(path).write_text(json.dumps(stats, ensure_ascii=False, indent=2),
                          encoding="utf-8")
