"""vendored 副本与技能源目录一致性守卫。

红线：纪律数值唯一出口是 vendored 的 FROZEN_V12。本测试防止
「改一漏一」——任一核心模块 SHA256 或 FROZEN_V12 键值漂移即失败。

源目录（用户级技能）不存在时（打包部署场景）跳过远端哈希对比，
但仍校验 vendored 内部 FROZEN_V12 与 config.yaml discipline 段一致。
"""
from __future__ import annotations

import hashlib
import os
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


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_vendor_exists():
    assert (VENDOR / "strategy" / "discipline_config.py").is_file(), "vendored 副本缺失"


def test_vendor_hash_matches_source_when_available():
    if not SOURCE.is_dir():
        pytest.skip("技能源目录不在本机（打包部署场景），仅校验 vendored 内部一致性")
    for rel in CORE_FILES:
        s, v = SOURCE / rel, VENDOR / rel
        assert s.is_file(), f"技能源缺少 {rel}"
        assert v.is_file(), f"vendored 缺少 {rel}"
        assert _sha(s) == _sha(v), f"{rel} 与技能源不一致，请重新同步 vendored 副本"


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
