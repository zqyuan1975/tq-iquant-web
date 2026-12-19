"""B6 考核口径验收计算（默认 absolute，不改变任何回测行为）。

策略定位决定考核口径：
- absolute（绝对收益型，默认）：年化收益 / 最大回撤 / 卡玛比率 / 夏普比率。
- relative（相对收益型）：信息比率 / 超额年化 / 下行捕获率。

absolute 门槛的联动规则（2026-12-19）：
- 年化收益门槛可配置（``backtest.acceptance.annual_return_min``，默认 0.08）；
- 最大回撤门槛 = 年化门槛 × 倍数（``backtest.acceptance.max_drawdown_multiple``，
  默认 1.5 → 0.12）。年化门槛调大 → 回撤门槛等比放大，调小 → 等比缩小；
- 卡玛比率 ≥ 1.0、夏普比率 ≥ 1.0 为硬编码，不随配置联动。

compute_acceptance 输入评估指标 dict（backtest_evaluations 序列化值），
输出验收结论：pass=True 全过 / False 有不过 / None 数据不足（任一指标缺失
且无不过项）。该模块只做口径判定，不回写指标、不影响回测执行。
"""
from typing import Dict, List, Optional

# absolute 默认门槛（配置读不到/非法时回落）
DEFAULT_ANNUAL_RETURN_MIN = 0.08
DEFAULT_DRAWDOWN_MULTIPLE = 1.5

# 硬编码门槛：卡玛、夏普同时 ≥ 1.0，不参与动态联动
HARD_MIN_CALMAR = 1.0
HARD_MIN_SHARPE = 1.0


def _fmt_pct(v: float) -> str:
    """0.08 → '8%'，0.125 → '12.5%'（避免浮点尾数）。"""
    return f"{round(v * 100, 4):g}%"


def _absolute_thresholds() -> tuple:
    """热读绝对收益门槛，返回 (annual_min, drawdown_max)。非法值逐项回落默认。"""
    annual = DEFAULT_ANNUAL_RETURN_MIN
    multiple = DEFAULT_DRAWDOWN_MULTIPLE
    try:
        from core.config import load_config
        cfg = ((load_config() or {}).get("backtest") or {}).get("acceptance") or {}
        if not isinstance(cfg, dict):
            cfg = {}
        raw_annual = cfg.get("annual_return_min")
        raw_multiple = cfg.get("max_drawdown_multiple")
        if raw_annual is not None:
            annual = float(raw_annual)
        if raw_multiple is not None:
            multiple = float(raw_multiple)
    except Exception:  # noqa: BLE001 配置读不到按默认，不影响验收行为
        annual, multiple = DEFAULT_ANNUAL_RETURN_MIN, DEFAULT_DRAWDOWN_MULTIPLE
    if annual <= 0 or annual >= 1:
        annual = DEFAULT_ANNUAL_RETURN_MIN
    if multiple <= 0:
        multiple = DEFAULT_DRAWDOWN_MULTIPLE
    return annual, annual * multiple


def _absolute_checks() -> List[tuple]:
    """按当前配置生成 absolute 检查项 [(metric, op, threshold, label)]。"""
    annual, drawdown = _absolute_thresholds()
    return [
        ("annual_return", ">=", annual, f"年化收益率 ≥ {_fmt_pct(annual)}"),
        ("max_drawdown", "<=", drawdown, f"最大回撤 ≤ {_fmt_pct(drawdown)}"),
        ("calmar_ratio", ">=", HARD_MIN_CALMAR,
         f"卡玛比率 ≥ {HARD_MIN_CALMAR:.1f}"),
        ("sharpe_ratio", ">=", HARD_MIN_SHARPE,
         f"夏普比率 ≥ {HARD_MIN_SHARPE:.1f}"),
    ]


# 口径 → [(指标键, 比较符, 阈值, 中文标签)]
# absolute 的阈值是"默认参考"（Backtest.vue/HTML 报告不读阈值、只读 checks），
# 真正生效值由 compute_acceptance 内 _absolute_checks() 热读配置生成。
ACCEPTANCE_PROFILES: Dict[str, List[tuple]] = {
    "absolute": [
        ("annual_return", ">=", DEFAULT_ANNUAL_RETURN_MIN,
         f"年化收益率 ≥ {_fmt_pct(DEFAULT_ANNUAL_RETURN_MIN)}"),
        ("max_drawdown", "<=", DEFAULT_ANNUAL_RETURN_MIN * DEFAULT_DRAWDOWN_MULTIPLE,
         f"最大回撤 ≤ {_fmt_pct(DEFAULT_ANNUAL_RETURN_MIN * DEFAULT_DRAWDOWN_MULTIPLE)}"),
        ("calmar_ratio", ">=", HARD_MIN_CALMAR,
         f"卡玛比率 ≥ {HARD_MIN_CALMAR:.1f}"),
        ("sharpe_ratio", ">=", HARD_MIN_SHARPE,
         f"夏普比率 ≥ {HARD_MIN_SHARPE:.1f}"),
    ],
    "relative": [
        ("information_ratio", ">=", 0.5, "信息比率 ≥ 0.5"),
        ("excess_annual_return", ">=", 0.0, "超额年化收益 ≥ 0"),
        ("down_capture_ratio", "<=", 1.0, "下行捕获率 ≤ 100%"),
    ],
}

_OPS = {
    ">=": lambda v, t: v >= t,
    "<=": lambda v, t: v <= t,
}


def compute_acceptance(evals: Optional[dict], profile: str) -> dict:
    """按口径计算验收结论。

    :param evals: 评估指标 dict（值可为 None/str(Decimal)，自动转 float）。
    :param profile: "absolute" | "relative"（未知值回落 absolute）。
    :returns: {"profile", "pass": True/False/None, "checks": [
        {"metric", "op", "threshold", "value", "pass", "label"}]}
        单指标 value 为 None（数据不足）→ 该 check pass=None；
        overall：有 False → False，否则有 None → None，否则 True。
    """
    effective = profile if profile in ACCEPTANCE_PROFILES else "absolute"
    checks_conf = _absolute_checks() if effective == "absolute" else ACCEPTANCE_PROFILES[effective]
    evals = evals or {}
    checks = []
    has_fail = False
    has_unknown = False
    for metric, op, threshold, label in checks_conf:
        raw = evals.get(metric)
        value: Optional[float] = None
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = None
        passed: Optional[bool] = None
        if value is not None:
            passed = _OPS[op](value, threshold)
        if passed is False:
            has_fail = True
        elif passed is None:
            has_unknown = True
        checks.append({
            "metric": metric,
            "op": op,
            "threshold": threshold,
            "value": value,
            "pass": passed,
            "label": label,
        })
    overall: Optional[bool]
    if has_fail:
        overall = False
    elif has_unknown:
        overall = None
    else:
        overall = True
    return {"profile": effective, "pass": overall, "checks": checks}
