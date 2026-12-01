"""自检报告：diff 语义、落盘文件、摘要可读性、基线选择。"""
from __future__ import annotations

import datetime as dt
import json

from core.selfcheck.model import (
    BLOCKING,
    HINT,
    RISK,
    STATUS_PASS,
    CheckResult,
    Finding,
    Report,
)
from core.selfcheck.report import (
    DIFF_FILE,
    REPORT_FILE,
    SUMMARY_FILE,
    build_diff,
    find_previous_report,
    make_report_dir,
    write_report,
)


def _finding(code, severity=HINT, subject="s"):
    return Finding(layer="data", code=code, severity=severity,
                   title=f"问题 {code}", detail="细节", subject=subject)


def _report(findings, generated_at="2026-12-01 10:00:00"):
    return Report(generated_at=generated_at, root="r",
                  checks=[CheckResult(layer="data", name="demo",
                                      findings=list(findings))])


def test_build_diff_first_run_marks_all_new():
    current = _report([_finding("a"), _finding("b", RISK)]).to_dict()
    diff = build_diff(None, current)
    assert diff["first_run"] is True
    assert diff["summary"] == {"new": 2, "fixed": 0, "persisting": 0}
    assert {item["code"] for item in diff["new"]} == {"a", "b"}


def test_build_diff_new_fixed_persisting():
    previous = _report([_finding("keep"), _finding("gone")]).to_dict()
    current = _report([_finding("keep"), _finding("fresh")]).to_dict()
    diff = build_diff(previous, current)
    assert diff["first_run"] is False
    assert [item["code"] for item in diff["new"]] == ["fresh"]
    assert [item["code"] for item in diff["fixed"]] == ["gone"]
    assert [item["code"] for item in diff["persisting"]] == ["keep"]
    assert diff["summary"] == {"new": 1, "fixed": 1, "persisting": 1}


def test_build_diff_reports_severity_change():
    previous = _report([_finding("x", HINT)]).to_dict()
    current = _report([_finding("x", BLOCKING)]).to_dict()
    diff = build_diff(previous, current)
    assert diff["persisting"] and diff["persisting"][0]["severity"] == BLOCKING
    assert diff["severity_changed"][0]["from"] == HINT
    assert diff["severity_changed"][0]["to"] == BLOCKING


def test_make_report_dir_appends_suffix_on_collision(tmp_path):
    now = dt.datetime(2026, 12, 1, 10, 0, 0)
    first = make_report_dir(tmp_path, now)
    first.mkdir(parents=True)
    second = make_report_dir(tmp_path, now)
    assert first.name == "20261201-100000"
    assert second.name == "20261201-100000-2"


def test_write_report_creates_three_files(tmp_path):
    target = tmp_path / "20261201-100000"
    report = _report([_finding("a", RISK)])
    diff = write_report(report, target, None)
    assert (target / REPORT_FILE).exists()
    assert (target / SUMMARY_FILE).exists()
    assert (target / DIFF_FILE).exists()

    payload = json.loads((target / REPORT_FILE).read_text(encoding="utf-8"))
    assert payload["schema"] == "tq-platform-selfcheck"
    assert payload["status"] == "risk"
    assert payload["diff"]["first_run"] is True

    summary = (target / SUMMARY_FILE).read_text(encoding="utf-8")
    assert "# 平台自检报告" in summary
    assert "风控或资金失效" in summary
    assert "本次 1 条全部记为新增" in summary
    assert diff["summary"]["new"] == 1


def test_summary_marks_passed_report(tmp_path):
    target = tmp_path / "run"
    write_report(_report([]), target, None)
    summary = (target / SUMMARY_FILE).read_text(encoding="utf-8")
    assert "通过（无阻断、无风险）" in summary
    payload = json.loads((target / REPORT_FILE).read_text(encoding="utf-8"))
    assert payload["status"] == STATUS_PASS


def test_summary_lists_diff_sections(tmp_path):
    reports = tmp_path / "reports"
    old = reports / "20261201-090000"
    write_report(_report([_finding("keep"), _finding("gone")],
                         "2026-12-01 09:00:00"), old, None)
    new_dir = reports / "20261201-100000"
    previous = find_previous_report(reports, new_dir)
    assert previous is not None
    write_report(_report([_finding("keep"), _finding("fresh")],
                         "2026-12-01 10:00:00"), new_dir, previous)
    summary = (new_dir / SUMMARY_FILE).read_text(encoding="utf-8")
    assert "新增（1）" in summary
    assert "已修复（1）" in summary
    assert "fresh" in summary and "gone" in summary


def test_find_previous_report_ignores_later_dirs(tmp_path):
    later = tmp_path / "20261201-120000"
    write_report(_report([], "2026-12-01 12:00:00"), later, None)
    current = tmp_path / "20261201-110000"
    assert find_previous_report(tmp_path, current) is None
