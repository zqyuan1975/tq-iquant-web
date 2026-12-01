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

#: 仓库内基线（2026-12-01 封存）：vendored 副本自身的 SHA256。
#: 有意更新 vendor 时必须同步改这里——否则说明「改了一个、漏了另一个」。
BASELINE_SHA256 = {
    "strategy/discipline_config.py": "c2a73e19bb1caef9a9d12772cc5c82ab14ed571af5156174bc8bea4e90ab6212",
    "strategy/buy_points.py": "fe4fea7c90824b7ceb3b1c997c38c0534e835b0e84676c756cd4909baa160d57",
    "strategy/screening.py": "38825575a0e177f2aa9cbedded4c29fbd54742c20ab16afcdc1bdd2f3bdf37da",
    "strategy/holdings.py": "d5de8d0c7c63af5de00d89365accb881015937ec44b3d25861acdfa89ef67096",
    "strategy/risk.py": "7cea020ab878778e79041c512aff0d165fc1e43c725f86fdbbc1b24a916c7eff",
    "strategy/performance.py": "b5d8e4598c3c8e9350d59403c2caa2b8d7794aeb70a35fc197991a9c88aa303c",
    "core/chan.py": "35d0aae065e763239cb6d6904138113e85f299905bad54ee6d115aaae44c9346",
    "core/indicators.py": "03040873018737f9d73e1f94bacb0127a0722eb186f74cb4efa944823259927f",
    "core/wyckoff.py": "1e2e428495a535e83ffcefab91422f8940b0d0b7578ca110bca8a295598d3cea",
    "data/tdx_client.py": "89b0a5757de21164b75489d2f67e6f59e82359c1a1225586bd136990e81e48aa",
    "backtest/backtest_engine.py": "7b1543007d7c4e59c6b997c09a6043253982a1f2acbcd5f627c58c06d62ac55f",
    "reports/report_builder.py": "035508835da5f275192cb50f6748601d156d0ae8a1d84894682371ed3b2e5073",
    "cache_guard.py": "cdba8d4a6f57d9909315bcd8783966d00957032cd32bdaaf41e46399e321486f",
    "config.yaml": "293661e1221b5e84f09feab5944c2571628cc49e74d486adefc896735342c921",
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
