"""数据层自检：分钟库台账、日线/1m 一致性、快照语义、对账与单据台账。

全部使用 ``tmp_path`` 下的合成库/目录，绝不触碰真实的 dev.db 与分钟库。
"""
from __future__ import annotations

import datetime
import sqlite3
import struct
import pytest

from core.selfcheck import runner
from core.selfcheck.checks import data as db
from core.selfcheck.common import CheckSkipped, open_readonly
from core.selfcheck.model import BLOCKING, HINT, RISK
from core.selfcheck.paths import Paths

MINUTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS minute_bars (
    code TEXT NOT NULL, period TEXT NOT NULL, bar_time TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume INTEGER, amount REAL,
    source TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (code, period, bar_time)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS minute_label_gaps (
    source TEXT NOT NULL, trade_date TEXT NOT NULL, code TEXT NOT NULL,
    period TEXT NOT NULL, missing_labels TEXT NOT NULL,
    expected_total INTEGER NOT NULL, actual_total INTEGER NOT NULL,
    morning_count INTEGER NOT NULL, afternoon_count INTEGER NOT NULL,
    known_lunch_mapping INTEGER NOT NULL, affects_judgment INTEGER NOT NULL,
    detail TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (source, trade_date, code, period)) WITHOUT ROWID;
"""

MINUTE_SCHEMA_WITH_QUALITY = """
CREATE TABLE IF NOT EXISTS minute_bars (
    code TEXT NOT NULL, period TEXT NOT NULL, bar_time TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume INTEGER, amount REAL,
    source TEXT NOT NULL, quality INTEGER NOT NULL DEFAULT 2,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code, period, bar_time)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS minute_label_gaps (
    source TEXT NOT NULL, trade_date TEXT NOT NULL, code TEXT NOT NULL,
    period TEXT NOT NULL, missing_labels TEXT NOT NULL,
    expected_total INTEGER NOT NULL, actual_total INTEGER NOT NULL,
    morning_count INTEGER NOT NULL, afternoon_count INTEGER NOT NULL,
    known_lunch_mapping INTEGER NOT NULL, affects_judgment INTEGER NOT NULL,
    detail TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (source, trade_date, code, period)) WITHOUT ROWID;
"""

DEV_SCHEMA = """
CREATE TABLE live_account_snapshots (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, engine TEXT,
    captured_at TEXT, total_asset REAL, available_cash REAL,
    market_value REAL, created_at TEXT);
CREATE TABLE live_reconciliation_diffs (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, portfolio_strategy_id INTEGER,
    diff_type TEXT, stock_code TEXT, expected REAL, actual REAL, delta REAL,
    status TEXT, resolution TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE live_reconciliation_reports (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, report_date TEXT,
    engine TEXT, positions_total INTEGER, positions_matched INTEGER,
    positions_diff INTEGER, cash_expected REAL, cash_actual REAL,
    cash_diff REAL, equity_expected REAL, equity_actual REAL,
    equity_deviation_pct REAL, order_count INTEGER, trade_count INTEGER,
    detail TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE live_external_signals (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, slot_id INTEGER,
    source TEXT, raw_line TEXT, code TEXT, name TEXT, formula_name TEXT,
    period TEXT, signal_time TEXT, price REAL, direction TEXT, status TEXT,
    reason TEXT, order_ids TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE live_external_signal_slots (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, code TEXT, trade_date TEXT,
    direction TEXT, formula_name TEXT, period TEXT, first_time TEXT,
    last_time TEXT, trigger_count INTEGER, latest_price REAL, status TEXT,
    status_reason TEXT, injected_at TEXT, injected_price REAL,
    superseded_count INTEGER, drift_alerted INTEGER, drift_last_price REAL,
    verify_status TEXT, verify_reason TEXT, verify_at TEXT,
    created_at TEXT, updated_at TEXT);
CREATE TABLE chan_order_sheet (
    id INTEGER PRIMARY KEY, trade_date TEXT, created_at TEXT, code TEXT,
    name TEXT, source TEXT, signal_name TEXT, signal_type TEXT,
    target_ratio REAL, stop_price REAL, tier TEXT, risk_checks TEXT,
    snapshot TEXT, status TEXT, engine TEXT, order_ref TEXT,
    broker_order_id TEXT, filled_qty INTEGER, filled_price REAL,
    operator TEXT, approved_at TEXT, note TEXT, submitted_at TEXT,
    requote_attempts INTEGER);
CREATE TABLE live_orders (
    id INTEGER PRIMARY KEY, live_session_id INTEGER, portfolio_strategy_id INTEGER,
    strategy_id INTEGER, stock_code TEXT, trade_type TEXT, order_type TEXT,
    price REAL, quantity INTEGER, filled_quantity INTEGER, filled_price REAL,
    status TEXT, error_message TEXT, signal_name TEXT, signal_type TEXT,
    bar_time TEXT, created_at TEXT, updated_at TEXT, order_ref TEXT,
    bridge_order_id TEXT, orig_quantity INTEGER, baseline_version INTEGER,
    split_group TEXT, split_seq INTEGER, split_total INTEGER,
    requote_attempt INTEGER);
"""


def _paths(tmp_path, **overrides) -> Paths:
    base = {
        "config_path": tmp_path / "config.yaml",
        "database_path": tmp_path / "data" / "dev.db",
        "minute_store_path": tmp_path / "data" / "minute_store.sqlite3",
        "logs_dir": tmp_path / "logs",
        "reports_dir": tmp_path / "logs" / "selfcheck",
        "dist_dir": tmp_path / "dist" / "tq-iquant",
        "alembic_dir": tmp_path / "main" / "alembic",
    }
    base.update(overrides)
    return Paths.resolve(tmp_path, **base)


def _make_minute_store(path, version="3", codes=("000001", "600000"),
                       day="2026-11-30"):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(MINUTE_SCHEMA)
    conn.execute("insert into minute_meta(k, v) values('schema_version', ?)",
                 (version,))
    for code in codes:
        for minute in ("09:31", "09:32"):
            conn.execute(
                "insert into minute_bars values(?,?,?,?,?,?,?,?,?,?,?)",
                (code, "1m", f"{day} {minute}", 10.0, 10.1, 9.9, 10.0,
                 100, 1000.0, "tdx7709", "2026-11-30T15:05:00"))
    conn.commit()
    conn.close()


def _make_migrated_minute_store(path, day="2026-11-30",
                                real_codes=("000001", "600000"),
                                snapshot_codes=("300750",)):
    """已迁移到 schema 4 的分钟库：有 ``quality`` 列，快照合成行 quality=0。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(MINUTE_SCHEMA_WITH_QUALITY)
    conn.execute("insert into minute_meta(k, v) values('schema_version', '4')")
    for code in real_codes:
        for minute in ("09:31", "09:32"):
            conn.execute(
                "insert into minute_bars values(?,?,?,?,?,?,?,?,?,?,?,?)",
                (code, "1m", f"{day} {minute}", 10.0, 10.1, 9.9, 10.0,
                 100, 1000.0, "tdx7709", 2, "2026-11-30T15:05:00"))
    for code in snapshot_codes:
        conn.execute(
            "insert into minute_bars values(?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, "1m", f"{day} 09:31", 10.0, 10.1, 9.9, 10.0,
             100, None, "snapshot_synth", 0, "2026-11-30T09:32:00"))
    conn.commit()
    conn.close()


def _insert_ledger_row(path, source="tdx7709", code="000001",
                       day="2026-11-30"):
    conn = sqlite3.connect(path)
    conn.execute(
        "insert into minute_label_gaps values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (source, day, code, "1m", f'["{day} 11:30"]',
         240, 239, 119, 120, 1, 0, None, "2026-11-30T15:05:00"))
    conn.commit()
    conn.close()


def _make_devdb(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(DEV_SCHEMA)
    conn.commit()
    conn.close()


def test_open_readonly_never_creates_missing_file(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(CheckSkipped):
        open_readonly(missing)
    assert not missing.exists()


def test_minute_schema_version_mismatch_is_risk(tmp_path):
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, version="1")
    findings = db.check_minute_schema(_paths(tmp_path))
    assert [f.code for f in findings] == ["minute_schema_version"]
    assert findings[0].severity == RISK


def test_minute_schema_v2_is_hint_not_risk(tmp_path):
    """2→3 只加派生表，旧库在首次写入自动升级：不该在升级前报风险。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, version="2")
    findings = db.check_minute_schema(_paths(tmp_path))
    assert [f.code for f in findings] == ["minute_schema_version"]
    assert findings[0].severity == HINT
    assert "自动升级" in findings[0].detail


def test_minute_schema_ok(tmp_path):
    """已迁移到 4（含 quality 列）的库：schema 项不报任何问题。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_migrated_minute_store(store)
    assert db.check_minute_schema(_paths(tmp_path)) == []


def test_minute_schema_v3_still_reported(tmp_path):
    """未迁移的 3 仍按原逻辑报：库内与代码期望（4）不一致 → RISK。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, version="3")
    findings = db.check_minute_schema(_paths(tmp_path))
    assert [f.code for f in findings] == ["minute_schema_version"]
    assert findings[0].severity == RISK
    assert "'4'" in findings[0].detail


def test_gap_ledger_flags_uncovered_codes_and_judgement_gaps(tmp_path):
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, codes=("000001", "600000"))
    conn = sqlite3.connect(store)
    conn.execute(
        "insert into minute_label_gaps values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("tdx7709", "2026-11-30", "000001", "1m", '["2026-11-30 11:30"]',
         240, 239, 119, 120, 1, 1, None, "2026-11-30T15:05:00"))
    conn.commit()
    conn.close()
    findings = db.check_minute_gap_ledger(_paths(tmp_path))
    codes = {f.code for f in findings}
    assert "minute_ledger_incomplete" in codes
    assert "minute_gap_affects_judgment" in codes
    affects = [f for f in findings if f.code == "minute_gap_affects_judgment"][0]
    assert affects.severity == HINT
    assert affects.count == 1


def test_gap_ledger_missing_rows_is_hint(tmp_path):
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store)
    findings = db.check_minute_gap_ledger(_paths(tmp_path))
    assert [f.code for f in findings] == ["minute_ledger_missing"]
    assert findings[0].severity == HINT


def test_minute_store_stale_is_hint(tmp_path):
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, day="2020-01-02")
    findings = db.check_minute_freshness(_paths(tmp_path))
    assert [f.code for f in findings] == ["minute_store_stale"]


# ---------------------------------------------------------------------------
# quality 列探测：快照合成行（quality=0）不算真 bar（2026-12-25）
# ---------------------------------------------------------------------------

def test_gap_ledger_ignores_snapshot_rows_on_migrated_store(tmp_path):
    """已迁移库：quality=0 的快照行不进覆盖统计，也不报「未登记缺口源」。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_migrated_minute_store(store)  # 真 bar 000001/600000 + 快照行 300750
    _insert_ledger_row(store)           # 台账只登记 000001 一只

    findings = db.check_minute_gap_ledger(_paths(tmp_path))
    codes = [f.code for f in findings]

    assert "minute_ledger_missing_source" not in codes
    # 真 bar 计数与改动前逐字一致：库内 2 只 vs 台账 1 只 → 缺 1 只
    incomplete = [f for f in findings if f.code == "minute_ledger_incomplete"]
    assert len(incomplete) == 1
    assert incomplete[0].count == 1
    assert all("snapshot_synth" not in f.subject for f in findings)


def test_gap_ledger_without_quality_column_keeps_old_semantics(tmp_path):
    """未迁移库（无 quality 列）：不抛异常，快照源照旧算「未登记缺口源」。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store)
    conn = sqlite3.connect(store)
    conn.execute(
        "insert into minute_bars values(?,?,?,?,?,?,?,?,?,?,?)",
        ("300750", "1m", "2026-11-30 09:31", 10.0, 10.1, 9.9, 10.0,
         100, None, "snapshot_synth", "2026-11-30T09:32:00"))
    conn.commit()
    conn.close()
    _insert_ledger_row(store)

    findings = db.check_minute_gap_ledger(_paths(tmp_path))
    codes = [f.code for f in findings]

    assert "minute_ledger_missing_source" in codes
    missing = [f for f in findings
               if f.code == "minute_ledger_missing_source"][0]
    assert missing.subject.endswith(":snapshot_synth")


def test_quality_column_probe_caches_pragma(tmp_path):
    """同一份库连续探测只打一次 pragma（探测结果缓存）。"""
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_migrated_minute_store(store)
    db._QUALITY_COLUMN_CACHE.clear()
    conn = open_readonly(store)
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert db._minute_has_quality(conn, store) is True
        assert db._minute_has_quality(conn, store) is True
    finally:
        conn.set_trace_callback(None)
        conn.close()

    pragmas = [sql for sql in statements if "pragma" in sql.lower()]
    assert len(pragmas) == 1
    assert list(db._QUALITY_COLUMN_CACHE.values()) == [True]


def test_snapshot_time_semantics_flags_skew(tmp_path):
    dev = tmp_path / "data" / "dev.db"
    _make_devdb(dev)
    conn = sqlite3.connect(dev)
    # 自检只看近 7 天，写死日期会随运行日漂移成「刚好第 7 天」而失效
    recent = (datetime.datetime.now() - datetime.timedelta(hours=2)).strftime(
        "%Y-%m-%d %H:%M:%S")
    skewed = (datetime.datetime.now() - datetime.timedelta(hours=10)).strftime(
        "%Y-%m-%d %H:%M:%S")
    conn.execute("insert into live_account_snapshots(id, live_session_id, engine,"
                 " captured_at, created_at) values(1, 1, 'tdx', ?, ?)",
                 (recent, recent))
    conn.execute("insert into live_account_snapshots(id, live_session_id, engine,"
                 " captured_at, created_at) values(2, 1, 'tdx', ?, ?)",
                 (recent, skewed))
    conn.commit()
    conn.close()
    findings = db.check_snapshot_time_semantics(_paths(tmp_path))
    assert [f.code for f in findings] == ["snapshot_time_semantics"]
    assert findings[0].severity == RISK
    assert findings[0].count == 1


def test_reconciliation_pending_is_risk(tmp_path):
    dev = tmp_path / "data" / "dev.db"
    _make_devdb(dev)
    conn = sqlite3.connect(dev)
    conn.execute("insert into live_reconciliation_diffs(diff_type, status)"
                 " values('cash', 'pending')")
    # 用当天日期：report_stale 判定按 age > RECON_REPORT_STALE_DAYS，
    # 写死 2026-11-30 会随时间推移多出一条无关 HINT，污染本用例断言。
    conn.execute("insert into live_reconciliation_reports(report_date)"
                 " values(?)", (datetime.date.today().isoformat(),))
    conn.commit()
    conn.close()
    findings = db.check_reconciliation(_paths(tmp_path))
    assert [f.code for f in findings] == ["recon_pending"]
    assert findings[0].severity == RISK


def test_order_sheet_submitted_stale_is_risk(tmp_path):
    dev = tmp_path / "data" / "dev.db"
    _make_devdb(dev)
    conn = sqlite3.connect(dev)
    conn.execute(
        "insert into chan_order_sheet(id, code, status, created_at, submitted_at)"
        " values(1, '000001', 'submitted', datetime('now','-3 hours'),"
        " datetime('now','-2 hours'))")
    conn.commit()
    conn.close()
    findings = db.check_order_sheet_ledger(_paths(tmp_path))
    assert [f.code for f in findings] == ["chan_order_submitted_stale"]
    assert findings[0].severity == RISK


def test_external_slot_injected_without_time_is_risk(tmp_path):
    dev = tmp_path / "data" / "dev.db"
    _make_devdb(dev)
    conn = sqlite3.connect(dev)
    conn.execute("insert into live_external_signal_slots(status, injected_at)"
                 " values('injected', null)")
    conn.commit()
    conn.close()
    findings = db.check_external_signal_ledger(_paths(tmp_path))
    assert [f.code for f in findings] == ["external_slot_missing_time"]
    assert findings[0].severity == RISK


def _write_daily(path, day_int, close):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = struct.pack("<IIIIIfII", day_int, int(close * 100),
                          int(close * 100), int(close * 100),
                          int(close * 100), 1.0, 1000, 0)
    path.write_bytes(payload)


def test_daily_vs_minute_detects_close_divergence(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DAILY_MIN_SAMPLE", 1)
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, codes=("000001",), day="2026-11-30")
    tdx = tmp_path / "tdx"
    _write_daily(tdx / "vipdoc" / "sz" / "lday" / "sz000001.day",
                 20261130, 8.0)
    paths = _paths(tmp_path)
    paths.config_path.write_text(f"tdx_path: '{tdx.as_posix()}'\n",
                                 encoding="utf-8")
    findings = db.check_daily_vs_minute(paths)
    assert [f.code for f in findings] == ["daily_minute_close_diff"]
    assert findings[0].severity == RISK


def test_daily_vs_minute_consistent_has_no_finding(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DAILY_MIN_SAMPLE", 1)
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store, codes=("000001",), day="2026-11-30")
    tdx = tmp_path / "tdx"
    _write_daily(tdx / "vipdoc" / "sz" / "lday" / "sz000001.day",
                 20261130, 10.0)
    paths = _paths(tmp_path)
    paths.config_path.write_text(f"tdx_path: '{tdx.as_posix()}'\n",
                                 encoding="utf-8")
    assert db.check_daily_vs_minute(paths) == []


def test_daily_vs_minute_skips_without_tdx(tmp_path):
    store = tmp_path / "data" / "minute_store.sqlite3"
    _make_minute_store(store)
    with pytest.raises(CheckSkipped):
        db.check_daily_vs_minute(_paths(tmp_path))


def test_run_reports_skipped_for_missing_database(tmp_path):
    results = db.run(_paths(tmp_path), runner.Options())
    statuses = {r.name: r.status for r in results}
    assert statuses["snapshot_time_semantics"] == "skipped"
    assert statuses["minute_schema"] == "skipped"
    # 跳过不是失败，但也不能伪装成通过
    assert all(r.status != "error" for r in results)


# ---------------------------------------------------------------------------
# 指数成分池同步新鲜度
# ---------------------------------------------------------------------------

INDEX_POOL_SCHEMA = """
CREATE TABLE stock_pools (
    id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    synced_at TEXT, created_at TEXT, source TEXT, index_code TEXT,
    dynamic_membership INTEGER NOT NULL DEFAULT 0, member_digest TEXT,
    member_version INTEGER NOT NULL DEFAULT 0, last_change_at TEXT);
"""


def _make_index_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(INDEX_POOL_SCHEMA)
    conn.executemany(
        "insert into stock_pools(code, name, synced_at, source) values(?,?,?,?)",
        [(code, name, synced_at, "tq_index") for code, name, synced_at in rows])
    conn.commit()
    conn.close()


def _days_ago(days: int) -> str:
    day = datetime.date.today() - datetime.timedelta(days=days)
    return f"{day.isoformat()} 15:30:00"


def test_index_pool_never_synced_is_risk(tmp_path):
    _make_index_db(tmp_path / "data" / "dev.db",
                   [("000300", "沪深300", None), ("399370", "国证成长", None)])

    findings = db.check_index_pool_sync(_paths(tmp_path))

    assert [f.code for f in findings] == ["index_pool_never_synced"]
    assert findings[0].severity == RISK


def test_index_pool_stale_is_risk(tmp_path):
    _make_index_db(tmp_path / "data" / "dev.db", [
        ("000300", "沪深300", _days_ago(3)),
        ("399370", "国证成长", _days_ago(40)),
    ])

    findings = db.check_index_pool_sync(_paths(tmp_path))

    assert [f.code for f in findings] == ["index_pool_stale"]
    assert findings[0].severity == RISK
    assert findings[0].count == 1


def test_index_pool_fresh_has_no_finding(tmp_path):
    _make_index_db(tmp_path / "data" / "dev.db",
                   [("000300", "沪深300", _days_ago(1))])

    assert db.check_index_pool_sync(_paths(tmp_path)) == []


# ---------------------------------------------------------------------------
# 指数成分池逐期完整性（2026-12-25）：期次行数 vs 名义成分数 + 中段空洞
# ---------------------------------------------------------------------------

COVERAGE_SCHEMA = """
CREATE TABLE stock_pools (
    id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    synced_at TEXT, created_at TEXT, source TEXT, index_code TEXT,
    dynamic_membership INTEGER NOT NULL DEFAULT 0, member_digest TEXT,
    member_version INTEGER NOT NULL DEFAULT 0, last_change_at TEXT,
    member_count INTEGER);
CREATE TABLE stock_pool_memberships (
    id INTEGER PRIMARY KEY, pool_id INTEGER NOT NULL, stock_code TEXT NOT NULL,
    effective_from TEXT NOT NULL, effective_to TEXT, source TEXT NOT NULL,
    note TEXT, quality TEXT, import_batch TEXT);
"""


def _make_coverage_db(path, nominal, rows, code="000300"):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(COVERAGE_SCHEMA)
    conn.execute(
        "insert into stock_pools(id, code, name, source, index_code, "
        "member_count) values(1, ?, '演示指数', 'tq_index', ?, ?)",
        (code, code, nominal))
    conn.executemany(
        "insert into stock_pool_memberships(pool_id, stock_code, effective_from,"
        " effective_to, source) values(1, ?, ?, ?, 'index_history')", rows)
    conn.commit()
    conn.close()


def _day_text(days: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=days)).isoformat()


def test_index_pool_period_short_flags_truncated_period(tmp_path):
    """最新一期只剩 25/300 在池 → RISK，并给出「期次/行数/偏离」样例。"""
    old, last = _day_text(-200), _day_text(-10)
    rows = [(f"{600000 + i:06d}.SH", old, _day_text(-11)) for i in range(275)]
    rows += [(f"{610000 + i:06d}.SH", old, None) for i in range(25)]
    rows += [(f"{620000 + i:06d}.SH", last, None) for i in range(25)]
    _make_coverage_db(tmp_path / "data" / "dev.db", 300, rows)

    findings = db.check_index_pool_coverage(_paths(tmp_path))

    assert [f.code for f in findings] == ["index_pool_period_short"]
    assert findings[0].severity == RISK
    assert findings[0].count == 1
    assert any(f"{last} 50/300" in s for s in findings[0].samples)


def test_index_pool_period_gap_flags_closed_last_period(tmp_path):
    """最后一期全部闭合、此后无新期次 → 中段/尾部空洞（RISK）。"""
    old = _day_text(-200)
    rows = [(f"{600000 + i:06d}.SH", old, _day_text(-120)) for i in range(300)]
    _make_coverage_db(tmp_path / "data" / "dev.db", 300, rows)

    findings = db.check_index_pool_coverage(_paths(tmp_path))

    assert [f.code for f in findings] == ["index_pool_period_gap"]
    assert findings[0].severity == RISK
    assert "已全部闭合" in findings[0].detail


def test_index_pool_coverage_complete_data_has_no_finding(tmp_path):
    """完整截面（每期 300）不误报。"""
    rows = [(f"{600000 + i:06d}.SH", _day_text(-30), None) for i in range(300)]
    _make_coverage_db(tmp_path / "data" / "dev.db", 300, rows)

    assert db.check_index_pool_coverage(_paths(tmp_path)) == []


def test_index_pool_coverage_respects_disable_switch(tmp_path):
    """`pool_member_guard.enabled: false` → 整项关闭（配置可关）。"""
    (tmp_path / "config.yaml").write_text(
        "pool_member_guard:\n  enabled: false\n", encoding="utf-8")
    old, last = _day_text(-200), _day_text(-10)
    rows = [(f"{600000 + i:06d}.SH", old, _day_text(-11)) for i in range(275)]
    rows += [(f"{610000 + i:06d}.SH", old, None) for i in range(25)]
    rows += [(f"{620000 + i:06d}.SH", last, None) for i in range(25)]
    _make_coverage_db(tmp_path / "data" / "dev.db", 300, rows)

    assert db.check_index_pool_coverage(_paths(tmp_path)) == []
