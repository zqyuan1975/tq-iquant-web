# -*- coding: utf-8 -*-
"""B6 考核口径验收计算单测（compute_acceptance）。

absolute（默认，2026-12-19）：年化 ≥8% / 回撤 ≤12% / 卡玛 ≥1.0 / 夏普 ≥1.0；
其中年化门槛可配（backtest.acceptance.annual_return_min），回撤门槛 = 年化×倍数
（默认 1.5 → 12%），卡玛/夏普 ≥1.0 硬编码不联动。
relative：IR ≥0.5 / 超额年化 ≥0 / 下行捕获 ≤100%。
overall：有不过 → False；无不过但有缺失 → None（数据不足）；全过 → True。
"""
import pytest

from core import config as config_mod
from core.services.acceptance import (
    ACCEPTANCE_PROFILES, compute_acceptance,
    DEFAULT_ANNUAL_RETURN_MIN, DEFAULT_DRAWDOWN_MULTIPLE,
)


def _ev(annual=0.12, dd=0.10, calmar=1.5, sharpe=1.2):
    return {"annual_return": annual, "max_drawdown": dd,
            "calmar_ratio": calmar, "sharpe_ratio": sharpe}


def _patch_cfg(monkeypatch, acceptance):
    """让 load_config 返回指定的 backtest.acceptance 段。"""
    monkeypatch.setattr(config_mod, "load_config",
                        lambda: {"backtest": {"acceptance": acceptance}})


def test_absolute_all_pass():
    res = compute_acceptance(_ev(), "absolute")
    assert res["pass"] is True
    assert res["profile"] == "absolute"
    assert all(c["pass"] for c in res["checks"])
    assert {c["metric"] for c in res["checks"]} == {
        "annual_return", "max_drawdown", "calmar_ratio", "sharpe_ratio",
    }


def test_absolute_default_thresholds():
    """默认：年化 0.08 / 回撤 0.12 / 卡玛 1.0 / 夏普 1.0。"""
    res = compute_acceptance({}, "absolute")
    th = {c["metric"]: c["threshold"] for c in res["checks"]}
    assert th["annual_return"] == DEFAULT_ANNUAL_RETURN_MIN
    assert th["max_drawdown"] == pytest.approx(0.12)
    assert th["calmar_ratio"] == 1.0
    assert th["sharpe_ratio"] == 1.0
    labels = {c["label"] for c in res["checks"]}
    assert "年化收益率 ≥ 8%" in labels
    assert "最大回撤 ≤ 12%" in labels
    assert "夏普比率 ≥ 1.0" in labels


def test_drawdown_12pct_boundary_and_fail():
    """回撤 0.12 恰好通过，0.13 不通过（旧口径 0.20 已失效）。"""
    assert next(c for c in compute_acceptance(_ev(dd=0.12), "absolute")["checks"]
                if c["metric"] == "max_drawdown")["pass"] is True
    assert next(c for c in compute_acceptance(_ev(dd=0.13), "absolute")["checks"]
                if c["metric"] == "max_drawdown")["pass"] is False


def test_sharpe_gate_hardcoded():
    """夏普 < 1.0 不通过（硬编码门槛，不随配置联动）。"""
    res = compute_acceptance(_ev(sharpe=0.9), "absolute")
    assert res["pass"] is False
    assert next(c for c in res["checks"] if c["metric"] == "sharpe_ratio")["pass"] is False


def test_dynamic_thresholds_follow_config(monkeypatch):
    """年化门槛可调；回撤门槛 = 年化×倍数，随之等比放大/缩小。"""
    _patch_cfg(monkeypatch, {"annual_return_min": 0.10, "max_drawdown_multiple": 1.5})
    res = compute_acceptance({}, "absolute")
    th = {c["metric"]: c["threshold"] for c in res["checks"]}
    assert th["annual_return"] == pytest.approx(0.10)
    assert th["max_drawdown"] == pytest.approx(0.15)
    # 卡玛/夏普不联动
    assert th["calmar_ratio"] == 1.0 and th["sharpe_ratio"] == 1.0
    labels = {c["label"] for c in res["checks"]}
    assert "年化收益率 ≥ 10%" in labels and "最大回撤 ≤ 15%" in labels
    # 缩小年化门槛 → 回撤同步缩小
    _patch_cfg(monkeypatch, {"annual_return_min": 0.06, "max_drawdown_multiple": 1.5})
    th2 = {c["metric"]: c["threshold"] for c in compute_acceptance({}, "absolute")["checks"]}
    assert th2["annual_return"] == pytest.approx(0.06)
    assert th2["max_drawdown"] == pytest.approx(0.09)


def test_custom_multiple(monkeypatch):
    """倍数可调：年化 0.08 × 倍数 2.0 → 回撤 0.16。"""
    _patch_cfg(monkeypatch, {"annual_return_min": 0.08, "max_drawdown_multiple": 2.0})
    th = {c["metric"]: c["threshold"] for c in compute_acceptance({}, "absolute")["checks"]}
    assert th["max_drawdown"] == pytest.approx(0.16)


@pytest.mark.parametrize("bad", [
    {"annual_return_min": -0.1},
    {"annual_return_min": 1.5},
    {"annual_return_min": "abc"},
    {"max_drawdown_multiple": -1},
    {"max_drawdown_multiple": "x"},
])
def test_invalid_config_falls_back(monkeypatch, bad):
    _patch_cfg(monkeypatch, bad)
    th = {c["metric"]: c["threshold"] for c in compute_acceptance({}, "absolute")["checks"]}
    assert th["annual_return"] == pytest.approx(DEFAULT_ANNUAL_RETURN_MIN)
    assert th["max_drawdown"] == pytest.approx(
        DEFAULT_ANNUAL_RETURN_MIN * DEFAULT_DRAWDOWN_MULTIPLE)


def test_config_unavailable_falls_back(monkeypatch):
    """配置读取异常时回落默认，不影响验收。"""
    def boom():
        raise RuntimeError("no config")
    monkeypatch.setattr(config_mod, "load_config", boom)
    th = {c["metric"]: c["threshold"] for c in compute_acceptance({}, "absolute")["checks"]}
    assert th["annual_return"] == pytest.approx(0.08)
    assert th["max_drawdown"] == pytest.approx(0.12)


def test_missing_metric_yields_none():
    """有缺失指标且无不过项 → 数据不足 None。"""
    res = compute_acceptance({"annual_return": 0.12}, "absolute")
    assert res["pass"] is None
    missing = next(c for c in res["checks"] if c["metric"] == "max_drawdown")
    assert missing["pass"] is None
    assert missing["value"] is None


def test_missing_plus_fail_yields_false():
    """不过项优先于缺失项 → False。"""
    res = compute_acceptance({"annual_return": 0.05}, "absolute")
    assert res["pass"] is False


def test_relative_profile():
    evals = {
        "information_ratio": 0.6,
        "excess_annual_return": 0.02,
        "down_capture_ratio": 0.5,
    }
    res = compute_acceptance(evals, "relative")
    assert res["pass"] is True
    assert res["profile"] == "relative"


def test_relative_down_capture_boundary():
    evals = {"information_ratio": 0.5, "excess_annual_return": 0.0,
             "down_capture_ratio": 1.0}
    assert compute_acceptance(evals, "relative")["pass"] is True
    evals["down_capture_ratio"] = 1.01
    assert compute_acceptance(evals, "relative")["pass"] is False


def test_unknown_profile_falls_back_absolute():
    res = compute_acceptance(_ev(), "weird")
    assert res["profile"] == "absolute"
    assert res["pass"] is True


def test_none_evals_yields_none():
    res = compute_acceptance(None, "absolute")
    assert res["pass"] is None
    assert len(res["checks"]) == len(ACCEPTANCE_PROFILES["absolute"])


def test_string_decimal_values_coerced():
    evals = {"annual_return": "0.12", "max_drawdown": "0.10",
             "calmar_ratio": "1.5", "sharpe_ratio": "1.2"}
    assert compute_acceptance(evals, "absolute")["pass"] is True


def test_checks_carry_chinese_labels():
    res = compute_acceptance({}, "absolute")
    labels = {c["label"] for c in res["checks"]}
    assert any("年化" in lb for lb in labels)
    assert any("回撤" in lb for lb in labels)
    assert any("夏普" in lb for lb in labels)
