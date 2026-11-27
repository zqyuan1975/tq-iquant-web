"""
风控体系（文档八）— 量化落地，杜绝大亏
========================================
仓位量化规则、交易频率、最大回撤控制、铁律检查。
违反任何一条 → 暂停交易，复盘后再重新开始。
"""
from typing import Dict, List, Any, Optional
from datetime import datetime, date

import pandas as pd
import numpy as np

from strategy.discipline_config import D, IRON_RULES  # v1.2 单一权威源


# ============================================================
# 1. 仓位量化规则（v1.2：强势30% / 震荡20% / 破位10% / 空头0）
# ============================================================

def position_limit(market_state: str) -> float:
    """总仓位上限 — 唯一出口为 discipline_config.D，禁止本地硬编码。"""
    return D.position_cap(market_state)


def assess_market(index_df: pd.DataFrame, week_df: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """
    评估大盘状态（v1.2）。仓位一律由 D.position_cap_by_price 判定：
      破位（上证<3574.27）→10%；单日跌>3%→0%；上证>MA20→30%；其余→20%。
    """
    out = {"state": "震荡", "index_change_pct": 0.0, "position_limit": D.position_cap("震荡")}
    if index_df is None or len(index_df) < 2:
        return out

    chg = (float(index_df["close"].iloc[-1]) / float(index_df["close"].iloc[-2]) - 1)
    close = float(index_df["close"].iloc[-1])
    out["index_change_pct"] = chg * 100

    from core.indicators import ma
    ma20 = float(ma(index_df["close"], 20).iloc[-1]) if len(index_df) >= 20 else None
    week_up = True
    if week_df is not None and len(week_df) >= 15:
        from core.indicators import ma_slope_up
        week_up = ma_slope_up(week_df["close"], 5, lookback=3)

    state, cap = D.position_cap_by_price(close, ma20, week_up, chg)
    if state == "震荡" and not week_up:
        state = "震荡(周线偏弱)"
    out["state"] = state
    out["position_limit"] = cap
    return out


# ============================================================
# 2. 交易频率量化（文档八(二)）
# ============================================================

def check_trade_frequency(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    交易频率检查（v1.2）：周≤2、月≤8、日≤2只（合计≤7%）；
    连续3笔止损停3日；单周止损2次当周停新仓。上限全部读 D.frequency。
    """
    out = {"ok": True, "violations": []}
    F = D.frequency

    buys = [t for t in trades if t.get("type") == "buy"]
    stops = [t for t in trades if t.get("type") == "stop"]

    today = date.today()

    # 本周买入次数（周一起算）
    week_start = today - pd.Timedelta(days=today.weekday())
    week_buys = [t for t in buys if _parse_date(t.get("date", "")) >= week_start.date()] if week_buys_has_dates(buys) else []
    if len(week_buys) > F["max_per_week"]:
        out["violations"].append(f"本周买入{len(week_buys)}次>{F['max_per_week']}次")

    # 本月买入
    month_buys = [t for t in buys if t.get("date") and _parse_date(t.get("date", "")).month == today.month]
    if len(month_buys) > F["max_per_month"]:
        out["violations"].append(f"本月买入{len(month_buys)}次>{F['max_per_month']}次")

    # 当日买入（v1.2：≤2只）
    today_buys = [t for t in buys if _parse_date(t.get("date", "")) == today]
    if len(today_buys) > F["max_new_per_day"]:
        out["violations"].append(f"今日买入{len(today_buys)}只>{F['max_new_per_day']}只（合计≤{F['max_new_per_day_pct']*100:.0f}%）")

    # 连续 N 笔止损暂停
    need = F["stop_streak_pause"]
    if len(stops) >= need:
        recent = sorted(stops, key=lambda t: t.get("date", ""), reverse=True)[:need]
        d0 = _parse_date(recent[0].get("date", ""))
        if (today - d0).days <= F["stop_streak_days"]:
            out["violations"].append(f"连续{need}笔止损，{F['stop_streak_days']}个交易日内暂停交易")

    # 单周止损次数熔断
    week_stops = [t for t in stops if _parse_date(t.get("date", "")) >= week_start.date()]
    if len(week_stops) >= F["week_stop_pause"]:
        out["violations"].append(f"单周止损{len(week_stops)}次≥{F['week_stop_pause']}次，当周停止新开仓")

    out["ok"] = len(out["violations"]) == 0
    return out


def week_buys_has_dates(buys: List[Dict]) -> bool:
    return any(_parse_date(t.get("date", "")) != date(1900, 1, 1) for t in buys)


def _parse_date(s: str) -> date:
    if not s:
        return date(1900, 1, 1)
    try:
        s = str(s).replace("/", "-")
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return date(1900, 1, 1)


# ============================================================
# 3. 最大回撤控制（文档八(三)）
# ============================================================

def check_drawdown(equity_curve: List[float], monthly_dd: float = 0.0, yearly_dd: float = 0.0) -> Dict[str, Any]:
    """回撤检查（阈值读 D.drawdown）。"""
    out = {"ok": True, "level": "正常", "violations": []}
    DD = D.drawdown
    if monthly_dd >= DD["month_pause"]:
        out["violations"].append(f"月度回撤≥{DD['month_pause']*100:.0f}%，清仓所有标的，空仓观望")
        out["level"] = "月度警戒"
    if yearly_dd >= DD["year_pause"]:
        out["violations"].append(f"年度回撤≥{DD['year_pause']*100:.0f}%，暂停交易1个月，全面复盘")
        out["level"] = "年度警戒"
    if equity_curve and len(equity_curve) > 2:
        peak = max(equity_curve)
        cur_dd = (peak - equity_curve[-1]) / peak if peak > 0 else 0
        out["current_dd"] = cur_dd
        if cur_dd >= DD["month_pause"]:
            out["violations"].append(f"当前回撤{cur_dd*100:.1f}%≥{DD['month_pause']*100:.0f}%")
    out["ok"] = len(out["violations"]) == 0
    return out


# ============================================================
# 4. 体系铁律检查（文档十一）
# ============================================================

# IRON_RULES 由 discipline_config 导入（v1.2 口径：单票≤5%、连3次止损停3日），
# 此处不再重复定义，避免覆盖权威版本。


def iron_rules_check(checks: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    """
    铁律检查清单。checks: {rule_index: 是否遵守}，未提供则默认全部待检。
    """
    out = {"ok": True, "items": []}
    checks = checks or {}
    for i, rule in enumerate(IRON_RULES):
        status = "通过" if checks.get(i) else "待检"
        if checks.get(i) is False:
            out["ok"] = False
            status = "违反!"
        out["items"].append({"idx": i + 1, "rule": rule, "status": status})
    return out


# ============================================================
# 5. V1.0手册附加：五档大盘评估（参考对照，不替代 assess_market）
# ============================================================

def assess_market_v2(index_df: pd.DataFrame) -> Dict[str, Any]:
    """
    五档大盘评估（状态判定保留 V1.0 手册文字，仓位上限已统一为 v1.2：
    强势30% / 震荡20% / 破位10% / 空头0，由 D.position_cap 给出）。
    不再返回任何 80/60/50/30% 旧值。
    """
    from core.indicators import ma, vol_ma

    out = {"state": "数据不足", "position_limit": 0.0, "detail": ""}
    if index_df is None or len(index_df) < 65:
        return out

    close = index_df["close"]
    vol = index_df["volume"]
    cur = float(close.iloc[-1])
    ma20 = float(ma(close, 20).iloc[-1])
    ma60 = float(ma(close, 60).iloc[-1])
    v5 = float(vol_ma(vol, 5).iloc[-1])
    cur_vol = float(vol.iloc[-1])
    chg = (float(close.iloc[-1]) / float(close.iloc[-2]) - 1) if len(close) >= 2 else 0

    # 均线排列
    bull_align = cur > ma20 > ma60
    # 量能
    if v5 > 0:
        vol_ratio = cur_vol / v5
        expand = vol_ratio >= 1.2
        shrink = vol_ratio <= 0.8
    else:
        expand = shrink = False

    if cur > ma20 and bull_align and expand:
        state = "强势多头"
    elif cur > ma20 and (shrink or chg < 0):
        state = "弱多头"
    elif cur > ma60 and cur <= ma20:
        state = "震荡"
    elif cur <= ma20 and expand:
        state = "强空头"
    elif cur <= ma20:
        state = "弱势空头"
    else:
        state = "震荡"
    # 破位线优先（v1.2）：上证低于生命线时无条件 10%
    if cur < D._cfg["breakdown_line"]:
        state, cap = "破位", D.position_cap("破位")
    else:
        cap = D.position_cap(state)

    out.update({
        "state": state, "position_limit": cap,
        "close": cur, "ma20": ma20, "ma60": ma60,
        "vol_ratio": round(vol_ratio, 2) if v5 > 0 else None,
        "detail": f"指数{cur:.0f} vs MA20={ma20:.0f}/MA60={ma60:.0f}，量比{vol_ratio:.2f}（{'放量' if expand else '缩量' if shrink else '平量'}）",
    })
    return out


# ============================================================
# 6. V1.0手册附加：资金纪律检查（参考，不替代工具止损）
# ============================================================

def risk_caps_check(portfolio: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    手册资金纪律检查（V1.0手册第六章）：
      单笔最大亏损 ≤ 总资金2%（止损幅度×仓位比例≤2%）
      单票最大亏损 ≤ 总资金4%（分笔止损累计）
      总持仓风险敞口 ≤ 总资金6%（所有止损合计）
      连亏3笔 → 暂停1周；累计亏损10% → 暂停1月
    作为参考检查输出，不替代工具止损体系。
    """
    out = {"ok": True, "items": [], "violations": []}

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    total_risk = 0.0
    per_symbol = {}
    for item in portfolio:
        pos = _f(item.get("position_pct", 0))
        stop = _f(item.get("stop_pct", 0.08))
        risk = pos * stop
        total_risk += risk
        code = item.get("code", "?")
        per_symbol[code] = per_symbol.get(code, 0.0) + risk

    checks = [
        ("单笔止损×仓位 ≤ 2%", total_risk <= 0.02 if len(portfolio) == 1 else True),
        ("单票累计止损 ≤ 4%", all(v <= 0.04 for v in per_symbol.values())),
        ("总持仓风险敞口 ≤ 6%", total_risk <= 0.06),
    ]
    for name, ok in checks:
        out["items"].append({"name": name, "ok": ok})
        if not ok:
            out["ok"] = False
            out["violations"].append(name)

    if total_risk > 0.06:
        out["violations"].append(f"总敞口{total_risk*100:.1f}%>6%")
    for code, v in per_symbol.items():
        if v > 0.04:
            out["violations"].append(f"{code}单票敞口{v*100:.1f}%>4%")

    out["total_risk"] = round(total_risk * 100, 1)
    return out

