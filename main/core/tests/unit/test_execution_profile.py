# -*- coding: utf-8 -*-
"""N1 回测执行档位（execution_profile）：legacy 逐字不变 / realistic 展开 / 快照与指纹。

档位是「会改历史结果」的开关集合，因此必须能被 params_snapshot 冻结、被增量指纹
识别（任一开关变化即判废旧接缝）。
"""
from decimal import Decimal

import pytest

from core.engine.execution_profile import (
    DEFAULT_VOLUME_LIMIT_RATIO,
    EXECUTION_PROFILE_VERSION,
    PROFILE_LEGACY,
    PROFILE_REALISTIC,
    expand_profile,
    fingerprint,
    normalize_profile,
    overlay_effective_flags,
    snapshot_payload,
)


def test_legacy_default_is_no_new_constraint():
    flags = expand_profile(None)
    assert flags["profile"] == PROFILE_LEGACY
    assert flags["volume_limit_enabled"] is False
    assert flags["adaptive_slippage_enabled"] is False
    assert flags["daily_close_peak_enabled"] is False
    assert flags["partial_fill_enabled"] is False
    assert flags["first_bar_no_fill"] is False
    # 涨跌停校验是既有行为（legacy 也开），不属于「新增约束」
    assert flags["price_limit_check_enabled"] is True
    assert flags["volume_limit_ratio"] is None


def test_realistic_enables_all_flags_and_ratio():
    flags = expand_profile(PROFILE_REALISTIC)
    assert flags["profile"] == PROFILE_REALISTIC
    assert flags["volume_limit_enabled"] is True
    assert flags["adaptive_slippage_enabled"] is True
    assert flags["daily_close_peak_enabled"] is True
    assert flags["partial_fill_enabled"] is True
    assert flags["first_bar_no_fill"] is True
    assert flags["volume_limit_ratio"] == DEFAULT_VOLUME_LIMIT_RATIO


def test_overrides_none_is_ignored_and_false_is_honoured():
    flags = expand_profile(PROFILE_REALISTIC, {
        "partial_fill_enabled": None,     # 不覆盖
        "first_bar_no_fill": False,       # 显式关闭
        "unknown_key": True,              # 未知键忽略
    })
    assert flags["partial_fill_enabled"] is True
    assert flags["first_bar_no_fill"] is False
    assert "unknown_key" not in flags


def test_legacy_can_enable_single_flag():
    flags = expand_profile(PROFILE_LEGACY, {"partial_fill_enabled": True})
    assert flags["partial_fill_enabled"] is True
    assert flags["volume_limit_enabled"] is False


def test_normalize_profile_rejects_unknown():
    with pytest.raises(ValueError):
        normalize_profile("aggressive")
    assert normalize_profile("") == PROFILE_LEGACY
    assert normalize_profile("REALISTIC") == PROFILE_REALISTIC


def test_snapshot_payload_json_safe_and_versioned():
    payload = snapshot_payload(expand_profile(PROFILE_REALISTIC))
    assert payload["profile"] == PROFILE_REALISTIC
    assert payload["version"] == EXECUTION_PROFILE_VERSION
    # Decimal 必须序列化成字符串（写 params_snapshot 的 JSON 安全要求）
    assert payload["volume_limit_ratio"] == str(DEFAULT_VOLUME_LIMIT_RATIO)
    assert isinstance(payload["volume_limit_ratio"], str)


def test_fingerprint_changes_with_profile_and_flags():
    legacy = fingerprint(expand_profile(PROFILE_LEGACY))
    realistic = fingerprint(expand_profile(PROFILE_REALISTIC))
    assert legacy != realistic
    tweaked = fingerprint(expand_profile(PROFILE_LEGACY, {
        "partial_fill_enabled": True}))
    assert tweaked != legacy
    # 同输入 → 稳定
    assert legacy == fingerprint(expand_profile(None))


def test_fingerprint_ratio_participates():
    on = expand_profile(PROFILE_REALISTIC)
    off = expand_profile(PROFILE_LEGACY)
    assert Decimal("0.10") in (DEFAULT_VOLUME_LIMIT_RATIO,)
    assert fingerprint(on) != fingerprint(off)


def test_overlay_effective_flags_writes_actual_switches_without_touching_profile():
    """legacy 档 + run 级覆盖：快照要写真实生效开关，档位名/增量行为保持 legacy。"""
    base = expand_profile(PROFILE_LEGACY)
    overlaid = overlay_effective_flags(
        base,
        price_limit_check_enabled=True,
        volume_limit_enabled=True,
        volume_limit_ratio=Decimal("0.05"),
        adaptive_slippage_enabled=True,
        daily_close_peak_enabled=False,
    )
    assert overlaid["profile"] == PROFILE_LEGACY
    assert overlaid["partial_fill_enabled"] is False
    assert overlaid["first_bar_no_fill"] is False
    assert overlaid["volume_limit_enabled"] is True
    assert overlaid["volume_limit_ratio"] == Decimal("0.05")
    assert overlaid["adaptive_slippage_enabled"] is True
    assert overlaid["daily_close_peak_enabled"] is False
    # 档位名未变，但真实开关变了 → 指纹应不同（增量接缝据此判旧）
    assert fingerprint(overlaid) != fingerprint(base)
    # 原字典不被就地改写
    assert base["volume_limit_enabled"] is False


def test_overlay_effective_flags_none_keeps_profile_default_and_marks_mixed():
    base = expand_profile(PROFILE_REALISTIC)
    overlaid = overlay_effective_flags(
        base,
        price_limit_check_enabled=None,   # 多组合取值不一致 → 不写
        volume_limit_enabled=False,
        volume_limit_ratio=None,
        adaptive_slippage_enabled=None,
        daily_close_peak_enabled=False,
    )
    assert overlaid["price_limit_check_enabled"] is True
    assert overlaid["adaptive_slippage_enabled"] is True
    assert overlaid["volume_limit_enabled"] is False
    assert overlaid["volume_limit_ratio"] is None
    assert snapshot_payload(overlaid)["effective_flags"] == [
        "daily_close_peak_enabled", "volume_limit_enabled",
    ]


def test_snapshot_payload_effective_flags_absent_when_no_overlay():
    payload = snapshot_payload(expand_profile(PROFILE_LEGACY))
    assert "effective_flags" not in payload
    # effective_flags 本身不进指纹（只看真实开关值）
    base = expand_profile(PROFILE_LEGACY)
    assert fingerprint(base) == fingerprint(
        overlay_effective_flags(base, volume_limit_enabled=False))
