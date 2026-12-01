"""自检 CLI：退出码分级、报告落盘、工具异常与平台问题区分。"""
from __future__ import annotations

import json

import pytest

from core.selfcheck import cli, runner
from core.selfcheck.model import (
    BLOCKING,
    HINT,
    RISK,
    CheckResult,
    Finding,
    Report,
)


def _finding(severity):
    return Finding(layer="data", code="demo", severity=severity, title="演示")


def _report(*findings):
    return Report(generated_at="2026-12-01 10:00:00", root="r",
                  checks=[CheckResult(layer="data", name="demo",
                                      findings=list(findings))])


def test_exit_code_grades():
    options = runner.Options()
    assert runner.exit_code_for(_report(), options) == runner.EXIT_OK
    assert runner.exit_code_for(_report(_finding(HINT)), options) == runner.EXIT_OK
    assert runner.exit_code_for(_report(_finding(RISK)), options) == runner.EXIT_RISK
    assert runner.exit_code_for(
        _report(_finding(HINT), _finding(RISK)), options) == runner.EXIT_RISK
    assert runner.exit_code_for(
        _report(_finding(BLOCKING)), options) == runner.EXIT_BLOCKING


def test_strict_promotes_hints_to_failure():
    report = _report(_finding(HINT))
    assert runner.exit_code_for(report, runner.Options(strict=True)) == runner.EXIT_RISK
    assert runner.exit_code_for(
        report, runner.Options(strict=False)) == runner.EXIT_OK


def test_cli_writes_report_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TQ_DB_PATH", str(tmp_path / "data" / "dev.db"))
    monkeypatch.setenv("TQ_MINUTE_STORE_PATH",
                       str(tmp_path / "data" / "minute_store.sqlite3"))
    code = cli.main(["--root", str(tmp_path), "--quiet"])
    assert code in (runner.EXIT_OK, runner.EXIT_RISK, runner.EXIT_BLOCKING)

    reports = list((tmp_path / "logs" / "selfcheck").iterdir())
    assert len(reports) == 1
    target = reports[0]
    for name in ("report.json", "summary.md", "diff.json"):
        assert (target / name).exists()

    payload = json.loads((target / "report.json").read_text(encoding="utf-8"))
    assert payload["root"] == str(tmp_path.resolve())
    # 默认不探网络：相关检查必须是 skipped 而不是 failed
    probe_checks = [c for c in payload["checks"] if c["name"] in ("db_pool", "liveness")]
    assert probe_checks and all(c["status"] == "skipped" for c in probe_checks)
    assert not (tmp_path / "data" / "dev.db").exists()  # 只读，不建库


def test_cli_no_write_leaves_no_report(tmp_path, monkeypatch):
    monkeypatch.setenv("TQ_DB_PATH", str(tmp_path / "data" / "dev.db"))
    monkeypatch.setenv("TQ_MINUTE_STORE_PATH",
                       str(tmp_path / "data" / "minute_store.sqlite3"))
    cli.main(["--root", str(tmp_path), "--no-write", "--quiet"])
    assert not (tmp_path / "logs" / "selfcheck").exists()


def test_cli_json_outputs_full_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TQ_DB_PATH", str(tmp_path / "data" / "dev.db"))
    monkeypatch.setenv("TQ_MINUTE_STORE_PATH",
                       str(tmp_path / "data" / "minute_store.sqlite3"))
    cli.main(["--root", str(tmp_path), "--json", "--no-write"])
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{"):])
    assert payload["schema"] == "tq-platform-selfcheck"
    assert "counts" in payload and "exit_code" in payload


def test_cli_returns_three_on_tool_crash(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError("工具内部错误")

    monkeypatch.setattr(cli, "execute", boom)
    assert cli.main(["--root", ".", "--no-write"]) == runner.EXIT_TOOL_ERROR
    assert "工具异常" in capsys.readouterr().err


def test_dry_run_has_no_side_effects_on_real_workspace():
    """--no-write 的默认参数不应写报告目录（用默认 root 推导，仅校验参数解析）。"""
    parser = cli.build_parser()
    args = parser.parse_args(["--no-write", "--strict"])
    options = runner.Options(write_report=not args.no_write, strict=args.strict)
    assert options.write_report is False
    assert options.probe is False
