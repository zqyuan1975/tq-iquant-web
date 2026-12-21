# -*- coding: utf-8 -*-
"""安装器离线数据库探针（由旧版 tq-iquant.exe --py-subproc 执行）。

安装器数据处置页需要在不启动平台的前提下读取旧 ``dev.db``：给出版本、大小、
各组表行数，并在覆盖程序文件前用 ``VACUUM INTO`` 生成一致性快照 + 升级标记。

用法（由 packaging/installer.iss 调用）：
    tq-iquant.exe --py-subproc db_probe.py stats <dev.db> <数据根> <覆盖区间清单> <输出文件>
    tq-iquant.exe --py-subproc db_probe.py preserve <dev.db> <数据根> \
        <快照目录> <标记文件> <保留份数> <旧版本号> <勾选组,逗号分隔> <时间戳> <输出文件>

只使用标准库 + sqlite3，兼容旧版封装 exe 自带的 Python；不改写业务库
（stats 只读；preserve 只读源库并写新文件）。
"""
import json
import os
import sqlite3
import sys

# ---------------------------------------------------------------- 数据组清单
# 与 main/core/data_groups.py 保持一致；这里单独写一份是因为本脚本运行在
# 旧版 exe 里，不能 import 新版模块。
GROUPS = [
    ("live", "实盘交易数据", [
        "live_sessions", "live_session_portfolios", "live_orders", "live_trades",
        "live_signals", "live_account_snapshots", "live_account_position_snapshots",
        "live_position_peaks", "live_position_scope", "live_daily_risk_judgements",
        "live_decision_events", "live_decision_ack_logs", "live_approval_queue",
        "live_manual_actions", "live_portfolio_daily", "live_cash_flows",
        "live_corporate_actions", "live_reconciliation_reports",
        "live_reconciliation_diffs", "live_session_pending_changes",
        "live_baseline_resets", "live_out_of_pool_decisions", "live_gate_snapshots",
        "live_global_switches", "live_capital_shadow", "live_external_signals",
        "live_external_signal_slots", "live_bar_order_marks", "capital_pairings",
        "capital_pairing_plans", "capital_pairing_evals", "capital_pairing_health_daily",
        "cash_outlets", "cash_outlet_ops",
    ], [
        "live_sessions", "live_orders", "live_trades", "live_account_snapshots",
        "live_reconciliation_reports", "live_signals", "live_daily_risk_judgements",
    ], []),
    ("live_deps", "实盘依赖基础配置", [
        "portfolio_strategies", "portfolio_pools", "strategies", "formulas",
        "formula_signals", "stock_pools", "stock_pool_stocks", "stock_pool_memberships",
    ], ["portfolio_strategies", "strategies", "stock_pools", "stock_pool_stocks"], []),
    ("backtest", "回测与策略", [
        "backtest_records", "backtest_trades", "backtest_daily_snapshots",
        "backtest_evaluations", "backtest_decision_events", "backtest_run_groups",
        "backtest_crisis_alphas", "backtest_market_regime_analyses",
        "backtest_persistence_analyses", "backtest_robustness_analyses",
        "incremental_backtest_checkpoints", "incremental_backtest_days",
        "incremental_backtest_validations", "walk_forward_runs", "param_perturb_runs",
    ], ["backtest_records", "backtest_trades", "backtest_daily_snapshots"], []),
    ("selection", "条件选股历史", [
        "selection_schemes", "selection_scheme_versions", "selection_runs",
        "selection_snapshots", "selection_snapshot_stocks", "selection_gp_snapshots",
        "selection_wh_meta", "selection_wh_stocks", "selection_wh_fin",
        "selection_wh_dividend", "selection_factor_validations", "selection_sector_membership",
        "selection_wh_state", "selection_wh_daily", "selection_wh_build_progress",
        "selection_pool_intervals", "selection_pool_recalls",
    ], ["selection_schemes", "selection_snapshots", "selection_wh_meta"],
     ["data/selection_wide_build_state.json"]),
    ("chan", "缠论与行业指数", [
        "chan_order_sheet", "chan_backtest_run", "chan_audit_log",
        "chan_review_run", "chan_review_signal",
        "board_industries", "board_runs", "board_industry_snapshots",
        "board_stock_snapshots",
    ], ["chan_order_sheet", "chan_backtest_run", "board_industries"],
     ["data/chan", "data/chan_reports"]),
    ("market", "行情数据", [], [], [
        "data/minute_store.sqlite3", "data/minute_store.sqlite3-wal",
        "data/minute_store.sqlite3-shm", "data/kline_ledger.sqlite3",
        "data/kline_ledger.sqlite3-wal", "data/kline_ledger.sqlite3-shm",
        "data/kline_cache",
    ]),
    ("config", "配置", [], [], ["config.yaml"]),
]


def _connect_ro(path):
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def _table_names(con):
    return set(
        r[0] for r in con.execute(
            "select name from sqlite_master where type='table' and name not like 'sqlite_%'"))


def _dbstat_size(con, tables):
    try:
        total = 0
        for table in tables:
            row = con.execute("select sum(pgsize) from dbstat where name=?", (table,)).fetchone()
            total += int(row[0] or 0)
        return total
    except sqlite3.Error:
        return None


def _path_size(path):
    if not os.path.exists(path):
        return 0
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _safe_max(con, sql):
    try:
        row = con.execute(sql).fetchone()
        return str(row[0]) if row and row[0] is not None else ""
    except sqlite3.Error:
        return ""


def _old_coverage(db, root):
    """旧安装各数据组的覆盖到日期（取各组时间序列的最大日期）。"""
    out = {"live": "", "live_deps": "", "backtest": "", "selection": "",
           "chan": "", "market": "", "config": ""}
    con = _connect_ro(db)
    try:
        names = _table_names(con)
        if "live_trades" in names:
            out["live"] = _safe_max(con, 'select max(trade_time) from "live_trades"')
        if not out["live"] and "live_sessions" in names:
            out["live"] = _safe_max(con, 'select max(created_at) from "live_sessions"')
        if "backtest_records" in names:
            out["backtest"] = _safe_max(con, 'select max(end_date) from "backtest_records"')
        if "selection_wh_daily" in names:
            out["selection"] = _safe_max(con, 'select max(trade_date) from "selection_wh_daily"')
        if "board_industry_snapshots" in names:
            out["chan"] = _safe_max(con, 'select max(as_of) from "board_industry_snapshots"')
    finally:
        con.close()
    minute = os.path.join(root, "data", "minute_store.sqlite3")
    if os.path.isfile(minute):
        try:
            mcon = _connect_ro(minute)
            try:
                out["market"] = _safe_max(mcon, "select max(bar_time) from minute_bars")
            finally:
                mcon.close()
        except sqlite3.Error:
            pass
    for key in out:
        if out[key]:
            out[key] = out[key][:10]
    return out


def _package_coverage(manifest_path):
    """随包基础数据覆盖情况（来自 selection_seed manifest）。"""
    info = {"present": False, "bytes": 0, "as_of": "", "chan_as_of": "",
            "tables": 0, "schema": "", "source": ""}
    if not manifest_path or not os.path.isfile(manifest_path):
        return info
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return info
    seed = data.get("seed")
    meta = seed if isinstance(seed, dict) else data
    as_of = meta.get("as_of") or {}
    tables = meta.get("tables") or []
    info["present"] = True
    info["tables"] = len(tables) if isinstance(tables, list) else int(tables or 0)
    info["schema"] = str(meta.get("schema_version") or "")
    info["as_of"] = str(as_of.get("selection_wh_daily") or "")
    info["chan_as_of"] = str(as_of.get("board_industry_snapshots") or "")
    seed_dir = os.path.dirname(manifest_path)
    for name in ("selection_seed.sqlite3.gz", "selection_seed.sqlite3"):
        candidate = os.path.join(seed_dir, name)
        if os.path.isfile(candidate):
            info["bytes"] = os.path.getsize(candidate)
            info["source"] = name
            break
    return info


def collect(db, root, manifest_path=""):
    """返回 key=value 行列表（stats 页展示用）。"""
    lines = []
    lines.append("db_bytes=%d" % (os.path.getsize(db) if os.path.isfile(db) else 0))
    con = _connect_ro(db)
    try:
        names = _table_names(con)
        lines.append("table_count=%d" % len(names))
        try:
            vers = [str(r[0]) for r in con.execute("select version_num from alembic_version")]
            lines.append("alembic=%s" % (",".join(vers) if vers else "empty"))
        except sqlite3.Error:
            lines.append("alembic=missing")
        for gid, _label, tables, key_tables, files in GROUPS:
            size = _dbstat_size(con, tables) if tables else None
            if files:
                file_size = sum(_path_size(os.path.join(root, rel)) for rel in files)
                size = (size or 0) + file_size
            lines.append("group.%s.size=%s" % (gid, "" if size is None else int(size)))
            for table in key_tables:
                try:
                    n = con.execute('select count(*) from "%s"' % table).fetchone()[0]
                except sqlite3.Error:
                    n = 0
                lines.append("group.%s.%s=%d" % (gid, table, int(n)))
    finally:
        con.close()

    old_cov = _old_coverage(db, root)
    for gid, value in old_cov.items():
        lines.append("old.%s.as_of=%s" % (gid, value))

    pkg = _package_coverage(manifest_path)
    lines.append("package.present=%d" % (1 if pkg["present"] else 0))
    lines.append("package.bytes=%d" % pkg["bytes"])
    lines.append("package.tables=%d" % pkg["tables"])
    lines.append("package.schema=%s" % pkg["schema"])
    lines.append("package.source=%s" % pkg["source"])
    lines.append("package.selection.as_of=%s" % pkg["as_of"])
    lines.append("package.chan.as_of=%s" % pkg["chan_as_of"])
    lines.append("package.live.as_of=")
    lines.append("package.live_deps.as_of=")
    lines.append("package.backtest.as_of=")
    lines.append("package.market.as_of=")
    lines.append("package.config.as_of=")
    return lines


def write_lines(out, lines):
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _sql_literal(text):
    return "'" + str(text).replace("'", "''") + "'"


def preserve(db, root, snapshot_dir, marker_path, keep, version, groups, stamp, out):
    """VACUUM INTO 快照（保留最近 keep 份）+ 写升级标记。"""
    if not os.path.isfile(db):
        raise RuntimeError("旧数据库不存在：%s" % db)
    if not os.path.isdir(snapshot_dir):
        os.makedirs(snapshot_dir)
    stamp = stamp or "unknown"
    target = os.path.join(snapshot_dir, "pre-upgrade-%s.db" % stamp)
    index = 1
    while os.path.exists(target):
        target = os.path.join(snapshot_dir, "pre-upgrade-%s-%d.db" % (stamp, index))
        index += 1

    con = sqlite3.connect(db, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=10000")
        con.execute("VACUUM INTO %s" % _sql_literal(target))
    finally:
        con.close()

    # 只保留最近 keep 份（文件名带时间戳，字典序即时间序）
    snaps = sorted(
        name for name in os.listdir(snapshot_dir)
        if name.startswith("pre-upgrade-") and name.endswith(".db"))
    for name in snaps[:-max(int(keep), 1)]:
        try:
            os.remove(os.path.join(snapshot_dir, name))
        except OSError:
            pass

    counts = {}
    snap_con = _connect_ro(target)
    try:
        names = _table_names(snap_con)
        rows = {}
        for _gid, _label, _tables, key_tables, _files in GROUPS:
            for table in key_tables:
                try:
                    rows[table] = int(
                        snap_con.execute('select count(*) from "%s"' % table).fetchone()[0])
                except sqlite3.Error:
                    rows[table] = 0
        counts = {"table_count": len(names), "rows": rows}
    finally:
        snap_con.close()

    marker_dir = os.path.dirname(marker_path)
    if marker_dir and not os.path.isdir(marker_dir):
        os.makedirs(marker_dir)
    marker = {
        "mode": "groups",
        "app_version": version,
        "db_path": os.path.abspath(db),
        "source_root": os.path.abspath(root),
        "snapshot": os.path.abspath(target),
        "stamp": stamp,
        "groups": [g for g in str(groups).split(",") if g],
        "counts": counts,
    }
    with open(marker_path, "w", encoding="utf-8") as fh:
        json.dump(marker, fh, ensure_ascii=False, indent=2)
    write_lines(out, ["snapshot=%s" % os.path.abspath(target),
                      "table_count=%d" % counts["table_count"]])
    return 0


def main(argv):
    if len(argv) < 2:
        return 2
    action = argv[0]
    if action == "stats":
        db, root, manifest_path, out = argv[1], argv[2], argv[3], argv[4]
        write_lines(out, collect(db, root, manifest_path))
        return 0
    if action == "preserve":
        (db, root, snapshot_dir, marker_path,
         keep, version, groups, stamp, out) = argv[1:10]
        return preserve(db, root, snapshot_dir, marker_path, keep, version,
                        groups, stamp, out)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as exc:  # noqa: BLE001 — 失败必须让安装器感知（非零退出）
        sys.stderr.write("db_probe failed: %s: %s\n" % (type(exc).__name__, exc))
        raise SystemExit(1)
