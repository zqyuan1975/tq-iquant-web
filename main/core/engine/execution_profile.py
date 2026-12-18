"""回测执行档位（N1，2026-11-18）。

把「成交假设」集中成两档，避免用户自己在十几个开关里拼装：

  * ``legacy``（默认）：与接线前逐字一致——不新增任何约束。
  * ``realistic``：涨跌停校验、成交量上限 10%、自适应滑点、日终抬峰、成交量不足
    部分成交（残量回队）、每交易日首根 bar 不买入。

run 级可显式覆盖单项（``overrides``），最终**展开后的每个开关都写进
``params_snapshot.execution``**（含 profile 名与版本），并进增量
``schema_fingerprint`` —— 档位或任一开关变化即判废旧接缝。
"""

from decimal import Decimal
from typing import Optional

EXECUTION_PROFILE_VERSION = "execution_profile_v1"

PROFILE_LEGACY = "legacy"
PROFILE_REALISTIC = "realistic"
PROFILES = (PROFILE_LEGACY, PROFILE_REALISTIC)

# 键顺序固定，便于快照/指纹逐字段比对。
_FLAG_KEYS = (
    "price_limit_check_enabled",
    "volume_limit_enabled",
    "adaptive_slippage_enabled",
    "daily_close_peak_enabled",
    "partial_fill_enabled",
    "first_bar_no_fill",
)

_LEGACY = {
    "price_limit_check_enabled": True,
    "volume_limit_enabled": False,
    "adaptive_slippage_enabled": False,
    "daily_close_peak_enabled": False,
    "partial_fill_enabled": False,
    "first_bar_no_fill": False,
}

_REALISTIC = {
    "price_limit_check_enabled": True,
    "volume_limit_enabled": True,
    "adaptive_slippage_enabled": True,
    "daily_close_peak_enabled": True,
    "partial_fill_enabled": True,
    "first_bar_no_fill": True,
}

DEFAULT_VOLUME_LIMIT_RATIO = Decimal("0.10")


def normalize_profile(name: Optional[str]) -> str:
    value = (name or PROFILE_LEGACY).strip().lower()
    if value not in PROFILES:
        raise ValueError("execution_profile 仅支持 legacy / realistic")
    return value


def expand_profile(name: Optional[str] = None,
                   overrides: Optional[dict] = None) -> dict:
    """返回展开后的开关字典（含 ``profile`` / ``volume_limit_ratio``）。

    ``overrides`` 里值为 None 的键视为「不覆盖」；未知键忽略（防前端多传）。
    """
    profile = normalize_profile(name)
    flags = dict(_REALISTIC if profile == PROFILE_REALISTIC else _LEGACY)
    for key, value in (overrides or {}).items():
        if key in _FLAG_KEYS and value is not None:
            flags[key] = bool(value)
    flags["profile"] = profile
    flags["volume_limit_ratio"] = (
        DEFAULT_VOLUME_LIMIT_RATIO if flags["volume_limit_enabled"] else None)
    flags["version"] = EXECUTION_PROFILE_VERSION
    return flags


def snapshot_payload(flags: dict) -> dict:
    """JSON 安全形态（Decimal → 字符串），写 ``params_snapshot.execution``。"""
    payload = {key: flags.get(key) for key in _FLAG_KEYS}
    payload["profile"] = flags.get("profile", PROFILE_LEGACY)
    payload["version"] = flags.get("version", EXECUTION_PROFILE_VERSION)
    ratio = flags.get("volume_limit_ratio")
    payload["volume_limit_ratio"] = str(ratio) if ratio is not None else None
    # 2026-12-18：单条回测的 run 级覆盖/组合生效值可能让 legacy 档内的个别开关
    # 实际打开。把被生效值改写的键列出来，避免快照只写 profile=legacy 造成误读。
    # 该键不进 fingerprint（fingerprint 只看真实开关值），故不影响增量接缝判定。
    if flags.get("effective_flags"):
        payload["effective_flags"] = list(flags["effective_flags"])
    return payload


# 可被 run 级覆盖 / 组合默认改写的执行开关（顺序固定，便于审计逐项比对）。
EFFECTIVE_FLAG_KEYS = (
    "price_limit_check_enabled",
    "volume_limit_enabled",
    "volume_limit_ratio",
    "adaptive_slippage_enabled",
    "daily_close_peak_enabled",
)


def overlay_effective_flags(flags: dict, **effective) -> dict:
    """把实际生效的执行开关写回档位展开字典，供快照/审计使用。

    这里只改快照用的展开字典，**不改撮合行为**：引擎读取的 ``run_options``
    只消费 partial_fill/first_bar_no_fill/口径/限价/随机滑点等键，volume/
    adaptive/peak 由 service 层在 Portfolio 实例上装配。value=None 表示
    「多组合取值不一致 / 无从判定」，保留档位默认值并在快照中如实留白。
    """
    out = dict(flags)
    applied: list[str] = []
    for key in EFFECTIVE_FLAG_KEYS:
        val = effective.get(key)
        if val is None:
            continue
        # ratio 保留 Decimal/原值，由 snapshot_payload 统一转 JSON 安全字符串
        out[key] = val if key == "volume_limit_ratio" else bool(val)
        applied.append(key)
    if out.get("volume_limit_enabled") and out.get("volume_limit_ratio") is None:
        out["volume_limit_ratio"] = DEFAULT_VOLUME_LIMIT_RATIO
    if not out.get("volume_limit_enabled"):
        out["volume_limit_ratio"] = None
    if applied:
        out["effective_flags"] = sorted(
            set(out.get("effective_flags") or ()) | set(applied))
    return out


def fingerprint(flags: dict) -> str:
    """增量指纹分项：profile + 展开后的每个开关（不含 version 之外的派生值）。"""
    payload = snapshot_payload(flags)
    return "|".join([
        payload.get("version") or "",
        payload.get("profile") or "",
        *[("%s=%s" % (k, int(bool(payload.get(k))))) for k in _FLAG_KEYS],
        "ratio=%s" % (payload.get("volume_limit_ratio") or ""),
    ])
