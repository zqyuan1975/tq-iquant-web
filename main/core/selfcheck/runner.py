"""自检编排：跑检查 → 汇总 → 与上一次 diff → 退出码。

退出码约定（直接挂出包流程）：
- ``0``：无阻断、无风险（``--strict`` 时提示项也会让它变成 1）
- ``1``：存在「风控或资金失效」级问题
- ``2``：存在「阻断使用」级问题
- ``3``：工具自身异常（不是平台问题，但也不能当成通过）
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from .checks import data as data_checks
from .checks import interface as interface_checks
from .checks import system as system_checks
from .common import read_json
from .model import BLOCKING, CHECK_ERROR, HINT, RISK, Report
from .paths import Paths
from .report import find_previous_report, make_report_dir, write_report

#: 检查模块注册表（顺序即报告中的分层顺序）
CHECK_MODULES = (interface_checks, data_checks, system_checks)

EXIT_OK = 0
EXIT_RISK = 1
EXIT_BLOCKING = 2
EXIT_TOOL_ERROR = 3

DEFAULT_API_BASE = "http://127.0.0.1:8888"


@dataclass
class Options:
    probe: bool = False
    strict: bool = False
    no_diff: bool = False
    write_report: bool = True
    api_base: str = DEFAULT_API_BASE
    bridge_base: str = ""
    reports_dir: Optional[Path] = None


@dataclass
class Outcome:
    report: Report
    report_dir: Optional[Path] = None
    diff: Optional[Dict[str, Any]] = None
    exit_code: int = EXIT_OK

    @property
    def passed(self) -> bool:
        return self.exit_code == EXIT_OK


# ----------------------------------------------------------------------
# 运行参数推导
# ----------------------------------------------------------------------

def resolve_api_base(paths: Paths) -> str:
    """真实监听端口由 runtime 写在 data/runtime/server.json（打包版端口动态）。"""
    info = read_json(Path(paths.data_dir) / "runtime" / "server.json") or {}
    for key in ("port", "actual_port", "listen_port"):
        value = info.get(key)
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < port < 65536:
            return f"http://127.0.0.1:{port}"
    return DEFAULT_API_BASE


def resolve_bridge_base(paths: Paths) -> str:
    """桥地址取 config 的 live 腿（与实盘实际使用的腿一致）。"""
    try:
        import yaml  # noqa: PLC0415 — 仅在需要时 import
        from .common import read_text
        text = read_text(Path(paths.config_path))
        cfg = yaml.safe_load(text) if text else {}
        return str(((cfg or {}).get("iquant_bridge") or {}).get("live", {})
                   .get("base_url") or "")
    except Exception:  # noqa: BLE001 — 读不到桥地址时只用后端探针
        return ""


# ----------------------------------------------------------------------
# 编排
# ----------------------------------------------------------------------

def run_checks(paths: Paths, options: Optional[Options] = None) -> Report:
    options = options or Options()
    started = dt.datetime.now()
    report = Report(
        generated_at=started.strftime("%Y-%m-%d %H:%M:%S"),
        root=str(paths.root),
        probe=bool(options.probe),
    )
    for module in CHECK_MODULES:
        try:
            results = module.run(paths, options)
        except Exception as exc:  # noqa: BLE001 — 模块级崩溃不得中断整轮自检
            report.errors.append(
                f"{module.LAYER}: {type(exc).__name__}: {exc}")
            continue
        for result in results:
            report.checks.append(result)
            if result.status == CHECK_ERROR and result.message:
                report.errors.append(f"{result.layer}/{result.name}: {result.message}")
    report.duration_ms = int(
        (dt.datetime.now() - started).total_seconds() * 1000)
    return report


def exit_code_for(report: Report, options: Optional[Options] = None) -> int:
    options = options or Options()
    counts = report.counts()
    if counts[BLOCKING]:
        return EXIT_BLOCKING
    if counts[RISK]:
        return EXIT_RISK
    if options.strict and counts[HINT]:
        return EXIT_RISK
    return EXIT_OK


def execute(paths: Paths, options: Optional[Options] = None) -> Outcome:
    options = options or Options()
    if options.probe:
        if options.api_base == DEFAULT_API_BASE:
            options.api_base = resolve_api_base(paths)
        if not options.bridge_base:
            options.bridge_base = resolve_bridge_base(paths)

    report = run_checks(paths, options)
    outcome = Outcome(report=report, exit_code=exit_code_for(report, options))

    if options.write_report:
        reports_dir = Path(options.reports_dir or paths.reports_dir)
        target = make_report_dir(reports_dir)
        previous = None if options.no_diff else find_previous_report(
            reports_dir, target)
        outcome.diff = write_report(report, target, previous)
        outcome.report_dir = target
    return outcome


# ----------------------------------------------------------------------
# 命令行辅助
# ----------------------------------------------------------------------

def github_step_summary(report: Report) -> str:
    """出包脚本可把摘要直接贴到 CI 步骤摘要里（纯文本，无 markdown 表格）。"""
    counts = report.counts()
    return (
        f"平台自检 {report.status}: "
        f"阻断 {counts[BLOCKING]} / 风险 {counts[RISK]} / 提示 {counts[HINT]}"
    )


def dumps_json(report: Report, outcome: Optional[Outcome] = None) -> str:
    payload: Dict[str, Any] = report.to_dict()
    if outcome is not None:
        payload["exit_code"] = outcome.exit_code
        payload["report_dir"] = str(outcome.report_dir or "")
    return json.dumps(payload, ensure_ascii=False, indent=2)
