"""分钟数据分层取数的档位判定（纯函数，无 IO、无轮次逻辑）。

口径与引擎完全同源：某策略的「生效评估周期」= ``{period} ∪
parse_risk_eval_periods(risk_eval_periods)``（语义见
``core.engine.strategy_context.StrategyContext.effective_risk_eval_periods``）。
下载侧必须用同一口径，不能另立一套。

规则：
- 同一票被多个组合/策略覆盖 → 取最严档位（``t0 < t1 < t2``）；
- 会话持仓无条件 ``t0``（与该票所在池的策略周期无关）；
- 未知周期/空周期/未覆盖 → ``t0``（宁可多拉，不可少拉）。

第 1 步「只观测」：本模块只产出判定与估算，不改变任何请求行为。
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional

TIER_T0 = "t0"
TIER_T1 = "t1"
TIER_T2 = "t2"

#: 档位严苛度：数值越小越严（取最严 = 取 ``min``）。
TIER_ORDER = {TIER_T0: 0, TIER_T1: 1, TIER_T2: 2}

#: 周期 → 该周期单独存在时所需的档位。1m/5m 必须 60 秒；15m/30m/1h 5 分钟
#: 足够；日线以上只需当日一根。
PERIOD_TIER = {
    "1m": TIER_T0, "5m": TIER_T0,
    "15m": TIER_T1, "30m": TIER_T1, "1h": TIER_T1,
    "1d": TIER_T2, "1w": TIER_T2, "1mon": TIER_T2,
}

#: t1 的目标节拍（秒）：仅用于「分层后需求 rps」的估算，第 1 步不参与取数。
T1_INTERVAL_SECONDS = 300.0


def _code6(value) -> str:
    """代码 → 6 位数字串（无法规整返回空串）。与下载器内部口径一致。"""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[:6] if len(digits) >= 6 else ""


def tier_for_periods(periods) -> str:
    """一组生效评估周期 → 最严档位；空集/含未知周期 → ``t0``（保守）。"""
    items = []
    for item in periods or ():
        text = str(item or "").strip()
        if text:
            items.append(text)
    if not items:
        return TIER_T0
    result: Optional[str] = None
    for text in items:
        result = stricter(result, PERIOD_TIER.get(text, TIER_T0))
    return result or TIER_T0


def stricter(current, incoming) -> str:
    """取更严档位（``TIER_ORDER`` 更小者胜）；``current`` 为空时返回 ``incoming``。

    未知档位字符串按最严（``t0``）处理：判定口径出错时只会多拉，不会少拉。
    """
    base = None if current is None else (
        current if current in TIER_ORDER else TIER_T0)
    other = None if incoming is None else (
        incoming if incoming in TIER_ORDER else TIER_T0)
    if base is None:
        return other or TIER_T0
    if other is None:
        return base
    return base if TIER_ORDER[base] <= TIER_ORDER[other] else other


def build_tier_map(rows: Iterable, positions=()) -> Dict[str, str]:
    """``rows``: ``[(该组合的生效评估周期集合, 该组合的 6 位代码集合), ...]``

    ``positions``: 会话持仓代码。
    返回 ``{code6: "t0"|"t1"|"t2"}``；持仓强制 ``t0``；未出现在任何 row 的
    代码不写入（由下载器按 ``t0`` 兜底）。
    """
    out: Dict[str, str] = {}
    for row in rows or ():
        try:
            periods, codes = row
        except (TypeError, ValueError):
            continue
        tier = tier_for_periods(periods)
        for code in codes or ():
            code6 = _code6(code)
            if code6:
                out[code6] = stricter(out.get(code6), tier)
    for code in positions or ():
        code6 = _code6(code)
        if code6:
            out[code6] = TIER_T0
    return out


def tier_plan(codes: Iterable, tiers: Optional[dict],
              interval_seconds: float) -> dict:
    """按档位统计代码数，并估算「分层后每 interval」的请求量与折算 rps。

    只做估算（只观测）：``required_rps`` 是「假如 t0 每轮、t1 每 300 秒、
    t2 只在盘前/盘后各一次」下 2000 只所需速率，用于与 ``actual_rps`` 对比；
    第 1 步不据此改变任何请求。
    """
    seen = 0
    counts = {TIER_T0: 0, TIER_T1: 0, TIER_T2: 0}
    unknown = 0
    for code in codes or ():
        seen += 1
        code6 = _code6(code) or str(code or "")
        tier = (tiers or {}).get(code6)
        if tier in counts:
            counts[tier] += 1
        else:
            unknown += 1
    interval = float(interval_seconds or 0)
    t1_rounds = max(int(round(T1_INTERVAL_SECONDS / interval)), 1) \
        if interval > 0 else 1
    must60 = counts[TIER_T0] + unknown
    required_requests = must60 + counts[TIER_T1] / float(t1_rounds)
    return {
        "t0": counts[TIER_T0],
        "t1": counts[TIER_T1],
        "t2": counts[TIER_T2],
        "unknown": unknown,
        "must60": must60,
        "must60_ratio": round(must60 / seen, 4) if seen else 0.0,
        "t1_rounds": t1_rounds,
        "required_requests": round(required_requests, 2),
        "required_rps": (round(required_requests / interval, 3)
                         if interval > 0 else None),
    }


__all__ = [
    "PERIOD_TIER", "T1_INTERVAL_SECONDS", "TIER_ORDER", "TIER_T0", "TIER_T1",
    "TIER_T2", "build_tier_map", "stricter", "tier_for_periods", "tier_plan",
]
