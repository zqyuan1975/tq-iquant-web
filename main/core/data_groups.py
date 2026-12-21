# -*- coding: utf-8 -*-
"""安装器「可保留数据组」清单与首启清理。

安装器的数据处置页按数据组多选；因为绝大部分业务数据在同一个 ``dev.db`` 里，
实现方式是**整库保留 + 先快照**，首启迁移到 head 后：

- 勾选的组：原样保留（表数据不动）；
- 未勾选的组：对应表 ``DELETE FROM``（不删表、不删库），对应文件/目录移入
  ``data/backup/install-<时间戳>/unchecked/``（移动不删除，可回退）。

表名清单按 2026-12 现有 schema（main/data/dev.db 84 张表）核对后写死；新增
表时在这里归类，避免「未勾选却漏清」或「误清别的组」。
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 数据组清单
LIVE_TABLES = (
    "live_sessions",
    "live_session_portfolios",
    "live_orders",
    "live_trades",
    "live_signals",
    "live_account_snapshots",
    "live_account_position_snapshots",
    "live_position_peaks",
    "live_position_scope",
    "live_daily_risk_judgements",
    "live_decision_events",
    "live_decision_ack_logs",
    "live_approval_queue",
    "live_manual_actions",
    "live_portfolio_daily",
    "live_cash_flows",
    "live_corporate_actions",
    "live_reconciliation_reports",
    "live_reconciliation_diffs",
    "live_session_pending_changes",
    "live_baseline_resets",
    "live_out_of_pool_decisions",
    "live_gate_snapshots",
    "live_global_switches",
    "live_capital_shadow",
    "live_external_signals",
    "live_external_signal_slots",
    "live_bar_order_marks",
    # 资金池 / 现金出口：都挂在实盘会话上，跟着实盘组一起保留或清空
    "capital_pairings",
    "capital_pairing_plans",
    "capital_pairing_evals",
    "capital_pairing_health_daily",
    "cash_outlets",
    "cash_outlet_ops",
)

BACKTEST_TABLES = (
    "backtest_records",
    "backtest_trades",
    "backtest_daily_snapshots",
    "backtest_evaluations",
    "backtest_decision_events",
    "backtest_run_groups",
    "backtest_crisis_alphas",
    "backtest_market_regime_analyses",
    "backtest_persistence_analyses",
    "backtest_robustness_analyses",
    "incremental_backtest_checkpoints",
    "incremental_backtest_days",
    "incremental_backtest_validations",
    "walk_forward_runs",
    "param_perturb_runs",
)

#: 实盘恢复依赖的基础配置：组合策略 / 策略 / 公式 / 股票池。
#: 这些表原先散落在「回测与策略」「条件选股历史」里，若不单独成组，
#: 取消回测或选股会把实盘会话依赖一起清掉。
LIVE_DEPS_TABLES = (
    "portfolio_strategies",
    "portfolio_pools",
    "strategies",
    "formulas",
    "formula_signals",
    "stock_pools",
    "stock_pool_stocks",
    "stock_pool_memberships",
)

SELECTION_TABLES = (
    "selection_schemes",
    "selection_scheme_versions",
    "selection_runs",
    "selection_snapshots",
    "selection_snapshot_stocks",
    "selection_gp_snapshots",
    "selection_wh_meta",
    "selection_wh_stocks",
    "selection_wh_fin",
    "selection_wh_dividend",
    "selection_factor_validations",
    "selection_sector_membership",
    "selection_wh_state",
    "selection_wh_daily",
    "selection_wh_build_progress",
    "selection_pool_intervals",
    "selection_pool_recalls",
)

CHAN_TABLES = (
    "chan_order_sheet",
    "chan_backtest_run",
    "chan_audit_log",
    # 复盘结果库（1.0.15）：随种子回灌的历史报告/信号，纳入运维清理与统计口径。
    "chan_review_run",
    "chan_review_signal",
    "board_industries",
    "board_runs",
    "board_industry_snapshots",
    "board_stock_snapshots",
)

#: 组顺序与安装器数据处置页一致。``key_tables`` 只用于页面展示行数。
GROUPS = (
    {
        "id": "live",
        "label": "实盘交易数据",
        "tables": LIVE_TABLES,
        "key_tables": (
            "live_sessions", "live_orders", "live_trades",
            "live_account_snapshots", "live_reconciliation_reports",
            "live_signals", "live_daily_risk_judgements",
        ),
        "files": (),
    },
    {
        "id": "live_deps",
        "label": "实盘依赖基础配置",
        "tables": LIVE_DEPS_TABLES,
        "key_tables": (
            "portfolio_strategies", "strategies", "stock_pools",
            "stock_pool_stocks",
        ),
        "files": (),
    },
    {
        "id": "backtest",
        "label": "回测与策略",
        "tables": BACKTEST_TABLES,
        "key_tables": (
            "backtest_records", "backtest_trades", "backtest_daily_snapshots",
        ),
        "files": (),
    },
    {
        "id": "selection",
        "label": "条件选股历史",
        "tables": SELECTION_TABLES,
        "key_tables": (
            "selection_schemes", "selection_snapshots", "selection_wh_meta",
        ),
        "files": ("data/selection_wide_build_state.json",),
    },
    {
        "id": "chan",
        "label": "缠论与行业指数",
        "tables": CHAN_TABLES,
        "key_tables": ("chan_order_sheet", "chan_backtest_run", "board_industries"),
        "files": ("data/chan", "data/chan_reports"),
    },
    {
        "id": "market",
        "label": "行情数据",
        "tables": (),
        "key_tables": (),
        "files": (
            "data/minute_store.sqlite3",
            "data/minute_store.sqlite3-wal",
            "data/minute_store.sqlite3-shm",
            "data/kline_ledger.sqlite3",
            "data/kline_ledger.sqlite3-wal",
            "data/kline_ledger.sqlite3-shm",
            "data/kline_cache",
        ),
    },
    {
        "id": "config",
        "label": "配置",
        "tables": (),
        "key_tables": (),
        # config.yaml 由安装器在覆盖程序文件前处理（勾选保留/未勾选归档），
        # 首启不重复搬动，避免把用户刚填的配置又移走。
        "files": (),
    },
)

GROUP_IDS = tuple(g["id"] for g in GROUPS)


def normalize_groups(raw: Iterable) -> set:
    """把安装器标记里的组 id 收敛到已知集合；勾选实盘时强制补依赖组。"""
    known = set(GROUP_IDS)
    checked = {str(x) for x in (raw or []) if str(x) in known}
    if "live" in checked:
        # 防止调用方绕过安装器 UI：实盘恢复依赖组合策略/策略/公式/股票池
        checked.add("live_deps")
    return checked


def foreign_key_violations(db_path) -> list:
    """PRAGMA foreign_key_check：返回违规行（空列表=通过）。"""
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        return [tuple(row) for row in con.execute("PRAGMA foreign_key_check")]
    finally:
        con.close()


def group_by_id(gid: str) -> dict:
    for group in GROUPS:
        if group["id"] == gid:
            return group
    raise KeyError(gid)


# ---------------------------------------------------------------- 清理实现
def _archive_path(src: Path, dest_dir: Path) -> None:
    """把文件/目录移入归档目录；同名时加序号，绝不删除。"""
    if not src.exists():
        return
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    index = 1
    while dest.exists():
        dest = dest_dir / ("%s.%d" % (src.name, index))
        index += 1
    shutil.move(str(src), str(dest))
    logger.warning("数据组清理：已归档 %s → %s", src, dest)


def _delete_tables(db_path: Path, tables: Iterable[str]) -> list:
    """DELETE 指定表的全部行（不删表、不删库；临时关闭外键约束）。"""
    wanted = set(tables)
    if not wanted:
        return []
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        existing = {
            str(row[0])
            for row in con.execute(
                "select name from sqlite_master where type='table'")
        }
        deleted = []
        for table in sorted(wanted & existing):
            con.execute('DELETE FROM "%s"' % table)
            deleted.append(table)
        con.commit()
        return deleted
    finally:
        con.close()


def apply_group_selection(db_path, marker: dict) -> dict:
    """按安装器标记清理未勾选的数据组；返回摘要供日志取证。

    ``marker["groups"]`` 是勾选保留的组 id；缺失/非法时按「全部保留」处理，
    避免误删（宁可不清理，也不能把用户勾选的数据清掉）。
    """
    db_path = Path(db_path)
    data_root = db_path.parent.parent  # <root>/data/dev.db → <root>
    checked = normalize_groups(marker.get("groups")) if marker.get("groups") is not None else set(GROUP_IDS)
    unchecked = [g for g in GROUPS if g["id"] not in checked]

    stamp = str(marker.get("stamp") or marker.get("created_at") or "unknown")
    stamp = "".join(ch for ch in stamp if ch.isdigit() or ch == "-") or "unknown"
    archive_root = data_root / "data" / "backup" / ("install-" + stamp) / "unchecked"

    summary = {"checked": sorted(checked), "deleted_tables": {}, "archived": []}
    for group in unchecked:
        deleted = _delete_tables(db_path, group["tables"])
        if deleted:
            summary["deleted_tables"][group["id"]] = deleted
            logger.warning(
                "数据组清理：未勾选「%s」，已清空 %d 张表（%s）",
                group["label"], len(deleted), ", ".join(deleted))
        for rel in group["files"]:
            src = data_root / rel
            if src.exists():
                _archive_path(src, archive_root / group["id"] / Path(rel).parent)
                summary["archived"].append(str(src))
    return summary


def copy_checked_files(source_root, target_root, checked_groups, only_missing: bool = True) -> list:
    """数据根不一致时，把勾选组的文件型资源补到新数据根（默认只补缺失项）。"""
    source_root = Path(source_root)
    target_root = Path(target_root)
    if source_root.resolve() == target_root.resolve():
        return []
    copied = []
    for gid in normalize_groups(checked_groups):
        for rel in group_by_id(gid)["files"]:
            src = source_root / rel
            dst = target_root / rel
            if not src.exists():
                continue
            if only_missing and dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            copied.append(str(rel))
            logger.warning("数据组迁移：%s 已从旧数据根复制到 %s", rel, target_root)
    return copied
