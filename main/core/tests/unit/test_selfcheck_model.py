"""自检结果模型：稳定指纹、严重级排序、整体结论。"""
from __future__ import annotations

import pytest

from core.selfcheck.model import (
    BLOCKING,
    CHECK_FINDINGS,
    HINT,
    RISK,
    STATUS_BLOCKED,
    STATUS_PASS,
    STATUS_RISK,
    CheckResult,
    Finding,
    Report,
    sort_findings,
)


def _finding(severity=HINT, code="demo", subject="s", layer="data"):
    return Finding(layer=layer, code=code, severity=severity,
                   title="演示", subject=subject)


def test_key_is_stable_and_subject_sensitive():
    one = _finding(subject="a")
    two = _finding(subject="a")
    three = _finding(subject="b")
    assert one.key == two.key
    assert one.key != three.key
    assert one.key.startswith("data.demo:")


def test_samples_accepts_str_and_iterable():
    assert _finding().samples == ()
    single = Finding(layer="data", code="c", severity=HINT, title="t",
                     samples="只有一条")
    assert single.samples == ("只有一条",)
    many = Finding(layer="data", code="c", severity=HINT, title="t",
                   samples=["a", "b"])
    assert many.samples == ("a", "b")


def test_unknown_severity_rejected():
    with pytest.raises(ValueError):
        Finding(layer="data", code="c", severity="fatal", title="t")


def test_unknown_layer_rejected():
    with pytest.raises(ValueError):
        Finding(layer="network", code="c", severity=HINT, title="t")


def test_sort_findings_orders_by_severity_then_layer():
    items = [
        _finding(severity=HINT, layer="system", code="c"),
        _finding(severity=BLOCKING, layer="interface", code="b"),
        _finding(severity=RISK, layer="data", code="a"),
    ]
    ordered = [f.severity for f in sort_findings(items)]
    assert ordered == [BLOCKING, RISK, HINT]


def test_report_status_follows_worst_severity():
    report = Report(generated_at="t", root="r")
    assert report.status == STATUS_PASS
    report.checks.append(CheckResult(layer="data", name="a",
                                    findings=[_finding(HINT)]))
    assert report.status == STATUS_PASS
    report.checks.append(CheckResult(layer="data", name="b",
                                    findings=[_finding(RISK)]))
    assert report.status == STATUS_RISK
    report.checks.append(CheckResult(layer="data", name="c",
                                    findings=[_finding(BLOCKING)]))
    assert report.status == STATUS_BLOCKED


def test_report_counts_and_layer_summary():
    report = Report(generated_at="t", root="r", checks=[
        CheckResult(layer="interface", name="a", status=CHECK_FINDINGS,
                    findings=[_finding(BLOCKING, layer="interface")]),
        CheckResult(layer="interface", name="b"),
        CheckResult(layer="data", name="c", status=CHECK_FINDINGS,
                    findings=[_finding(HINT), _finding(HINT)]),
    ])
    counts = report.counts()
    assert counts == {BLOCKING: 1, RISK: 0, HINT: 2}
    layers = report.layer_summary()
    assert layers["interface"]["checks"] == 2
    assert layers["interface"]["ok"] == 1
    assert layers["data"][HINT] == 2
    payload = report.to_dict()
    assert payload["status"] == STATUS_BLOCKED
    assert payload["counts"][BLOCKING] == 1
    assert len(payload["findings"]) == 3
