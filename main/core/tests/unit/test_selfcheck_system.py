"""系统层自检：迁移单头、配置漂移、日志扫描、封装同源、探针开关。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import pytest

from core.selfcheck import runner
from core.selfcheck.checks import system as sc
from core.selfcheck.common import CheckFailed, CheckSkipped
from core.selfcheck.model import BLOCKING, HINT, RISK
from core.selfcheck.paths import Paths


def _paths(tmp_path, **overrides) -> Paths:
    base = {
        "config_path": tmp_path / "config.yaml",
        "template_path": tmp_path / "packaging" / "config.template.yaml",
        "database_path": tmp_path / "data" / "dev.db",
        "minute_store_path": tmp_path / "data" / "minute_store.sqlite3",
        "logs_dir": tmp_path / "logs",
        "reports_dir": tmp_path / "logs" / "selfcheck",
        "dist_dir": tmp_path / "dist" / "tq-iquant",
        "alembic_dir": tmp_path / "main" / "alembic",
        "web_dist_dir": tmp_path / "web" / "dist",
        "version_iss": tmp_path / "packaging" / "app-version.iss",
    }
    base.update(overrides)
    return Paths.resolve(tmp_path, **base)


def _write_migration(alembic_dir, name, revision, down):
    versions = alembic_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / f"{name}.py").write_text(
        f'"""迁移 {name}"""\n\nrevision = {revision!r}\n'
        f'down_revision: object = {down!r}\n',
        encoding="utf-8")


def _make_devdb(path, version="c"):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("create table alembic_version (version_num varchar(32)"
                 " not null primary key)")
    if version is not None:
        conn.execute("insert into alembic_version values(?)", (version,))
    conn.commit()
    conn.close()


def test_parse_migration_graph_single_head(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    _write_migration(alembic, "0002_next", "b", "a")
    _write_migration(alembic, "0003_tail", "c", "b")
    graph = sc.parse_migration_graph(alembic)
    assert graph["count"] == 3
    assert graph["heads"] == ["c"]


def test_multi_head_is_blocking(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    _write_migration(alembic, "0002_left", "b", "a")
    _write_migration(alembic, "0003_right", "c", "a")
    _make_devdb(tmp_path / "data" / "dev.db", version="b")
    findings = sc.check_alembic_heads(_paths(tmp_path))
    assert findings[0].code == "alembic_multi_head"
    assert findings[0].severity == BLOCKING
    assert findings[0].count == 2


def test_merge_revision_is_single_head(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    _write_migration(alembic, "0002_left", "b", "a")
    _write_migration(alembic, "0003_right", "c", "a")
    _write_migration(alembic, "0004_merge", "d", ("b", "c"))
    graph = sc.parse_migration_graph(alembic)
    assert graph["heads"] == ["d"]


def test_db_version_behind_head_is_risk(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    _write_migration(alembic, "0002_tail", "b", "a")
    _make_devdb(tmp_path / "data" / "dev.db", version="a")
    findings = sc.check_alembic_heads(_paths(tmp_path))
    assert [f.code for f in findings] == ["alembic_version_behind"]
    assert findings[0].severity == RISK


def test_db_version_unknown_is_blocking(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    _make_devdb(tmp_path / "data" / "dev.db", version="zzz")
    findings = sc.check_alembic_heads(_paths(tmp_path))
    assert [f.code for f in findings] == ["alembic_version_unknown"]
    assert findings[0].severity == BLOCKING


def test_missing_version_table_is_blocking(tmp_path):
    alembic = tmp_path / "main" / "alembic"
    _write_migration(alembic, "0001_init", "a", None)
    db_file = tmp_path / "data" / "dev.db"
    db_file.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_file)
    conn.execute("create table unrelated (id integer)")
    conn.commit()
    conn.close()
    findings = sc.check_alembic_heads(_paths(tmp_path))
    assert [f.code for f in findings] == ["alembic_version_table_missing"]


def test_config_drift_reports_missing_and_extra_keys(tmp_path):
    paths = _paths(tmp_path)
    paths.template_path.parent.mkdir(parents=True, exist_ok=True)
    paths.template_path.write_text(
        "database:\n  pool_size: 15\n  max_overflow: 25\nnotify:\n  enabled: false\n",
        encoding="utf-8")
    paths.config_path.write_text(
        "database:\n  pool_size: 15\nlegacy_key: 1\n", encoding="utf-8")
    findings = sc.check_config_drift(paths)
    codes = {f.code for f in findings}
    assert "config_missing_key" in codes
    assert "config_extra_key" in codes
    assert all(f.severity == HINT for f in findings)


def test_config_drift_bad_yaml_raises(tmp_path):
    paths = _paths(tmp_path)
    paths.template_path.parent.mkdir(parents=True, exist_ok=True)
    paths.template_path.write_text("a: 1\n", encoding="utf-8")
    paths.config_path.write_text("a: [unclosed\n", encoding="utf-8")
    with pytest.raises(CheckFailed):
        sc.check_config_drift(paths)


def test_bridge_port_mismatch_is_hint(tmp_path):
    paths = _paths(tmp_path)
    paths.template_path.parent.mkdir(parents=True, exist_ok=True)
    paths.template_path.write_text("iquant_bridge:\n  live:\n"
                                   "    base_url: http://127.0.0.1:8790\n",
                                   encoding="utf-8")
    paths.config_path.write_text(
        "iquant_bridge:\n  live:\n    base_url: http://127.0.0.1:8791\n",
        encoding="utf-8")
    findings = sc.check_config_drift(paths)
    assert any(f.code == "bridge_port_mismatch" for f in findings)


def test_log_scan_flags_locked_database(tmp_path):
    paths = _paths(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "core.log").write_text(
        "2026-12-02 09:59:00 ERROR sqlite3.OperationalError: database is locked\n"
        "2026-12-02 09:59:01 INFO 正常\n",
        encoding="utf-8")
    findings = sc.check_logs(paths, now=datetime(2026, 12, 2, 10, 0))
    assert [f.code for f in findings] == ["log_database"]
    assert findings[0].severity == RISK
    assert findings[0].count == 1


def test_log_scan_out_of_window_hits_downgraded_to_hint(tmp_path):
    """窗口外的历史命中（如 2026-12-01 的 23 条库锁）不再长期挂红。"""
    paths = _paths(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "core.log").write_text(
        "2026-12-01 15:46:00 ERROR sqlite3.OperationalError: database is locked\n"
        "2026-12-01 16:13:00 ERROR sqlite3.OperationalError: database is locked\n"
        "2026-12-02 09:59:00 INFO 正常\n",
        encoding="utf-8")
    findings = sc.check_logs(paths, now=datetime(2026, 12, 2, 18, 0))  # 超 24h
    assert [f.code for f in findings] == ["log_database"]
    finding = findings[0]
    assert finding.severity == HINT
    assert finding.count == 2           # 计数保留
    assert "2026-12-01 16:13" in finding.detail  # 最近一次时间保留
    assert "超出" in finding.detail
    assert finding.key == "system.log_database:database is locked"  # 指纹不变


def test_log_scan_continuation_line_uses_header_timestamp(tmp_path):
    """堆栈续行（`sqlite3.OperationalError: database is locked`）按所属日志行计时。"""
    paths = _paths(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "core.log.1").write_text(
        "2026-12-01 15:46:00 [ERROR] core.db: 查询失败\n"
        "Traceback (most recent call last):\n"
        "  File \"x.py\", line 1, in f\n"
        "sqlite3.OperationalError: database is locked\n",
        encoding="utf-8")
    (logs / "core.log").write_text(
        "2026-12-02 22:00:00 [INFO] core.main: 启动完成\n", encoding="utf-8")

    findings = sc.check_logs(paths, now=datetime(2026, 12, 2, 22, 48))
    assert [f.code for f in findings] == ["log_database"]
    assert findings[0].severity == HINT
    assert "2026-12-01 15:46" in findings[0].detail
    assert findings[0].count == 1


def test_log_scan_window_hours_configurable(tmp_path):
    """窗口长度由 selfcheck.log_scan_window_hours 控制（默认 24 小时）。"""
    paths = _paths(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "core.log").write_text(
        "2026-12-02 05:00:00 ERROR sqlite3.OperationalError: database is locked\n",
        encoding="utf-8")
    now = datetime(2026, 12, 2, 10, 0)  # 命中在 5 小时前

    assert sc.check_logs(paths, now=now)[0].severity == RISK  # 默认窗口内

    paths.config_path.write_text(
        "selfcheck:\n  log_scan_window_hours: 1\n", encoding="utf-8")
    outside = sc.check_logs(paths, now=now)
    assert [f.severity for f in outside] == [HINT]

    paths.config_path.write_text(
        "selfcheck:\n  log_scan_window_hours: 12\n", encoding="utf-8")
    assert [f.severity for f in sc.check_logs(paths, now=now)] == [RISK]


def test_log_scan_invalid_window_falls_back_to_default(tmp_path):
    paths = _paths(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "core.log").write_text(
        "2026-12-02 09:00:00 ERROR sqlite3.OperationalError: database is locked\n",
        encoding="utf-8")
    paths.config_path.write_text(
        "selfcheck:\n  log_scan_window_hours: 0\n", encoding="utf-8")
    findings = sc.check_logs(paths, now=datetime(2026, 12, 2, 10, 0))
    assert [f.severity for f in findings] == [RISK]  # 0 → 回落 24 小时


def test_log_scan_missing_dir_is_skipped(tmp_path):
    with pytest.raises(CheckSkipped):
        sc.check_logs(_paths(tmp_path))


def _write_build(tmp_path, dirty=False, packaged="新前端", source="旧前端"):
    dist = tmp_path / "dist" / "tq-iquant"
    (dist / "_internal" / "web" / "dist").mkdir(parents=True)
    (dist / "build-info.json").write_text(json.dumps({
        "app_version": "1.0.8", "git_commit": "abc1234", "git_dirty": dirty,
    }), encoding="utf-8")
    (dist / "_internal" / "web" / "dist" / "index.html").write_text(
        packaged, encoding="utf-8")
    web_dist = tmp_path / "web" / "dist"
    web_dist.mkdir(parents=True)
    (web_dist / "index.html").write_text(source, encoding="utf-8")


def _stub_head_matching_build(monkeypatch):
    """_write_build 固定 git_commit=abc1234，隔离真实仓库 HEAD（否则多出 build_commit_drift HINT）。"""
    monkeypatch.setattr(sc, "_git_short_head", lambda root: "abc1234")


def test_build_frontend_hash_mismatch_is_risk(tmp_path, monkeypatch):
    _stub_head_matching_build(monkeypatch)
    _write_build(tmp_path)
    findings = sc.check_build_parity(_paths(tmp_path))
    assert [f.code for f in findings] == ["build_frontend_mismatch"]
    assert findings[0].severity == RISK


def test_build_same_source_has_no_finding(tmp_path, monkeypatch):
    _stub_head_matching_build(monkeypatch)
    _write_build(tmp_path, packaged="同一份", source="同一份")
    assert sc.check_build_parity(_paths(tmp_path)) == []


def test_build_dirty_workspace_is_risk(tmp_path, monkeypatch):
    _stub_head_matching_build(monkeypatch)
    _write_build(tmp_path, dirty=True, packaged="同一份", source="同一份")
    findings = sc.check_build_parity(_paths(tmp_path))
    assert [f.code for f in findings] == ["build_dirty"]
    assert findings[0].severity == RISK


def test_build_dir_missing_is_skipped(tmp_path):
    with pytest.raises(CheckSkipped):
        sc.check_build_parity(_paths(tmp_path))


def test_probe_checks_skipped_by_default(tmp_path):
    results = sc.run(_paths(tmp_path), runner.Options())
    statuses = {r.name: r.status for r in results}
    assert statuses["db_pool"] == "skipped"
    assert statuses["liveness"] == "skipped"
