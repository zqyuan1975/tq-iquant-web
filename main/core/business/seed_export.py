"""业务种子导出（只读源库）：组合策略定义 + 缠论复盘结果。

与条件选股种子（core.selection.seed_export）完全独立，互不改写对方的白名单：
- 本种子只导出「组合策略层」与「缠论复盘结果层」的表，不碰 selection_* / 股票池 /
  公司行为 / 实盘数据；
- 股票池本身由条件选股种子按 code 导入并重分配 id，本种子只记录池的 code，
  导入时按 code 把源码库池 id 映射到目标库实际 id，避免跨库 id 错位。

导出范围（实盘表、回测表一律不进）：
``formulas`` / ``formula_signals`` / ``portfolio_strategies`` / ``strategies`` /
``portfolio_pools`` / ``chan_review_run`` / ``chan_review_signal``。

2026-12-25 封装口径：**所有回测结果不随包**（``backtest_*`` 与回测运行组整表剔除），
业务种子只带组合策略层；``BACKTEST_TABLES`` 保留给导入端识别旧种子。

源库以 ``mode=ro`` 打开，导出不写生产库。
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

SEED_META_TABLE = "business_seed_meta"

#: 组合策略层（父）+ 回测层（子）的导入顺序。回测层保留在此常量里，仅为兼容
#: 1.0.18 及更早的旧种子（导入端按「种子里实际存在的表」取交集，缺表即跳过）。
BUSINESS_TABLES = (
    "formulas",
    "formula_signals",
    "portfolio_strategies",
    "strategies",
    "portfolio_pools",
    "backtest_records",
    "backtest_evaluations",
    "backtest_daily_snapshots",
    "backtest_trades",
    "backtest_decision_events",
    "backtest_crisis_alphas",
    "backtest_market_regime_analyses",
    "backtest_persistence_analyses",
    "backtest_robustness_analyses",
    "backtest_run_groups",
    # 缠论复盘结果库（2026-12-20，1.0.15）：历史报告与行级信号随包导入，
    # 安装后历史复盘秒开；顺序必须在 signal 前（signal.run_id → run.id）。
    "chan_review_run",
    "chan_review_signal",
)
#: 回测结果表（含回测运行组）：2026-12-25 起一律不随包，导出时整表剔除。
BACKTEST_TABLES = (
    "backtest_records",
    "backtest_evaluations",
    "backtest_daily_snapshots",
    "backtest_trades",
    "backtest_decision_events",
    "backtest_crisis_alphas",
    "backtest_market_regime_analyses",
    "backtest_persistence_analyses",
    "backtest_robustness_analyses",
    "backtest_run_groups",
)
#: 软引用列 → 它们指向的表（用于把源码库 id 重映射到目标库 id）。
#: stock_pool_id / pool_id → stock_pools.id（按 code 映射）；
#: portfolio_id → portfolio_strategies.id（保留原 id，见导入器白名单）；
#: backtest_record_id → backtest_records.id（保留原 id）。
POOL_REF_COLUMNS = {
    "portfolio_strategies": "stock_pool_id",
    "portfolio_pools": "pool_id",
    # 策略级独立池（2026-12-21 P1）：strategies.stock_pool_id 同样 FK→stock_pools.id，
    # 语义为「本策略独立池」。此前漏映射导致全新安装后 8 条策略的池 id 保留源码库
    # 原值，在目标库指到错误的池（FK 合法所以长期潜伏）。必须与组合级一起按 code 重映射。
    "strategies": "stock_pool_id",
}
#: 与种子同存的池元数据（只存在于种子文件内，导入时读取）：
#: 记录被引用的池 id / code / name / source。导入端优先按 code 复用目标库已有池；
#: 若选股种子因 schema 版本不一致被跳过、目标库无这些池，则按此元数据补建池，
#: 保证组合策略与回测在任何 schema 组合下都能开箱可读（不依赖选股种子先行成功）。
POOL_MAP_TABLE = "business_pool_map"


def _readonly_connect(path: Path) -> sqlite3.Connection:
    uri = "file:" + path.resolve().as_posix() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def _table_names(con: sqlite3.Connection) -> List[str]:
    return [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' "
        "and name not like 'sqlite_%'")]


def _alembic_versions(con: sqlite3.Connection) -> str:
    try:
        rows = con.execute("select version_num from alembic_version").fetchall()
    except sqlite3.Error:
        return ""
    return ",".join(sorted({str(r[0]) for r in rows if r[0]}))


def _write_meta(con: sqlite3.Connection, meta: Dict[str, str]) -> None:
    con.execute(
        f'CREATE TABLE IF NOT EXISTS "{SEED_META_TABLE}" '
        "(key TEXT PRIMARY KEY, value TEXT)")
    con.executemany(
        f'INSERT OR REPLACE INTO "{SEED_META_TABLE}"(key, value) VALUES (?, ?)',
        sorted(meta.items()))


def export_business_seed(source: Path, out_gz: Path, *, keep_raw: bool = False,
                         compresslevel: int = 6) -> dict:
    """导出业务种子到 ``out_gz``（gzip 压缩的 SQLite），返回统计。"""
    source = Path(source)
    out_gz = Path(out_gz)
    if not source.exists():
        raise FileNotFoundError(f"源库不存在：{source}")
    out_gz.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path(tempfile.mkdtemp(prefix="business_seed_"))
    raw_path = tmp_dir / "business_seed.sqlite3"
    src = _readonly_connect(source)
    dst = sqlite3.connect(raw_path)
    try:
        src.backup(dst)
        src.close()
        schema_version = _alembic_versions(dst)
        existing = set(_table_names(dst))
        # 回测结果表整表剔除：种子里不带任何 backtest_* / 回测运行组数据。
        keep = [t for t in BUSINESS_TABLES
                if t in existing and t not in BACKTEST_TABLES]

        # 池引用必须覆盖「组合级 + 策略级 + 多池关联」三处，否则导入端按 code
        # 重映射时策略级池 id 找不到映射、静默保留源码原值（2026-12-21 P1）。
        pool_ids_seed: set = set()
        for table, col in POOL_REF_COLUMNS.items():
            if table not in keep:
                continue
            table_cols = {r[1] for r in dst.execute(f'PRAGMA table_info("{table}")')}
            if col not in table_cols:
                continue
            rows = dst.execute(
                f"select distinct {col} from {table} where {col} is not null")
            pool_ids_seed.update(r[0] for r in rows)
        pool_ids_seed = sorted(pool_ids_seed)

        dst.execute("PRAGMA foreign_keys=OFF")

        # 建池 id→code 映射（只含被引用的池），供导入端重映射。
        dst.execute(f"DROP TABLE IF EXISTS {POOL_MAP_TABLE}")
        dst.execute(f"CREATE TABLE {POOL_MAP_TABLE} "
                    "(seed_pool_id INTEGER PRIMARY KEY, code TEXT NOT NULL, "
                    "name TEXT, source TEXT)")
        if pool_ids_seed:
            pool_ph = ",".join("?" * len(pool_ids_seed))
            dst.execute(
                f"INSERT INTO {POOL_MAP_TABLE}(seed_pool_id, code, name, source) "
                f"SELECT id, code, name, source FROM stock_pools "
                f"WHERE id in ({pool_ph})", pool_ids_seed)
        mapped = dst.execute(f"SELECT COUNT(*) FROM {POOL_MAP_TABLE}").fetchone()[0]
        if mapped != len(pool_ids_seed):
            raise RuntimeError(
                f"池映射不完整：{mapped}/{len(pool_ids_seed)}，"
                "组合策略引用的池在 stock_pools 中缺失")

        # 清掉白名单外的对象和非主键索引（种子只需数据；backtest_* 在此一并剔除）。
        drop_keep = set(keep) | {SEED_META_TABLE, POOL_MAP_TABLE}
        for kind in ("view", "trigger"):
            for (name,) in dst.execute(
                    f"select name from sqlite_master where type='{kind}'").fetchall():
                dst.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
        for name in _table_names(dst):
            if name not in drop_keep:
                dst.execute(f'DROP TABLE IF EXISTS "{name}"')
        for (name,) in dst.execute(
                "select name from sqlite_master where type='index' "
                "and name not like 'sqlite_%'").fetchall():
            dst.execute(f'DROP INDEX IF EXISTS "{name}"')
        dst.commit()
        dst.execute("VACUUM")
        dst.commit()

        counts = {t: dst.execute(f'select count(*) from "{t}"').fetchone()[0]
                  for t in keep}
        meta = {
            "schema_version": schema_version,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source": Path(source).name,
        }
        _write_meta(dst, meta)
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
            "tables": keep,
            "counts": counts,
            "rows": sum(counts.values()),
            "schema_version": schema_version,
        }
        if keep_raw:
            shutil.copy2(raw_path, out_gz.with_suffix(".sqlite3"))
            stats["raw_copy"] = str(out_gz.with_suffix(".sqlite3"))
        return stats
    finally:
        try:
            dst.close()
        except sqlite3.Error:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def write_manifest(stats: dict, path: Path) -> None:
    Path(path).write_text(json.dumps(stats, ensure_ascii=False, indent=2),
                          encoding="utf-8")
