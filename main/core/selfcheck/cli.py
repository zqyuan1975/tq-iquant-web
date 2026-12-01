"""``python -m core.selfcheck`` 的命令行入口。

退出码：0 通过 / 1 存在风险 / 2 存在阻断 / 3 工具自身异常。
"""
from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path
from typing import Optional, Sequence

from .model import BLOCKING, HINT, RISK, SEVERITY_LABEL
from .paths import Paths
from .runner import (
    EXIT_TOOL_ERROR,
    Options,
    dumps_json,
    execute,
)

#: 精简输出里每级最多列出的条目数
_DISPLAY_LIMIT = 12

_EXIT_TEXT = {
    0: "通过",
    1: "不通过（存在风控/资金失效风险）",
    2: "不通过（存在阻断项）",
    3: "工具异常",
}


def _default_root() -> Path:
    # cli.py → selfcheck → core → main → 工作区根
    return Path(__file__).resolve().parents[3]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.selfcheck",
        description="平台自检（只读）：接口层 / 数据层 / 系统层一致性检查，"
                    "输出结构化报告并按严重级分级退出码。",
    )
    parser.add_argument("--root", default=None,
                        help="工作区根目录（默认从模块位置推导）")
    parser.add_argument("--probe", action="store_true",
                        help="额外访问本地后端 /health、/api/system/db-pool 与桥 /ping"
                             "（默认不打任何网络探针）")
    parser.add_argument("--strict", action="store_true",
                        help="提示项也视为不通过（退出码 1）")
    parser.add_argument("--no-diff", action="store_true",
                        help="不与上一次报告比较")
    parser.add_argument("--no-write", action="store_true",
                        help="只输出结论，不写报告目录")
    parser.add_argument("--json", action="store_true",
                        help="把完整报告 JSON 打印到 stdout")
    parser.add_argument("--quiet", action="store_true",
                        help="只打印一行结论")
    parser.add_argument("--api-base", default=None,
                        help="--probe 时的后端地址（默认读 data/runtime/server.json）")
    parser.add_argument("--bridge-base", default=None,
                        help="--probe 时的 QMT 桥地址（默认读 config live 腿）")
    parser.add_argument("--reports-dir", default=None,
                        help="报告根目录（默认 <root>/logs/selfcheck）")
    return parser


def _print_summary(outcome) -> None:
    report = outcome.report
    counts = report.counts()
    head = (
        f"[平台自检] {report.status}：阻断 {counts[BLOCKING]} / "
        f"风险 {counts[RISK]} / 提示 {counts[HINT]}"
        f" → {_EXIT_TEXT.get(outcome.exit_code, outcome.exit_code)}"
        f"（退出码 {outcome.exit_code}）"
    )
    print(head)
    if outcome.report_dir is not None:
        print(f"  报告目录：{outcome.report_dir}")
    diff = outcome.diff or {}
    if diff and not diff.get("first_run"):
        summary = diff.get("summary") or {}
        print(f"  与上次对比：新增 {summary.get('new', 0)} / "
              f"已修复 {summary.get('fixed', 0)} / "
              f"仍在 {summary.get('persisting', 0)}")
    for severity in (BLOCKING, RISK, HINT):
        items = [f for f in report.findings if f.severity == severity]
        if not items:
            continue
        print(f"  {SEVERITY_LABEL[severity]}（{len(items)}）：")
        for finding in items[:_DISPLAY_LIMIT]:
            print(f"    - [{finding.layer}] {finding.title}"
                  f"（{finding.count} 项，{finding.key}）")
        if len(items) > _DISPLAY_LIMIT:
            print(f"    …其余 {len(items) - _DISPLAY_LIMIT} 条见报告")
    if report.errors:
        print("  检查项异常：")
        for error in report.errors[:_DISPLAY_LIMIT]:
            print(f"    - {error}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):  # pragma: no cover - 老控制台
        pass
    args = build_parser().parse_args(argv)

    root = Path(args.root).expanduser().resolve() if args.root else _default_root()
    paths = Paths.resolve(root)
    options = Options(
        probe=bool(args.probe),
        strict=bool(args.strict),
        no_diff=bool(args.no_diff),
        write_report=not args.no_write,
        reports_dir=Path(args.reports_dir).expanduser().resolve()
        if args.reports_dir else None,
    )
    if args.api_base:
        options.api_base = args.api_base
    if args.bridge_base:
        options.bridge_base = args.bridge_base

    try:
        outcome = execute(paths, options)
    except Exception:  # noqa: BLE001 — 工具自身异常必须与平台问题区分开
        print("[平台自检] 工具异常（退出码 3）", file=sys.stderr)
        traceback.print_exc()
        return EXIT_TOOL_ERROR

    if args.json:
        print(dumps_json(outcome.report, outcome))
    elif not args.quiet:
        _print_summary(outcome)
    else:
        counts = outcome.report.counts()
        print(f"{outcome.report.status} blocking={counts[BLOCKING]} "
              f"risk={counts[RISK]} hint={counts[HINT]} "
              f"exit={outcome.exit_code}")
    return outcome.exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
