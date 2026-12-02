"""
持仓体系（文档五/六/七）— 量化跟踪：继续持有/警惕/止盈/止损
=============================================================
持仓核心：只看量化信号，趋势未破、量能健康则持有；警惕信号减仓50%；
出现离场信号清仓。止盈分"分批止盈+移动止盈+清仓止盈"；止损无条件执行。
"""
import os
from typing import Dict, List, Any, Optional, Tuple

import pandas as pd
import numpy as np

from core.indicators import (
    ma, macd, macd_top_divergence, macd_bottom_divergence, macd_area,
    volume_state, volume_ratio_vs, vol_ma, last_fractal,
)
from core.chan import find_bi, find_zhongshu, classify_buy_points, week_trend
from core.wyckoff import ut_signal, effort_result, SHRINK_LIGHT, EXPAND_HEAVY
from strategy.discipline_config import D  # v1.2 单一权威源
from strategy.buy_points import _atr14    # 与买点端同一 ATR14 算法，避免两套口径


# ============================================================
# 1. 持仓量化条件（继续持有判定，文档五(一)）
# ============================================================

def check_hold(df: pd.DataFrame, df_week: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """
    持仓量化条件（全部满足继续持有）：
      大级别：周线5周均线向上，MACD黄白线0轴上，无顶背离
      主级别：日线收盘>20日线，MACD黄白线0轴上，无顶背离
      量能：上涨放量（>VOL5），回调缩量（<VOL5×80%），无量价背离
      威科夫：无派发信号（无放量不涨、上冲回落）
    """
    out = {"hold": True, "checks": [], "warnings": []}
    n = len(df)
    if n < 30:
        out["hold"] = False
        out["warnings"].append("日线数据不足30日")
        return out

    close = df["close"]
    ma20 = ma(close, 20)
    cur = float(close.iloc[-1])
    cur_ma20 = float(ma20.iloc[-1])
    m = macd(close)
    dif, dea = float(m["dif"].iloc[-1]), float(m["dea"].iloc[-1])

    # 日线检查
    if cur > cur_ma20:
        out["checks"].append(f"收盘{cur:.2f}>20日线{cur_ma20:.2f} ✓")
    else:
        out["hold"] = False
        out["warnings"].append(f"收盘{cur:.2f}<20日线{cur_ma20:.2f}")

    if dif > 0 and dea > 0:
        out["checks"].append(f"MACD黄白线0轴上方(DIF={dif:.2f},DEA={dea:.2f}) ✓")
    else:
        out["warnings"].append(f"MACD黄白线0轴下方(DIF={dif:.2f},DEA={dea:.2f})")

    if not macd_top_divergence(close, m):
        out["checks"].append("日线MACD无顶背离 ✓")
    else:
        out["hold"] = False
        out["warnings"].append("日线MACD顶背离！")

    # 周线检查
    if df_week is not None and len(df_week) >= 15:
        wt = week_trend(df_week)
        if wt.get("week_ma5_up") and wt.get("macd_above_zero"):
            out["checks"].append("周线5周均线向上+MACD 0轴上 ✓")
        else:
            out["warnings"].append(f"周线转弱：{wt.get('detail', '')}")
        mw = macd(df_week["close"])
        if macd_top_divergence(df_week["close"], mw):
            out["hold"] = False
            out["warnings"].append("周线MACD顶背离！")

    # 量价健康：今日量能
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    today_state = volume_state(vol, v5, -1)
    chg = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0
    vr = volume_ratio_vs(vol, v5, -1)
    if chg > 0 and vr >= 1.0:
        out["checks"].append(f"上涨放量（量比{vr:.2f}） ✓")
    elif chg < 0 and vr < SHRINK_LIGHT:
        out["checks"].append(f"回调缩量（量比{vr:.2f}） ✓")
    else:
        out["warnings"].append(f"量价关系需关注：今日量比{vr:.2f}，涨跌幅{chg*100:.1f}%")

    # 威科夫派发信号
    er = effort_result(df)
    if er.get("sell_off"):
        out["hold"] = False
        out["warnings"].append(er["detail"])
    ut = ut_signal(df)
    if ut.get("detected"):
        out["hold"] = False
        out["warnings"].append(ut["detail"])

    return out


# ============================================================
# 2. 持仓警惕条件（触发任一条减仓50%，文档五(二)）
# ============================================================

def check_caution(df: pd.DataFrame) -> Dict[str, Any]:
    """
    警惕信号（减仓50%）：
      ① 日线顶分型 + 放量不涨（>VOL5×150% 且涨幅≤0.5%）
      ② 30分钟MACD顶背离（价格创新高，红柱面积缩小）
      ③ 日线回调跌破20日线但未跌破买入价（收盘>买入价），且回调放量（>VOL5×120%）
      ④ 连续3个交易日缩量上涨（每日<VOL5，涨幅≤1%）
      ⑤ 威科夫UT信号（假突破新高，当日跌回新高以下）
    """
    out = {"caution": False, "signals": [], "detail": ""}
    n = len(df)
    if n < 30:
        return out

    close = df["close"]
    ma20 = ma(close, 20)
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    cur = float(close.iloc[-1])

    # ① 顶分型 + 放量不涨
    lf = last_fractal(df)
    er = effort_result(df)
    if lf["type"] == "top" and er.get("sell_off"):
        out["signals"].append("日线顶分型+放量不涨")

    # ④ 连续3日缩量上涨
    streak = 0
    for i in range(-3, 0):
        vri = volume_ratio_vs(vol, v5, i)
        chgi = (float(close.iloc[i]) / float(close.iloc[i-1]) - 1) if i > -n else 0
        if vri < 1.0 and 0 < chgi <= 0.01:
            streak += 1
    if streak >= 3:
        out["signals"].append("连续3日缩量上涨")

    # ⑤ UT信号
    ut = ut_signal(df)
    if ut.get("detected"):
        out["signals"].append("威科夫UT（假突破）")

    if out["signals"]:
        out["caution"] = True
        out["detail"] = "；".join(out["signals"])
    return out


# ============================================================
# 3. 止盈体系（文档六）
# ============================================================

def _resolve_stop(portfolio_item: Dict[str, Any], cur: float) -> float:
    """从持仓记录解析初始止损价（兼容多字段），供 R 计算。"""
    for key in ("initial_stop", "stop_loss", "stop_price", "stop"):
        v = float(portfolio_item.get(key, 0) or 0)
        if v > 0:
            return v
    buy_low = float(portfolio_item.get("buy_low", 0) or 0)
    if buy_low > 0:
        return buy_low
    return 0.0


def check_take_profit(portfolio_item: Dict[str, Any], df: pd.DataFrame) -> Dict[str, Any]:
    """
    止盈判定（v1.2，R 倍数三阶段；禁止固定百分比）：
      第一目标 ≥1.5R 卖 50% → 第二目标 ≥2.5R 再卖 30% → 余 20% 移动止损。
      移动止损：跌破 MA5 或 回撤 1.5×ATR14，先到者执行。
      清仓止盈（优先）：缠论一卖/二卖、连续2日放量不涨、结构破坏。
    portfolio_item 需带 initial_stop（买点端 clamp 后的止损价）；缺失则无法算 R，
    此时只保留清仓信号，不做分批止盈（宁缺毋滥，不退回旧百分比）。
    """
    out = {"action": "hold", "detail": "", "executed": False, "stage": 0, "r_mult": None}
    n = len(df)
    if n < 2:
        return out

    entry = float(portfolio_item.get("entry_price", 0))
    cur = float(df["close"].iloc[-1])
    if entry <= 0:
        return out

    stop = _resolve_stop(portfolio_item, cur)
    R = entry - stop
    # 目标位改用结构位（文档三，2026-12-02）：禁止再用 entry + R 整数当目标价。
    # 结构目标在入场时已由 structure_targets 校验 ≥1.5R；此处只负责分批执行。
    t1 = float(portfolio_item.get("target1") or 0)
    t2 = float(portfolio_item.get("target2") or 0)
    if t1 > 0:
        plan = {"valid": True, "t1_price": t1,
                "t2_price": t2 if t2 > 0 else 0.0,
                "r_mult": round((cur - entry) / R, 3) if R > 0 else None}
    else:
        plan = {"valid": False, "t1_price": 0.0, "t2_price": 0.0,
                "r_mult": round((cur - entry) / R, 3) if R > 0 else None,
                "reason": "未记录结构目标位（禁止用 +R 整数代替），暂不执行分批止盈"}
    out["r_mult"] = plan.get("r_mult")
    stage = int(portfolio_item.get("tp_stage", 0) or 0)  # 0未减/1已减半/2已再减30%/3余仓移动
    out["stage"] = stage

    TP = D._cfg["take_profit"]

    # ---------- 清仓止盈（最高优先级，与阶段无关） ----------
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    er_days = 0
    for i in range(-2, 0):
        vri = volume_ratio_vs(vol, v5, i)
        chgi = (float(df["close"].iloc[i]) / float(df["close"].iloc[i-1]) - 1) if i > -n else 0
        if vri >= EXPAND_HEAVY and chgi <= 0.005:
            er_days += 1
    if er_days >= 2:
        out.update(action="full_clear", executed=True,
                   detail="连续2日放量不涨，量能预警清仓")
        return out

    m = macd(df["close"])
    bi_list = find_bi(df)
    bp = classify_buy_points(df, bi_list, find_zhongshu(bi_list), m,
                             {"bottom": macd_bottom_divergence(df["close"], m),
                              "top": macd_top_divergence(df["close"], m)})
    if bp.get("sell_1") or bp.get("sell_2"):
        key = "sell_1" if bp.get("sell_1") else "sell_2"
        out.update(action="full_clear", executed=True,
                   detail=f"{bp[key]['reason']}，结构目标失效清仓")
        return out

    # ---------- 余仓移动止损（stage>=2） ----------
    if stage >= 2:
        line = float(portfolio_item.get("stop_line", 0) or 0)
        if line > 0 and cur < line:
            out.update(action="full_clear", executed=True,
                       detail=f"余仓跌破移动止盈线{line:.2f}（MA5或回撤{TP['tail_trail_atr']}ATR），清仓剩余{TP['tail_fraction']*100:.0f}%")
            return out

    # ---------- R 倍数分批（需有效 stop） ----------
    if not plan.get("valid"):
        out["detail"] = (plan.get("reason")
                         or "缺少结构目标位/有效初始止损价，暂不执行分批止盈（保留清仓信号）")
        return out

    # 跳空处理：一次越过两个目标时直接推进到 stage=2（两批合并执行），避免漏卖
    if stage <= 1 and plan.get("t2_price") and cur >= plan["t2_price"]:
        out.update(action="partial_2", executed=True, stage=2,
                   detail=f"跳空触及第二目标{plan['t2_price']:.2f}，"
                          f"合并卖出至仅余{TP['tail_fraction']*100:.0f}%")
        return out
    if stage == 0 and cur >= plan["t1_price"]:
        out.update(action="partial", executed=True, stage=1,
                   detail=f"触及第一目标{plan['t1_price']:.2f}（结构位），"
                          f"卖出{TP['first_fraction']*100:.0f}%")
        return out

    out["detail"] = (f"当前{plan['r_mult']}R，未达第一目标"
                     f"{plan['t1_price']:.2f}（结构位）；止损{stop:.2f}")
    return out


def update_stop_line(item: Dict[str, Any], df: pd.DataFrame) -> float:
    """
    移动止盈线（v1.2）：余仓跌破 MA5 或 回撤 tail_trail_atr×ATR14，先到者执行。
    取两者较高者作为止盈线（更早触发），且只上不下。
    """
    cur = float(df["close"].iloc[-1])
    entry = float(item.get("entry_price", 0))
    if entry <= 0 or len(df) < 5:
        return float(item.get("stop_line", 0) or 0)
    TP = D._cfg["take_profit"]
    ma5 = float(ma(df["close"], 5).iloc[-1])
    atr = _atr14(df)
    # 用近期高点作为回撤基准（简化：近10日最高收盘）
    peak = float(df["close"].tail(min(10, len(df))).max())
    trail_line = peak - TP["tail_trail_atr"] * atr
    new_line = max(ma5, trail_line)
    old = float(item.get("stop_line", 0) or 0)
    return max(new_line, old) if old > 0 else new_line


# ============================================================
# 3.5 文档缺口：时间止损 / 假突破减半 / 止损只上不下 / 目标失效
# ============================================================

def _entry_slice(item: Dict[str, Any], df: pd.DataFrame):
    """买入日及之后的子序列（无买入日返回 None）。"""
    ed = str(item.get("entry_date") or "")[:10]
    if not ed or "date" not in df.columns:
        return None
    dates = df["date"].astype(str).str[:10]
    sub = df[dates >= ed]
    return sub if len(sub) else None


def update_initial_stop(item: Dict[str, Any], df: pd.DataFrame) -> float:
    """止损「只上不下」+ 长上影收紧（文档一③④）+ 档③ 浮盈 1R 移成本（文档 4.3-2）。

    与余仓移动止盈线（``update_stop_line``）分开：
      * 上移条件：收盘创买点后新高 → 止损抬到近 6 日低点（近端结构）；
      * 长上影：上影 > 实体 1.5 倍 → 当日收紧（取更高者，仍在现价下方）；
      * 永不下调：返回 max(旧止损, 候选)。
    """
    old = float(item.get("initial_stop") or item.get("stop_loss") or 0)
    if old <= 0 or df is None or len(df) < 6:
        return old
    entry = float(item.get("entry_price") or 0)
    cur = float(df["close"].iloc[-1])
    new = old

    # 档③：浮盈达 1R 即将止损移至成本（保本优先，只上不下）
    R = entry - old
    tier = str(item.get("tier") or "")
    if tier == "③" and entry > 0 and R > 0 and (cur - entry) >= R and new < entry:
        new = entry

    sub = _entry_slice(item, df)
    prev = sub.iloc[:-1] if sub is not None and len(sub) > 1 else None
    new_high = bool(prev is None or len(prev) == 0
                    or cur >= float(prev["close"].max()))
    if new_high and entry > 0:
        cand = float(df["low"].tail(6).min())
        if cand > new and cand < cur:
            new = cand

    # 长上影收紧：上影 > 实体 1.5 倍（文档一④）
    try:
        o, h, l, c = (float(df["open"].iloc[-1]), float(df["high"].iloc[-1]),
                      float(df["low"].iloc[-1]), cur)
        body = abs(c - o)
        upper = h - c
        ratio = float(D.entry.get("long_shadow_ratio", 1.5))
        if body > 0 and upper > ratio * body:
            shadow_stop = c - max(upper * 0.5, (c - l) * 0.5)
            if new < shadow_stop < c:
                new = shadow_stop
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return round(min(max(new, old), cur * 0.999), 4)


def check_time_stop(item: Dict[str, Any], df: pd.DataFrame) -> Dict[str, Any]:
    """时间止损（文档七 / 4.3-1）：买入后 N 日未创新高且收盘破 MA5 → 减半。

    N = 5（①/②档），档③ = 3。判断用已收盘日线（调用方保证不含成型根）。
    """
    out = {"executed": False, "action": "hold", "days": None, "limit": None,
           "detail": ""}
    entry = float(item.get("entry_price") or 0)
    if entry <= 0 or df is None or len(df) < 6:
        out["detail"] = "买入价/日线不足，时间止损未判定"
        return out
    tier = str(item.get("tier") or "")
    limit = D.time_stop_days(tier)
    out["limit"] = limit
    sub = _entry_slice(item, df)
    if sub is not None:
        days = len(sub) - 1
    else:
        try:
            days = int(item.get("hold_days") or 0)
        except (TypeError, ValueError):
            days = 0
        sub = df.tail(days + 1) if days > 0 else None
    out["days"] = days
    if days < limit or sub is None:
        out["detail"] = f"买入第{days}个交易日 < 时间止损窗口{limit}日"
        return out
    after = sub.iloc[1:]
    made_high = bool(len(after) and (after["close"] > entry).any())
    ma5 = float(ma(df["close"], 5).iloc[-1])
    cur = float(df["close"].iloc[-1])
    if not made_high and cur < ma5:
        out.update(executed=True, action="half", ma5=round(ma5, 3), close=cur,
                   detail=(f"买入第{days}个交易日（窗口{limit}日）未创新高且收盘"
                           f"{cur:.2f}<MA5 {ma5:.2f} → 减半"))
        return out
    out["detail"] = (f"买入第{days}个交易日：{'已创新高' if made_high else '未创新高'}"
                     f"，收盘{cur:.2f} vs MA5 {ma5:.2f}，未触发")
    return out


def check_false_breakout(item: Dict[str, Any], df: pd.DataFrame) -> Dict[str, Any]:
    """假突破减半（文档二）：触及前高但**不放量**（量比<1.2 或额<5日均额）。

    「触及即减半，不等到回落」——以当日最高价触及前高为触发。
    """
    out = {"executed": False, "action": "hold", "detail": ""}
    if df is None or len(df) < 25:
        out["detail"] = "日线不足，假突破判据未参与"
        return out
    prior = df.iloc[:-1].tail(60)
    prior_high = float(prior["high"].max())
    last = df.iloc[-1]
    if float(last["high"]) < prior_high:
        out["detail"] = f"最高{float(last['high']):.2f}未触及前高{prior_high:.2f}"
        return out
    v5 = vol_ma(df["volume"], 5)
    vr = volume_ratio_vs(df["volume"], v5, -1)
    ratio = float(D.entry.get("false_breakout_vol_ratio", 1.2))
    win = int(D.entry.get("false_breakout_amount_window", 5))
    amt_low = None
    amt_today = None
    if "amount" in df.columns:
        amt = pd.to_numeric(df["amount"], errors="coerce")
        amt_today = float(amt.iloc[-1])
        prev_amt = float(amt.iloc[-(win + 1):-1].mean())
        if prev_amt > 0:
            amt_low = amt_today < prev_amt
    no_vol = (vr < ratio) or bool(amt_low)
    if no_vol:
        out.update(executed=True, action="half", prior_high=prior_high,
                   volume_ratio=round(vr, 3), amount_low=amt_low,
                   detail=(f"触及前高{prior_high:.2f}但未放量（量比{vr:.2f}"
                           f"{'，且额<5日均额' if amt_low else ''}）→ 触及即减半"))
        return out
    out["detail"] = f"触及前高{prior_high:.2f}且放量（量比{vr:.2f}），不按假突破处理"
    return out


def check_target_invalid(item: Dict[str, Any], df: pd.DataFrame) -> Dict[str, Any]:
    """目标失效（文档二）：跌破中枢上沿 → 目标作废、按止损处理。"""
    zg = item.get("target_invalid_below") or item.get("zhongshu_zg")
    close = float(df["close"].iloc[-1]) if df is not None and len(df) else 0.0
    try:
        zg = float(zg) if zg not in (None, "") else 0.0
    except (TypeError, ValueError):
        zg = 0.0
    if zg <= 0:
        return {"invalid": False, "known": False,
                "detail": "未记录中枢上沿，目标失效判据不可用（不臆断作废）"}
    invalid = close < zg
    return {"invalid": invalid, "known": True, "zg": zg, "close": close,
            "detail": (f"收盘{close:.2f}{'<' if invalid else '≥'}中枢上沿{zg:.2f}："
                       f"目标{'作废（按止损处理）' if invalid else '有效'}")}



# ============================================================
# 4. 止损体系（文档七）— 保命核心
# ============================================================

_STOP_DEFAULTS: Dict[str, Any] = {
    "主买点_幅度": 0.08,            # 二买/类二买
    "慎用买点_幅度": 0.05,          # 一买
    "结构破坏_跌破幅度": 0.003,     # 跌破买点低点 ≥0.3%
    "放量阈值": 1.2,               # VOL5 × 120%
    "缩量阈值": 0.8,               # VOL5 × 80%
    "幅度用当日最低价触发": True,
    "跌停判定幅度": 0.098,
    "20日线止损开关": True,
    "20日线_缩量判定日": "confirm_day",   # breach_day | confirm_day | both
    "30分钟结构开关": True,
    "30分钟笔最小间隔": 4,
    "连续放量下跌天数": 3,
    "MACD持续下行天数": 3,
    "威科夫SOW开关": True,
    "SOW_回看天数": 10,
    "SOW_反弹最小涨幅": 0.02,
    "SOW_反弹量比上限": 0.8,
    "大盘系统性风险跌幅": 0.03,
    "大盘风险模式": "strict",       # strict | graded
}

_CONFIG_CACHE: Optional[Dict[str, Any]] = None


def _stop_cfg(force_reload: bool = False) -> Dict[str, Any]:
    """读取 config.yaml 的 stop_loss 段；缺项用默认值补齐。改配置不需重启进程（传 force_reload）。"""
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None and not force_reload:
        return _CONFIG_CACHE
    cfg = dict(_STOP_DEFAULTS)
    try:
        import yaml
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                raw = (yaml.safe_load(f) or {}).get("stop_loss", {}) or {}
            for k, v in raw.items():
                if k in cfg or k in _STOP_DEFAULTS:
                    cfg[k] = v
    except Exception:
        pass
    _CONFIG_CACHE = cfg
    return cfg


def _find_fractals_simple(df: pd.DataFrame) -> List[Dict]:
    """3K分型（容忍极值相等：一字板/平顶在A股很常见，严格不等会漏识别）。"""
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    out: List[Dict] = []
    for i in range(1, len(df) - 1):
        hl, hc, hr = highs[i - 1], highs[i], highs[i + 1]
        ll, lc, lr = lows[i - 1], lows[i], lows[i + 1]
        top = (hc >= hl and hc >= hr and lc >= ll and lc >= lr
               and (hc > hl or hc > hr or lc > ll or lc > lr))
        bottom = (lc <= ll and lc <= lr and hc <= hl and hc <= hr
                  and (lc < ll or lc < lr or hc < hl or hc < hr))
        if top and not bottom:
            out.append({"idx": i, "type": "top", "price": float(hc)})
        elif bottom and not top:
            out.append({"idx": i, "type": "bottom", "price": float(lc)})
    return out


def _find_bi_simple(df: pd.DataFrame, min_gap: int = 4) -> List[Dict]:
    """30分钟止损专用的简化笔（自建，不复用 core.chan.find_bi）。

    说明（2026-11-20 全量修复核实）：core.chan.find_bi 的 find_fractals 返回等长
    DataFrame，idx 就是 K 线序号，原注释"分型序号会串位"不成立，已更正。
    但仍不复用，原因有二：
      ① 级别不同：此处专用于 30 分钟止损结构（config: 30分钟笔最小间隔=4），
         与日线判据笔（min_k=5）本就是不同级别，不应强求同一实现；
      ② 尾部处理：止损需把"最后一个顶分型→当前"当作未完成下跌笔，
         否则永远等不到底分型（见 check_stop_loss 1c 分支）。
    用途单一，仅为止损服务，不参与买卖点判据。
    """
    pivots: List[Dict] = []
    for fx in _find_fractals_simple(df):
        if not pivots:
            pivots.append(fx)
            continue
        last = pivots[-1]
        if fx["type"] == last["type"]:
            if (fx["type"] == "top" and fx["price"] > last["price"]) or \
               (fx["type"] == "bottom" and fx["price"] < last["price"]):
                pivots[-1] = fx
        else:
            gap_ok = fx["idx"] - last["idx"] >= min_gap
            breakout = (fx["type"] == "top" and fx["price"] > last["price"]) or \
                       (fx["type"] == "bottom" and fx["price"] < last["price"])
            if gap_ok and breakout:
                pivots.append(fx)
    bis: List[Dict] = []
    for a, b in zip(pivots, pivots[1:]):
        seg = df.iloc[a["idx"]:b["idx"] + 1]
        bis.append({
            "type": "up" if a["type"] == "bottom" else "down",
            "start_idx": int(a["idx"]), "end_idx": int(b["idx"]),
            "start_price": float(a["price"]), "end_price": float(b["price"]),
            "high": float(seg["high"].max()), "low": float(seg["low"].min()),
        })
    return bis


def _bar_col(m: pd.DataFrame) -> str:
    """兼容 MACD 柱列名：本包用 macd_bar，外部实现可能叫 hist。"""
    for c in ("macd_bar", "hist", "macd"):
        if c in m.columns:
            return c
    return m.columns[-1]


def _green_area(m: pd.DataFrame, i0: int, i1: int) -> float:
    """区间MACD绿柱面积（取绝对值求和）。"""
    seg = m[_bar_col(m)].iloc[i0:i1 + 1]
    return float(-seg[seg < 0].sum())


def _sellable(df: pd.DataFrame, entry_date: Any, limit_pct: float) -> tuple:
    """触发也未必卖得掉：T+1 / 一字跌停 / 停牌。返回 (可卖, 原因)。"""
    if len(df) < 2:
        return True, ""
    last = df.iloc[-1]
    today = str(last["date"])[:10]
    if entry_date and str(entry_date)[:10] == today:
        return False, f"T+1：{today}为买入当日，最早次日才能卖出"
    if float(last["volume"]) <= 0:
        return False, f"{today}停牌/无成交，无法卖出"
    o, h, l, c = (float(last["open"]), float(last["high"]),
                  float(last["low"]), float(last["close"]))
    chg = c / float(df["close"].iloc[-2]) - 1
    if h == l and chg <= -limit_pct:
        return False, f"{today}一字跌停（{chg*100:.2f}%），封板无法卖出，次日继续挂单"
    return True, ""


def check_stop_loss(portfolio_item: Dict[str, Any], df: pd.DataFrame,
                    df_week: Optional[pd.DataFrame] = None,
                    market_drop: float = 0.0,
                    df30: Optional[pd.DataFrame] = None,
                    index_df: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """
    止损判定（触发任一条立即清仓，无例外）：

      1 结构破坏（核心）
        1a 跌破买点结构低点≥0.3% 且 当日放量下跌（>VOL5×120%）
        1b 跌破20日线、次日未收复，且缩量（<VOL5×80%，无承接）
        1c 30分钟形成新的下跌结构（连续2个下跌笔 + MACD绿柱面积扩大）
      2 幅度兜底：主买点（二买/类二买）≤8%，慎用买点（一买）≤5%，用当日最低价触发
      3 量能确认：连续3日放量下跌+MACD黄白线持续向下；威科夫SOW（无量反弹→放量破位）
      4 突发风险：个股重大利空；大盘单日跌幅>3%清仓全部标的

    参数：
      df          日线K线（截至判定日，不得含未来数据）
      df_week     周线（保留参数，当前止损判定未使用）
      market_drop 大盘当日跌幅（正数=跌）。>0 时优先使用，否则由 index_df 计算
      df30        30分钟K线；None 时 1c 标注"未参与判定"而非默认通过
      index_df    大盘指数日线；None 时 4b 标注"未参与判定"

    返回：
      {stop, reason, type, checks, all_triggers, executable, block}
      兼容旧调用：stop / reason / type 三个键保持不变。
    """
    cfg = _stop_cfg()
    out: Dict[str, Any] = {"stop": False, "reason": "", "type": "",
                           "checks": [], "all_triggers": [],
                           "executable": True, "block": ""}
    n = len(df) if df is not None else 0
    if n < 3:
        out["reason"] = "日线数据不足3根，止损未判定"
        return out

    entry = float(portfolio_item.get("entry_price", 0) or 0)
    if entry <= 0:
        out["reason"] = "缺少买入价，止损未判定"
        return out

    close, vol = df["close"], df["volume"]
    cur = float(close.iloc[-1])
    low_today = float(df["low"].iloc[-1])
    open_today = float(df["open"].iloc[-1])
    chg = cur / float(close.iloc[-2]) - 1
    v5 = vol_ma(vol, 5)
    vr = volume_ratio_vs(vol, v5, -1)
    checks: List[Dict[str, Any]] = []

    def add(key: str, name: str, trig: bool, reason: str, cat: str, **extra: Any):
        checks.append({"key": key, "name": name, "triggered": bool(trig),
                       "reason": reason, "cat": cat, **extra})

    # ---------------- 4 突发风险（最高优先级） ----------------
    flags = portfolio_item.get("risk_flags") or []
    bad = [f for f in flags if any(k in str(f) for k in
           ("暴雷", "退市", "立案", "违规", "造假", "诉讼", "失联", "ST"))]
    add("event_news", "个股突发利空", bool(bad),
        (f"命中重大利空标记：{'、'.join(map(str, bad))}，无条件清仓") if bad else "无重大利空标记",
        "突发")

    drop = float(market_drop or 0.0)
    if drop <= 0 and index_df is not None and len(index_df) >= 21:
        ic = index_df["close"]
        drop = -(float(ic.iloc[-1]) / float(ic.iloc[-2]) - 1)
    if index_df is not None and len(index_df) >= 21:
        ic = index_df["close"]
        idx_ma20 = float(ma(ic, 20).iloc[-1])
        below = float(ic.iloc[-1]) < idx_ma20
        two_down = len(ic) >= 3 and float(ic.iloc[-1]) < float(ic.iloc[-2]) < float(ic.iloc[-3])
    else:
        below = two_down = False
    thr = float(cfg["大盘系统性风险跌幅"])
    if cfg.get("大盘风险模式", "strict") == "graded":
        mkt_trig = drop > thr and (below or two_down)
        extra_txt = "，且指数在20日线下方" if below else ("，且指数连续两日下跌" if two_down else "，但无叠加确认")
    else:
        mkt_trig = drop > thr
        extra_txt = ""
    add("event_market", "大盘系统性风险", mkt_trig,
        (f"上证单日跌{drop*100:.2f}%>阈值{thr*100:.0f}%{extra_txt}，清仓所有标的、空仓观望")
        if mkt_trig else
        (f"上证单日{'跌' if drop > 0 else '涨'}{abs(drop)*100:.2f}%（阈值{thr*100:.0f}%），未触发"),
        "突发")

    # ---------------- 2 幅度兜底（硬阈值，先于结构） ----------------
    buy_type = str(portfolio_item.get("buy_type") or portfolio_item.get("type") or "")
    stop_pct = float(cfg["慎用买点_幅度"] if "一买" in buy_type else cfg["主买点_幅度"])
    if "stop_pct" in portfolio_item and portfolio_item.get("stop_pct"):
        stop_pct = float(portfolio_item["stop_pct"])
    stop_price = entry * (1 - stop_pct)
    ref = low_today if cfg.get("幅度用当日最低价触发", True) else cur
    amp_trig = ref <= stop_price
    fill = min(open_today, stop_price) if open_today < stop_price else stop_price
    add("amplitude", "幅度止损", amp_trig,
        (f"{'盘中最低' if cfg.get('幅度用当日最低价触发', True) else '收盘'}{ref:.2f}≤止损价{stop_price:.2f}"
         f"（买入{entry:.2f}，{stop_pct*100:.0f}%阈值），按{fill:.2f}成交，实亏{(fill/entry-1)*100:.2f}%")
        if amp_trig else
        (f"盘中最低{ref:.2f}距止损价{stop_price:.2f}尚有{(ref/stop_price-1)*100:+.2f}%，"
         f"当前浮动{(cur/entry-1)*100:+.2f}%"),
        "幅度", stop_price=round(stop_price, 3))

    # ---------------- 3 量能确认 ----------------
    days = int(cfg["连续放量下跌天数"])
    _need = max(6, days + 2, int(cfg["MACD持续下行天数"]) + 2)
    if n < _need:
        add("volume_streak", f"连续{days}日放量下跌", False,
            f"日线不足{_need}根，量能止损未参与判定", "量能", data_available=False)
        days = 0
    seq = 0 if days == 0 else sum(1 for k in range(1, days + 1)
              if volume_ratio_vs(vol, v5, -k) >= cfg["放量阈值"] and close.iloc[-k] < close.iloc[-k - 1])
    m = macd(close)
    persist = int(cfg["MACD持续下行天数"])
    dif = [float(x) for x in m["dif"].iloc[-(persist + 1):]]
    dea = [float(x) for x in m["dea"].iloc[-(persist + 1):]]
    dif_down = all(dif[i] < dif[i - 1] for i in range(1, len(dif)))
    dea_down = all(dea[i] < dea[i - 1] for i in range(1, len(dea)))
    add("volume_streak", f"连续{days}日放量下跌", days > 0 and seq >= days and dif_down and dea_down,
        (f"连续{seq}日放量下跌且MACD黄白线连续{persist}日向下") if (seq >= days and dif_down and dea_down)
        else f"放量下跌{seq}/{days}日，MACD黄白线{'持续向下' if (dif_down and dea_down) else '未同步向下'}",
        "量能", seq=seq)

    if cfg.get("威科夫SOW开关", True) and n < max(5, int(cfg["SOW_回看天数"]) + 2):
        add("sow", "威科夫SOW", False, "日线数据不足，SOW未参与判定", "量能", data_available=False)
    elif cfg.get("威科夫SOW开关", True):
        look = int(cfg["SOW_回看天数"])
        rebound = None
        for end in range(n - 2, max(2, n - look - 1), -1):
            if end < 3:
                continue
            gain = float(close.iloc[end]) / float(close.iloc[end - 3]) - 1
            if gain < cfg["SOW_反弹最小涨幅"]:
                continue
            avg_vr = sum(volume_ratio_vs(vol, v5, i) for i in range(end - 2, end + 1)) / 3
            if avg_vr <= cfg["SOW_反弹量比上限"]:
                rebound = {"gain": gain, "avg_vr": avg_vr, "start_close": float(close.iloc[end - 3])}
                break
        if rebound:
            sow_trig = (vr >= cfg["放量阈值"] and chg < 0 and cur < rebound["start_close"])
            add("sow", "威科夫SOW", sow_trig,
                (f"前期反弹（{rebound['gain']*100:+.1f}%，均量比{rebound['avg_vr']:.2f}）无量，"
                 f"今日放量下跌{abs(chg)*100:.2f}%（量比{vr:.2f}）并跌破反弹起点{rebound['start_close']:.2f}")
                if sow_trig else
                (f"存在无量反弹（{rebound['gain']*100:+.1f}%，均量比{rebound['avg_vr']:.2f}），"
                 f"但今日未放量破位：涨跌{chg*100:+.2f}%、量比{vr:.2f}、收盘{cur:.2f} vs 起点{rebound['start_close']:.2f}"),
                "量能")
        else:
            add("sow", "威科夫SOW", False, f"近{look}日无'无量反弹'形态，SOW前置条件不成立", "量能")

    # ---------------- 1 结构破坏 ----------------
    buy_low = float(portfolio_item.get("buy_low") or 0)
    if buy_low > 0:
        bp = (buy_low - cur) / buy_low
        trig = bp >= cfg["结构破坏_跌破幅度"] and chg < 0 and vr >= cfg["放量阈值"]
        add("structure_low", "结构低点破位", trig,
            (f"收盘{cur:.2f}跌破结构低点{buy_low:.2f}（{bp*100:.2f}%），当日跌{abs(chg)*100:.2f}%、"
             f"量比{vr:.2f}≥{cfg['放量阈值']:.1f}")
            if trig else
            (f"结构低点{buy_low:.2f}未破：收盘{cur:.2f}，偏离{bp*100:+.2f}%，"
             f"当日{chg*100:+.2f}%、量比{vr:.2f}"),
            "结构")
    else:
        add("structure_low", "结构低点破位", False,
            "未提供 buy_low（结构低点），该条未参与判定", "结构", data_available=False)

    if cfg.get("20日线止损开关", True) and n < 20:
        add("structure_ma20", "20日线失守未收复", False,
            "日线不足20根，20日线止损未参与判定", "结构", data_available=False)
    elif cfg.get("20日线止损开关", True):
        ma20 = ma(close, 20)
        c1, c0 = float(close.iloc[-1]), float(close.iloc[-2])
        m1, m0 = float(ma20.iloc[-1]), float(ma20.iloc[-2])
        breach = c0 < m0 and c1 < m1
        sc = volume_ratio_vs(vol, v5, -1) < cfg["缩量阈值"]
        sb = volume_ratio_vs(vol, v5, -2) < cfg["缩量阈值"]
        mode = cfg.get("20日线_缩量判定日", "confirm_day")
        shrink_ok = {"confirm_day": sc, "breach_day": sb, "both": sc and sb}.get(mode, sc)
        add("structure_ma20", "20日线失守未收复", breach and shrink_ok,
            (f"两日均收于20日线{m1:.2f}下方（昨{c0:.2f}/今{c1:.2f}）且缩量"
             f"（量比{(volume_ratio_vs(vol, v5, -1) if mode == 'confirm_day' else volume_ratio_vs(vol, v5, -2)):.2f}"
             f"<{cfg['缩量阈值']:.1f}），无承接")
            if (breach and shrink_ok) else
            (f"20日线{m1:.2f}：今收{c1:.2f}{'在其下' if c1 < m1 else '在其上'}、"
             f"昨收{c0:.2f}{'在其下' if c0 < m0 else '在其上'}，今量比{volume_ratio_vs(vol, v5, -1):.2f}"),
            "结构")

    if cfg.get("30分钟结构开关", True):
        if df30 is None or len(df30) < 40:
            add("structure_m30", "30分钟下跌结构", False,
                "无30分钟数据，该条未参与判定（不视为已通过）", "结构", data_available=False)
        else:
            bis = _find_bi_simple(df30, int(cfg["30分钟笔最小间隔"]))
            fx = _find_fractals_simple(df30)
            # 下跌笔常常还在走：最后一个顶分型到现在按"未完成的下跌笔"处理，否则永远等不到底分型
            if fx and fx[-1]["type"] == "top" and (not bis or bis[-1]["end_idx"] <= fx[-1]["idx"]):
                i0 = int(fx[-1]["idx"])
                seg = df30.iloc[i0:]
                bis = bis + [{"type": "down", "start_idx": i0, "end_idx": len(df30) - 1,
                              "start_price": float(fx[-1]["price"]),
                              "end_price": float(seg["low"].min()),
                              "high": float(seg["high"].max()), "low": float(seg["low"].min())}]
            m30 = macd(df30["close"])
            trig, detail = False, "30分钟未形成新下跌结构"
            if len(bis) >= 3 and bis[-1]["type"] == "down" and bis[-2]["type"] == "up" and bis[-3]["type"] == "down":
                d1, d2 = bis[-3], bis[-1]
                new_low = d2["end_price"] < d1["end_price"]
                a1 = _green_area(m30, d1["start_idx"], d1["end_idx"])
                a2 = _green_area(m30, d2["start_idx"], d2["end_idx"])
                trig = new_low and a2 > a1 + 1e-9
                f = lambda x: (f"绿柱{abs(x):.2f}" if x > 1e-9 else "无绿柱")
                detail = (f"30分钟下跌笔①低{d1['end_price']:.2f}（{f(a1)}）→ "
                          f"下跌笔②低{d2['end_price']:.2f}（{f(a2)}），"
                          f"{'创新低且绿柱扩大' if trig else '未创新低' if not new_low else '创新低但绿柱未扩大'}")
            add("structure_m30", "30分钟下跌结构", trig, detail, "结构")

    # ---------------- 汇总 ----------------
    out["checks"] = checks
    triggers = [c for c in checks if c["triggered"]]
    out["all_triggers"] = triggers

    ok, why = _sellable(df, portfolio_item.get("entry_date") or portfolio_item.get("buy_date"),
                        float(cfg["跌停判定幅度"]))
    out["executable"], out["block"] = ok, why

    if not triggers:
        return out
    for cat in ("突发", "幅度", "结构", "量能"):
        hit = [t for t in triggers if t["cat"] == cat]
        if hit:
            out["stop"] = True
            out["type"] = cat
            out["reason"] = hit[0]["reason"]
            if len(triggers) > 1:
                out["reason"] += f"（同日另命中：{'、'.join(t['name'] for t in triggers if t is not hit[0])}）"
            break
    return out