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

#: 本机运行时配置（.gitignore 忽略，内容随机器/环境变化），不做哈希锚定；
#: 其 discipline 段由 test_frozen_v12_matches_config_yaml 单独校验。
LOCAL_ONLY = {"config.yaml"}

#: 仓库内基线（2026-12-02 更新：解冻 vendored 对齐 v1.2 纪律；
#: 2026-12-05 同步：core/chan.py = f5a58a7 的 30 分钟确认口径、
#: backtest/backtest_engine.py = d22577f 的移动止损无前视修复）。
#: 2026-12-19 同步 be4110b + 文案修复：three_step.py（核心池 R 字段准入 +
#: 配置多布局定位）、backtest_engine.py（B6 四项验收）、report_builder.py
#: （float(None) 防御 + 三步法结论列按真实入池渲染）。
#: 有意更新 vendor 时必须同步改这里——否则说明「改了一个、漏了另一个」。
#: 差异逐文件记录在 docs/缠论-vendored-差异清单.md。
BASELINE_SHA256 = {
    "strategy/discipline_config.py": "76605ee246f44e3069ae52c694b2d8b903351e419272940637fc263de957b842",
    "strategy/buy_points.py": "f7e9c980af51a6862bea51910126b287f8a1cc17bac5dbb6fdaf17f8aee38e5f",
    "strategy/screening.py": "38825575a0e177f2aa9cbedded4c29fbd54742c20ab16afcdc1bdd2f3bdf37da",
    "strategy/holdings.py": "5fec5ecd0851ac5da4c9c22e9f03abd73f3e4e5f1524070b93097cba0c102989",
    "strategy/entry_gates.py": "cc809aa2008740e52ed58d2fe30992f7808f6f44029926df7c936fd8a78cff08",
    "strategy/three_step.py": "0e2c5964dcc348d85259fb8fc5e1577c6a256cb3da84668f1f2c61b87154ad0c",
    "strategy/risk.py": "e5d28123f70d24bfb83faf52268446a27d03bb1e18a45e2ec09edfa07c027585",
    "strategy/performance.py": "b5d8e4598c3c8e9350d59403c2caa2b8d7794aeb70a35fc197991a9c88aa303c",
    "core/chan.py": "84c012c86094d144856989ec231b7f497e1b8023466f9d77f57f83f7dc1ffabe",
    "core/indicators.py": "03040873018737f9d73e1f94bacb0127a0722eb186f74cb4efa944823259927f",
    "core/wyckoff.py": "1e2e428495a535e83ffcefab91422f8940b0d0b7578ca110bca8a295598d3cea",
    "data/tdx_client.py": "44ca0c4847c180892660ac4cb999470045430e8b05108c957142914d07ac51f3",
    "backtest/backtest_engine.py": "e49d055956af5f740dee171860f6713f01a538d3ff01174c24e869ff1132acd6",
    "reports/report_builder.py": "21cf676c10ff1780e2c45c2cdcf5d3e6a7446d06f7beb90dac57fec1d8345069",
    "cache_guard.py": "628a494918dc6f2eded777bd06a6c200dabb0557d80507e05fd80c692724165b",
    "config.yaml": "940f174b1056582e0d2b13c3ff005baa944c2626f3db9d914873890cb2ce9330",
}


def _sha(p: Path) -> str:
    # 以 LF 归一化后取哈希：Windows 工作区 CRLF / Linux LF 属同一内容，
    # 不应被误判为 vendored 漂移（2026-12-02 基线同步时发现）。
    return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_vendor_exists():
    assert (VENDOR / "strategy" / "discipline_config.py").is_file(), "vendored 副本缺失"


def test_vendor_copy_matches_repo_baseline():
    """仓库内副本完整性：清单文件齐全 + 每个核心文件与仓库内基线哈希一致。"""
    assert set(BASELINE_SHA256) == set(CORE_FILES), "基线与清单文件列表不一致"
    missing = [rel for rel in CORE_FILES if not (VENDOR / rel).is_file()]
    assert not missing, f"vendored 副本缺文件：{'、'.join(missing)}"
    drifted = [rel for rel in CORE_FILES
               if rel not in LOCAL_ONLY
               and _sha(VENDOR / rel) != BASELINE_SHA256[rel]]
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
