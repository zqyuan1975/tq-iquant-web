"""vendored 副本自身完整性守卫。

红线：纪律数值唯一出口是 vendored 的 FROZEN_V12。本测试防止
「改一漏一」——清单里的文件必须齐全，且任一核心模块的 SHA256 与**仓库内基线**
（``BASELINE_SHA256``，随仓库演进、diff 可见）不符即失败。

外部技能源目录（用户级 ``~/.workbuddy/...``）只作**提示**：两边各自演进，
不再作为失败条件（2026-12-01 起）。仍校验 vendored 内部 FROZEN_V12 与
``config.yaml`` discipline 段一致。
"""
from __future__ import annotations

import hashlib
import os
import warnings
from pathlib import Path

import pytest
import yaml

VENDOR = Path(__file__).resolve().parents[3] / "vendor" / "chan_v12"
SOURCE = Path(os.path.expanduser("~")) / ".workbuddy" / "skills" / "chan-woolfolk-quant" / "scripts"

# 核心模块（纪律 / 信号 / 回测 / 数据口径）——任何一处漂移都必须拦下。
CORE_FILES = [
    "strategy/discipline_config.py",
    "strategy/buy_points.py",
    "strategy/screening.py",
    "strategy/holdings.py",
    "strategy/entry_gates.py",
    "strategy/three_step.py",
    "strategy/risk.py",
    "strategy/performance.py",
    "core/chan.py",
    "core/indicators.py",
    "core/wyckoff.py",
    "data/tdx_client.py",
    "backtest/backtest_engine.py",
    "reports/report_builder.py",
    "cache_guard.py",
    "config.yaml",
]

#: 仓库内基线（2026-12-02 更新：解冻 vendored 对齐 v1.2 纪律）。
#: 有意更新 vendor 时必须同步改这里——否则说明「改了一个、漏了另一个」。
#: 差异逐文件记录在 docs/缠论-vendored-差异清单.md。
BASELINE_SHA256 = {
    "strategy/discipline_config.py": "76605ee246f44e3069ae52c694b2d8b903351e419272940637fc263de957b842",
    "strategy/buy_points.py": "59fcb7a261f762c412eb2fe394878f99eb464c4de54388439048ea6e21788493",
    "strategy/screening.py": "38825575a0e177f2aa9cbedded4c29fbd54742c20ab16afcdc1bdd2f3bdf37da",
    "strategy/holdings.py": "c817cbf4d1a3fae84ebe37022f2dd65ef2285e871a2e3b83587e19e71cea68f2",
    "strategy/entry_gates.py": "cc809aa2008740e52ed58d2fe30992f7808f6f44029926df7c936fd8a78cff08",
    "strategy/three_step.py": "2d5dca6dfde0bdd67c4b7c365f0e202cd29aced6069e7b48e98dd697881ef7a3",
    "strategy/risk.py": "e5d28123f70d24bfb83faf52268446a27d03bb1e18a45e2ec09edfa07c027585",
    "strategy/performance.py": "b5d8e4598c3c8e9350d59403c2caa2b8d7794aeb70a35fc197991a9c88aa303c",
    "core/chan.py": "35d0aae065e763239cb6d6904138113e85f299905bad54ee6d115aaae44c9346",
    "core/indicators.py": "03040873018737f9d73e1f94bacb0127a0722eb186f74cb4efa944823259927f",
    "core/wyckoff.py": "1e2e428495a535e83ffcefab91422f8940b0d0b7578ca110bca8a295598d3cea",
    "data/tdx_client.py": "89b0a5757de21164b75489d2f67e6f59e82359c1a1225586bd136990e81e48aa",
    "backtest/backtest_engine.py": "9b1f7698102f051147741de4d8401623f851727cbdfeb750ba039493acb5b59c",
    "reports/report_builder.py": "cb428689505384a4943efc24f00aa3c1c61034fb69ecd09bf52ec0be805b68fa",
    "cache_guard.py": "cdba8d4a6f57d9909315bcd8783966d00957032cd32bdaaf41e46399e321486f",
    "config.yaml": "940f174b1056582e0d2b13c3ff005baa944c2626f3db9d914873890cb2ce9330",
}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_vendor_exists():
    assert (VENDOR / "strategy" / "discipline_config.py").is_file(), "vendored 副本缺失"


def test_vendor_copy_matches_repo_baseline():
    """仓库内副本完整性：清单文件齐全 + 每个核心文件与仓库内基线哈希一致。"""
    assert set(BASELINE_SHA256) == set(CORE_FILES), "基线与清单文件列表不一致"
    missing = [rel for rel in CORE_FILES if not (VENDOR / rel).is_file()]
    assert not missing, f"vendored 副本缺文件：{'、'.join(missing)}"
    drifted = [rel for rel in CORE_FILES
               if _sha(VENDOR / rel) != BASELINE_SHA256[rel]]
    assert not drifted, (
        "vendored 副本与仓库内基线不一致（改一漏一？）："
        f"{'、'.join(drifted)}；如属有意更新，请同步更新 BASELINE_SHA256")


def test_vendor_drift_vs_external_skill_is_hint_only():
    """外部技能源只作提示：存在则列出差异并告警，绝不让测试失败。"""
    if not SOURCE.is_dir():
        pytest.skip("技能源目录不在本机（打包/部署场景），跳过提示性比对")
    diff = []
    for rel in CORE_FILES:
        s, v = SOURCE / rel, VENDOR / rel
        if s.is_file() and v.is_file() and _sha(s) != _sha(v):
            diff.append(rel)
    if diff:
        warnings.warn(
            "vendored 副本与外部技能源存在差异（仅提示，不算失败）："
            + "、".join(diff), stacklevel=2)


def test_frozen_v12_matches_config_yaml():
    import sys
    sys.path.insert(0, str(VENDOR))
    from strategy.discipline_config import FROZEN_V12  # type: ignore

    cfg = yaml.safe_load((VENDOR / "config.yaml").read_text(encoding="utf-8")) or {}
    disc = cfg.get("discipline") or {}
    assert disc.get("version") == FROZEN_V12["version"]
    assert disc.get("risk_per_trade") == FROZEN_V12["risk_per_trade"]
    for key in ("position_cap", "breakdown_line", "alert_line", "growth_line",
                "stop_atr_mult", "volatility_tiers", "take_profit", "frequency", "drawdown"):
        assert disc.get(key) == FROZEN_V12[key], f"config.yaml discipline.{key} 与 FROZEN_V12 不符"


def test_adapter_exposes_discipline_without_literal_numbers():
    from core.chan import D
    assert D.version == "1.2"
    assert D.risk_per_trade == 0.006
    assert D.position_cap("强势") == 0.30
    assert D.position_cap("破位") == 0.10


def test_load_discipline_degrades_to_none_when_vendor_missing(monkeypatch, caplog):
    """缺 vendor 时只降级告警，不抛异常：缠论可选，不得拖垮平台启动。

    对应 2026-11-29 1.0.8 实机事故（封装版漏打 vendor → 后端 import 失败）。
    """
    import builtins

    from core.chan import adapter

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "strategy" or name.startswith("strategy."):
            raise ModuleNotFoundError("No module named 'strategy'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with caplog.at_level("WARNING"):
        assert adapter._load_discipline() is None
    assert any("缠论 vendored 依赖不可用" in r.getMessage() for r in caplog.records)


def test_require_discipline_raises_clear_error_when_missing(monkeypatch):
    """缺失时缠论入口必须抛明确错误，而不是 None 引发 AttributeError。"""
    from core.chan import adapter

    monkeypatch.setattr(adapter, "D", None)
    with pytest.raises(adapter.VendorUnavailable) as ei:
        adapter.require_discipline()
    assert "vendor" in str(ei.value)
