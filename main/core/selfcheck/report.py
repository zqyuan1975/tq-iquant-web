"""报告落盘与 diff（机器读 JSON + 人工读 markdown）。

目录约定：``<workspace>/logs/selfcheck/<YYYYmmdd-HHMMSS>/``，内含
``report.json``（全量结构化）、``summary.md``（可读摘要）、``diff.json``
（与上一次的差异，首次运行也会生成，标注 first_run）。
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .model import (
    BLOCKING,
    HINT,
    RISK,
    STATUS_BLOCKED,
    STATUS_PASS,
    STATUS_RISK,
    Report,
    sort_findings,
)

SCHEMA = "tq-platform-selfcheck"
REPORT_FILE = "report.json"
SUMMARY_FILE = "summary.md"
DIFF_FILE = "diff.json"


# ----------------------------------------------------------------------
# 目录与基线
# ----------------------------------------------------------------------

def make_report_dir(reports_dir: Path, now: Optional[dt.datetime] = None) -> Path:
    """生成带时间戳的报告目录（同名已存在时追加 -2、-3）。"""
    now = now or dt.datetime.now()
    base = now.strftime("%Y%m%d-%H%M%S")
    root = Path(reports_dir)
    root.mkdir(parents=True, exist_ok=True)
    candidate = root / base
    index = 2
    while candidate.exists():
        candidate = root / f"{base}-{index}"
        index += 1
    return candidate


def load_report(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    return data


def find_previous_report(reports_dir: Path,
                         current_dir: Path) -> Optional[Dict[str, Any]]:
    """取目录名早于当前的最新一份历史报告。"""
    reports_dir = Path(reports_dir)
    if not reports_dir.is_dir():
        return None
    names = sorted(
        p.name for p in reports_dir.iterdir()
        if p.is_dir() and (p / REPORT_FILE).exists() and p.name < current_dir.name
    )
    if not names:
        return None
    return load_report(reports_dir / names[-1] / REPORT_FILE)


# ----------------------------------------------------------------------
# diff
# ----------------------------------------------------------------------

def _index(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for finding in report.get("findings") or []:
        key = finding.get("key")
        if isinstance(key, str) and key:
            out[key] = finding
    return out


def build_diff(previous: Optional[Dict[str, Any]],
               current: Dict[str, Any]) -> Dict[str, Any]:
    """按 Finding.key 做集合比较：新增 / 已修复 / 仍在。"""
    current_index = _index(current)
    base: Dict[str, Any] = {
        "generated_at": current.get("generated_at"),
        "baseline": None,
        "first_run": previous is None,
        "summary": {"new": 0, "fixed": 0, "persisting": 0},
        "new": [],
        "fixed": [],
        "persisting": [],
        "severity_changed": [],
    }
    if previous is None:
        base["new"] = [current_index[k] for k in sorted(current_index)]
        base["summary"]["new"] = len(base["new"])
        return base

    previous_index = _index(previous)
    base["baseline"] = {
        "generated_at": previous.get("generated_at"),
        "status": previous.get("status"),
        "counts": previous.get("counts") or {},
    }
    new_keys = sorted(set(current_index) - set(previous_index))
    fixed_keys = sorted(set(previous_index) - set(current_index))
    common_keys = sorted(set(current_index) & set(previous_index))

    base["new"] = [current_index[k] for k in new_keys]
    base["fixed"] = [previous_index[k] for k in fixed_keys]
    base["persisting"] = [current_index[k] for k in common_keys]
    for key in common_keys:
        before = str(previous_index[key].get("severity") or "")
        after = str(current_index[key].get("severity") or "")
        if before and after and before != after:
            base["severity_changed"].append({
                "key": key,
                "title": current_index[key].get("title"),
                "from": before,
                "to": after,
            })
    base["summary"] = {
        "new": len(base["new"]),
        "fixed": len(base["fixed"]),
        "persisting": len(base["persisting"]),
    }
    return base


# ----------------------------------------------------------------------
# markdown
# ----------------------------------------------------------------------

_SEVERITY_HEADING = (
    (BLOCKING, "阻断使用"),
    (RISK, "风控或资金失效"),
    (HINT, "仅提示不一致"),
)

_STATUS_TEXT = {
    STATUS_PASS: "通过（无阻断、无风险）",
    STATUS_RISK: "存在风控或资金失效风险（退出码 1）",
    STATUS_BLOCKED: "存在阻断项（退出码 2）",
}


def _md_escape(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def _finding_lines(finding: Dict[str, Any]) -> List[str]:
    lines = [
        f"- **{_md_escape(finding.get('title'))}**"
        f"（`{_md_escape(finding.get('code'))}`，{finding.get('count', 1)} 项）",
    ]
    detail = finding.get("detail")
    if detail:
        lines.append(f"  - {_md_escape(detail)}")
    samples = finding.get("samples") or []
    if samples:
        lines.append("  - 样例：" + "；".join(_md_escape(s) for s in samples))
    return lines


def render_summary(report: Report, diff: Dict[str, Any]) -> str:
    data = report.to_dict()
    counts = data["counts"]
    lines: List[str] = [
        "# 平台自检报告",
        "",
        f"- 结论：**{_STATUS_TEXT[data['status']]}**",
        f"- 生成时间：{data['generated_at']}（耗时 {data['duration_ms']} ms）",
        f"- 工作区：`{data['root']}`",
        f"- 网络探针：{'已开启（--probe）' if data['probe'] else '关闭（未访问任何网络端点）'}",
        f"- 计数：阻断 {counts[BLOCKING]} / 风险 {counts[RISK]} / 提示 {counts[HINT]}",
        "",
        "## 分层概览",
        "",
        "| 层 | 检查项 | 通过 | 阻断 | 风险 | 提示 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    label = {"interface": "接口层", "data": "数据层", "system": "系统层"}
    for layer in ("interface", "data", "system"):
        bucket = data["layers"].get(layer) or {}
        lines.append(
            f"| {label[layer]} | {bucket.get('checks', 0)} | {bucket.get('ok', 0)} "
            f"| {bucket.get(BLOCKING, 0)} | {bucket.get(RISK, 0)} "
            f"| {bucket.get(HINT, 0)} |"
        )

    for severity, heading in _SEVERITY_HEADING:
        items = [f for f in data["findings"] if f["severity"] == severity]
        lines.extend(["", f"## {heading}（{len(items)}）", ""])
        if not items:
            lines.append("无。")
            continue
        for finding in items:
            lines.append(f"### [{finding['layer_label']}] {finding['key']}")
            lines.extend(_finding_lines(finding))
            lines.append("")

    lines.extend(["", "## 与上一次对比", ""])
    if diff.get("first_run"):
        lines.append(
            f"首次运行（无历史基线），本次 {diff['summary']['new']} 条全部记为新增。")
    else:
        baseline = diff.get("baseline") or {}
        lines.append(
            f"基线：{baseline.get('generated_at')}（{baseline.get('status')}）。"
            f"新增 {diff['summary']['new']} / 已修复 {diff['summary']['fixed']} "
            f"/ 仍在 {diff['summary']['persisting']}。")
        lines.extend(["", f"### 新增（{diff['summary']['new']}）", ""])
        lines.extend(_diff_block(diff.get("new")))
        lines.extend(["", f"### 已修复（{diff['summary']['fixed']}）", ""])
        lines.extend(_diff_block(diff.get("fixed")))
        changed = diff.get("severity_changed") or []
        if changed:
            lines.extend(["", f"### 严重级变化（{len(changed)}）", ""])
            for item in changed:
                lines.append(
                    f"- `{item['key']}`：{item['from']} → {item['to']}"
                    f"（{_md_escape(item.get('title'))}）")

    if data["errors"]:
        lines.extend(["", "## 检查项异常", ""])
        lines.extend(f"- {_md_escape(err)}" for err in data["errors"])

    skipped = [
        f"- {c['layer']}/{c['name']}：{c['message']}"
        for c in data["checks"] if c["status"] == "skipped"
    ]
    if skipped:
        lines.extend(["", "## 跳过项", ""])
        lines.extend(_md_escape(line) for line in skipped)

    lines.append("")
    return "\n".join(lines)


def _diff_block(items: Optional[List[Dict[str, Any]]]) -> List[str]:
    if not items:
        return ["无。"]
    out: List[str] = []
    for finding in items:
        out.append(
            f"- [{finding['severity']}] `{finding['key']}` {_md_escape(finding.get('title'))}")
    return out


# ----------------------------------------------------------------------
# 落盘
# ----------------------------------------------------------------------

def write_report(report: Report,
                 target_dir: Path,
                 previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """写 report.json / summary.md / diff.json，返回 diff 结构。"""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    data = report.to_dict()
    diff = build_diff(previous, data)
    data["diff"] = {
        "file": DIFF_FILE,
        "baseline_generated_at": (diff.get("baseline") or {}).get("generated_at"),
        "summary": diff["summary"],
        "first_run": diff["first_run"],
    }
    (target_dir / REPORT_FILE).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (target_dir / DIFF_FILE).write_text(
        json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
    (target_dir / SUMMARY_FILE).write_text(
        render_summary(report, diff), encoding="utf-8")
    return diff


def collect_sorted(findings) -> List:
    return sort_findings(findings)
