"""业务种子导出（只读源库）：组合策略定义 + 已完成回测及全部关联明细。

与条件选股种子（core.selection.seed_export）完全独立，互不改写对方的白名单：
- 本种子只导出「组合策略层」与「回测结果层」的表，不碰 selection_* / 股票池 /
  公司行为 / 缠论 / 实盘数据；
- 股票池本身由条件选股种子按 code 导入并重分配 id，本种子只记录池的 code，
  导入时按 code 把源码库池 id 映射到目标库实际 id，避免跨库 id 错位。

导出范围（全部来自已完成回测，实盘表一律不进）：
``portfolio_strategies`` / ``strategies`` / ``portfolio_pools`` /
``backtest_records`` / ``backtest_evaluations`` / ``backtest_daily_snapshots`` /
``backtest_trades`` / ``backtest_decision_events`` / ``backtest_crisis_alphas`` /
``backtest_market_regime_analyses`` / ``backtest_persistence_analyses`` /
``backtest_robustness_analyses`` / ``backtest_run_groups``。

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
#: 只导出已完成回测；导入时按此状态过滤，避免带失败/进行中的半截记录。
COMPLETED_STATUS = "completed"

#: 组合策略层（父）+ 回测层（子）的导入顺序。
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
        keep = [t for t in BUSINESS_TABLES if t in existing]

        # 只保留已完成回测及其全部关联行：先锁定 record id，再逐表过滤。
        done_ids = [r[0] for r in dst.execute(
            "select id from backtest_records where status=? order by id",
            (COMPLETED_STATUS,))]
        if not done_ids:
            raise RuntimeError("源库没有已完成回测，拒绝导出空业务种子")
        placeholders = ",".join("?" * len(done_ids))
        # 回测子表全部以 backtest_record_id 过滤。
        child_tables = [t for t in keep if t != "backtest_records"
                        and "backtest_record_id" in
                        [r[1] for r in dst.execute(f'PRAGMA table_info("{t}")')]]
        # 组合策略层只保留这 8 条回测引用的组合（portfolio_strategy_id）。
        ps_ids = [r[0] for r in dst.execute(
            f"select distinct portfolio_strategy_id from backtest_records "
            f"where id in ({placeholders})", done_ids)]
        ps_ids = [x for x in ps_ids if x is not None]
        ps_ph = ",".join("?" * len(ps_ids))
        # 公式：策略引用的 formula_id 必须随包，否则目标库 strategies.formula_id
        # 外键悬空（全新库 formulas 为空）。只带被引用公式及其信号。
        formula_ids = [r[0] for r in dst.execute(
            f"select distinct formula_id from strategies where portfolio_id in ({ps_ph}) "
            "and formula_id is not null", ps_ids)] if "strategies" in keep else []
        # 池引用必须覆盖「组合级 + 策略级 + 多池关联」三处，否则导入端按 code
        # 重映射时策略级池 id 找不到映射、静默保留源码原值（2026-12-21 P1）。
        pool_ids_seed: set = set()
        for table, col in (("portfolio_strategies", "stock_pool_id"),
                           ("strategies", "stock_pool_id"),
                           ("portfolio_pools", "pool_id")):
            if table not in keep:
                continue
            table_cols = {r[1] for r in dst.execute(f'PRAGMA table_info("{table}")')}
            id_col = "id" if table == "portfolio_strategies" else "portfolio_id"
            if col not in table_cols or id_col not in table_cols:
                continue
            rows = dst.execute(
                f"select distinct {col} from {table} "
                f"where {id_col} in ({ps_ph}) and {col} is not null", ps_ids)
            pool_ids_seed.update(r[0] for r in rows)
        pool_ids_seed = sorted(pool_ids_seed)

        dst.execute("PRAGMA foreign_keys=OFF")
        # 删掉不在范围的行：回测表只留 completed；组合表只留被引用的。
        dst.execute(f"DELETE FROM backtest_records WHERE id NOT IN ({placeholders})",
                    done_ids)
        for t in child_tables:
            dst.execute(f"DELETE FROM {t} WHERE backtest_record_id NOT IN ({placeholders})",
                        done_ids)
        if "portfolio_strategies" in keep:
            dst.execute(f"DELETE FROM portfolio_strategies WHERE id NOT IN ({ps_ph})", ps_ids)
        if "strategies" in keep:
            dst.execute(f"DELETE FROM strategies WHERE id NOT IN ({ps_ph})", ps_ids)
        if "portfolio_pools" in keep:
            dst.execute(f"DELETE FROM portfolio_pools WHERE portfolio_id NOT IN ({ps_ph})",
                        ps_ids)
        if "formulas" in keep:
            if formula_ids:
                f_ph = ",".join("?" * len(formula_ids))
                dst.execute(f"DELETE FROM formulas WHERE id NOT IN ({f_ph})", formula_ids)
                if "formula_signals" in keep:
                    dst.execute(f"DELETE FROM formula_signals WHERE formula_id NOT IN ({f_ph})",
                                formula_ids)
            else:
                dst.execute("DELETE FROM formulas")
                if "formula_signals" in keep:
                    dst.execute("DELETE FROM formula_signals")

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

        # 清掉白名单外的对象和非主键索引（种子只需数据）。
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
            "status_filter": COMPLETED_STATUS,
            "record_ids": json.dumps(done_ids),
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
            "record_ids": done_ids,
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
