"""平台自检结果模型（纯数据，无 IO）。

``Finding.key`` 是跨运行稳定的指纹：同一问题在多次自检中 key 不变，报告 diff
（新增 / 已修复 / 仍在）只按 key 比较，因此 key 必须由「检查项 + 主体」确定性
拼出，禁止掺入时间戳、行号、随机数等易变信息。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Tuple

#: 严重级：阻断使用 / 风控或资金失效 / 仅提示不一致
BLOCKING = "blocking"
RISK = "risk"
HINT = "hint"

SEVERITY_ORDER = {BLOCKING: 0, RISK: 1, HINT: 2}
SEVERITY_LABEL = {
    BLOCKING: "阻断使用",
    RISK: "风控或资金失效",
    HINT: "仅提示不一致",
}
LAYER_LABEL = {
    "interface": "接口层",
    "data": "数据层",
    "system": "系统层",
}

#: 检查项状态
CHECK_OK = "ok"
CHECK_FINDINGS = "findings"
CHECK_ERROR = "error"
CHECK_SKIPPED = "skipped"

#: 报告整体结论
STATUS_PASS = "pass"
STATUS_RISK = "risk"
STATUS_BLOCKED = "blocked"

#: 工具自身版本（报告里带出，便于对照历史报告）
TOOL_VERSION = "1.0"


def _as_tuple(value: Any) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in value)


@dataclass(frozen=True)
class Finding:
    """一条检出问题。

    - ``layer``：interface / data / system
    - ``code``：检查项稳定标识（如 ``frontend_missing_backend``）
    - ``severity``：blocking / risk / hint
    - ``subject``：同一检查内的被检主体（路由、源+日期、表名…），参与 key
    """

    layer: str
    code: str
    severity: str
    title: str
    detail: str = ""
    subject: str = ""
    count: int = 1
    samples: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "samples", _as_tuple(self.samples))
        if self.severity not in SEVERITY_ORDER:
            raise ValueError(f"未知严重级：{self.severity}")
        if self.layer not in LAYER_LABEL:
            raise ValueError(f"未知层：{self.layer}")

    @property
    def key(self) -> str:
        base = f"{self.layer}.{self.code}"
        return f"{base}:{self.subject}" if self.subject else base

    @property
    def severity_label(self) -> str:
        return SEVERITY_LABEL[self.severity]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "layer": self.layer,
            "layer_label": LAYER_LABEL[self.layer],
            "code": self.code,
            "severity": self.severity,
            "severity_label": self.severity_label,
            "title": self.title,
            "detail": self.detail,
            "subject": self.subject,
            "count": int(self.count),
            "samples": list(self.samples),
        }


@dataclass
class CheckResult:
    """单个检查项的执行结果（可能零条或多条 Finding）。"""

    layer: str
    name: str
    status: str = CHECK_OK
    findings: List[Finding] = field(default_factory=list)
    message: str = ""
    elapsed_ms: int = 0

    @property
    def code(self) -> str:
        return f"{self.layer}.{self.name}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "layer": self.layer,
            "layer_label": LAYER_LABEL.get(self.layer, self.layer),
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "elapsed_ms": int(self.elapsed_ms),
            "finding_count": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
        }


def sort_findings(findings: Iterable[Finding]) -> List[Finding]:
    """稳定排序：严重级 → 层 → key。报告与 diff 都依赖这个顺序。"""
    return sorted(
        findings,
        key=lambda f: (SEVERITY_ORDER[f.severity], f.layer, f.key),
    )


@dataclass
class Report:
    """一次完整自检的结论。"""

    generated_at: str
    root: str
    probe: bool = False
    tool_version: str = TOOL_VERSION
    checks: List[CheckResult] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    duration_ms: int = 0

    @property
    def findings(self) -> List[Finding]:
        out: List[Finding] = []
        for check in self.checks:
            out.extend(check.findings)
        return sort_findings(out)

    def counts(self) -> Dict[str, int]:
        counts = {BLOCKING: 0, RISK: 0, HINT: 0}
        for finding in self.findings:
            counts[finding.severity] += 1
        return counts

    @property
    def status(self) -> str:
        counts = self.counts()
        if counts[BLOCKING]:
            return STATUS_BLOCKED
        if counts[RISK]:
            return STATUS_RISK
        return STATUS_PASS

    def layer_summary(self) -> Dict[str, Dict[str, int]]:
        summary: Dict[str, Dict[str, int]] = {
            layer: {"checks": 0, CHECK_OK: 0, BLOCKING: 0, RISK: 0, HINT: 0}
            for layer in LAYER_LABEL
        }
        for check in self.checks:
            bucket = summary.setdefault(
                check.layer,
                {"checks": 0, CHECK_OK: 0, BLOCKING: 0, RISK: 0, HINT: 0},
            )
            bucket["checks"] += 1
            if check.status == CHECK_OK:
                bucket[CHECK_OK] += 1
            for finding in check.findings:
                bucket[finding.severity] += 1
        return summary

    def to_dict(self) -> Dict[str, Any]:
        counts = self.counts()
        return {
            "schema": "tq-platform-selfcheck",
            "tool_version": self.tool_version,
            "generated_at": self.generated_at,
            "root": self.root,
            "probe": bool(self.probe),
            "status": self.status,
            "status_label": {
                STATUS_PASS: "通过（无阻断、无风险）",
                STATUS_RISK: "存在风控或资金失效风险",
                STATUS_BLOCKED: "存在阻断项",
            }[self.status],
            "duration_ms": int(self.duration_ms),
            "counts": counts,
            "layers": self.layer_summary(),
            "checks": [c.to_dict() for c in self.checks],
            "findings": [f.to_dict() for f in self.findings],
            "errors": list(self.errors),
        }
