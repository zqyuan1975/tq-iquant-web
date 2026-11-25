"""条件选股种子导出。

从生产库**只读**导出一份仅含条件选股数据的 SQLite 种子文件，供封装版首次启动导入。
范围白名单：
- 全部 ``selection_*`` 表（方案/版本/行业成员/宽库/快照/回放产物/历史池区间）；
- ``stock_pools`` 中 ``SEL_`` 前缀（选股发布生成）的池，及其成分与成员关系。

实盘账户、持仓、订单、决策事件、成交、回测、分钟库、日志一律不进入种子。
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
POOL_CODE_PREFIX = "SEL_"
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
        dst.execute("PRAGMA foreign_keys=OFF")
        keep = {t for t in _table_names(dst) if t.startswith(SELECTION_PREFIX)}
        keep.update(t for t in POOL_TABLES if t in _table_names(dst))
        _drop_objects(dst, keep=keep)
        # 池表按 SEL_ 前缀裁剪（选股发布生成的池；通达信导入/手工池不随包）
        if "stock_pools" in keep:
            dst.execute("DELETE FROM stock_pools WHERE code NOT LIKE ?",
                        (POOL_CODE_PREFIX + "%",))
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
