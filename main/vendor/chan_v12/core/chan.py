"""
缠论引擎 — 结构分析（骨架）
============================
按文档定义实现：分型 → 笔 → 中枢 → 走势 → 背驰 → 买卖点。
级别体系：周线(趋势) / 日线(主操作) / 30分钟(进出场)。

输入：标准K线 DataFrame（date/open/high/low/close/volume/amount）
所有函数均为纯 pandas/numpy 实现。
"""
from typing import Dict, List, Optional, Tuple, Any

import pandas as pd
import numpy as np

from core.indicators import (
    find_fractals, macd, macd_area, macd_bottom_divergence, macd_top_divergence,
)


# ============================================================
# 1. 笔（基于分型的交替序列，间隔≥min_k根K线）
# ============================================================

def find_bi(df: pd.DataFrame, min_k: int = 5) -> List[Dict]:
    """
    找笔：顶底分型交替，间隔至少 min_k 根K线（含首尾）。
    返回笔列表，每笔: {type: up/down, start_idx, end_idx, start_price, end_price,
                      high, low, amplitude_pct, start_date, end_date}
    """
    fd = find_fractals(df)
    if len(fd) < 3:
        return []

    # 提取分型点
    points = []
    for i in range(len(fd)):
        t = fd["fractal_type"].iloc[i]
        if t == "top":
            points.append({"type": "top", "idx": i, "price": float(fd["fractal_high"].iloc[i])})
        elif t == "bottom":
            points.append({"type": "bottom", "idx": i, "price": float(fd["fractal_low"].iloc[i])})

    if len(points) < 2:
        return []

    # 交替合并：相同类型保留更极端者
    merged: List[Dict] = []
    for p in points:
        if merged and merged[-1]["type"] == p["type"]:
            # 同类型：顶取更高，底取更低
            if p["type"] == "top" and p["price"] > merged[-1]["price"]:
                merged[-1] = p
            elif p["type"] == "bottom" and p["price"] < merged[-1]["price"]:
                merged[-1] = p
        else:
            merged.append(p)

    # 构建笔
    bi_list: List[Dict] = []
    prev = None
    for p in merged:
        if prev is None:
            prev = p
            continue
        # 同向分型：只保留更极端者；若 prev 是上一笔终点，同步延长该笔。
        # 否则跳过一个反向分型后 prev 会落后于 merged 序列，导致笔终点与下一笔
        # 起点不连续（2026-12-02：上证报告出现「向上笔 3610→3585」即此因）。
        if p["type"] == prev["type"]:
            more_extreme = (
                (p["type"] == "top" and p["price"] > prev["price"])
                or (p["type"] == "bottom" and p["price"] < prev["price"])
            )
            if not more_extreme:
                continue
            if bi_list and bi_list[-1]["end_idx"] == prev["idx"]:
                bi = bi_list[-1]
                bi["end_idx"] = p["idx"]
                bi["end_price"] = p["price"]
                bi["end_date"] = str(fd["date"].iloc[p["idx"]]) if "date" in fd.columns else p["idx"]
                if bi["type"] == "down":
                    bi["low"] = p["price"]
                    bi["high"] = bi["start_price"]
                else:
                    bi["high"] = p["price"]
                    bi["low"] = bi["start_price"]
                bi["amplitude_pct"] = (abs(bi["high"] - bi["low"]) / bi["low"] * 100
                                       if bi["low"] > 0 else 0)
            prev = p
            continue
        gap = p["idx"] - prev["idx"]
        # 方向校验：向上笔终点必须高于起点，向下笔终点必须低于起点。
        # 仅靠「分型类型相反」建笔会把「低于前低的顶」当成向上笔终点。
        direction_ok = (p["price"] > prev["price"] if prev["type"] == "bottom"
                        else p["price"] < prev["price"])
        if not direction_ok or gap < min_k:
            # 反向分型未走出有效空间/间隔不足：不成立笔，保留 prev；
            # 后续更极端的同向分型会替换 prev 并延长上一笔。
            continue
        bi = {
            "type": "up" if prev["type"] == "bottom" else "down",
            "start_idx": prev["idx"],
            "end_idx": p["idx"],
            "start_price": prev["price"],
            "end_price": p["price"],
            "start_date": str(fd["date"].iloc[prev["idx"]]) if "date" in fd.columns else prev["idx"],
            "end_date": str(fd["date"].iloc[p["idx"]]) if "date" in fd.columns else p["idx"],
        }
        if bi["type"] == "up":
            bi["high"] = p["price"]
            bi["low"] = prev["price"]
        else:
            bi["high"] = prev["price"]
            bi["low"] = p["price"]
        bi["amplitude_pct"] = abs(bi["high"] - bi["low"]) / bi["low"] * 100 if bi["low"] > 0 else 0
        bi_list.append(bi)
        prev = p
    return bi_list


# ============================================================
# 2. 中枢（至少3笔重叠，ZG>ZD）
# ============================================================

def find_zhongshu(bi_list: List[Dict], min_bi: int = 3) -> List[Dict]:
    """
    中枢：至少三段次级别走势重叠。
    ZG = 高点中的最低值，ZD = 低点中的最高值，ZG > ZD 成立。
    返回中枢列表: {zg, zd, center, start_idx, end_idx, high, low}
    """
    zs_list: List[Dict] = []
    if len(bi_list) < min_bi:
        return zs_list

    i = 0
    while i <= len(bi_list) - min_bi:
        three = bi_list[i:i + min_bi]
        highs = [b["high"] for b in three]
        lows = [b["low"] for b in three]
        zg = min(highs)
        zd = max(lows)
        if zg > zd:
            zs = {
                "zg": zg,
                "zd": zd,
                "center": (zg + zd) / 2,
                "start_idx": three[0]["start_idx"],
                "end_idx": three[-1]["end_idx"],
                "start_date": three[0]["start_date"],
                "end_date": three[-1]["end_date"],
                "high": max(highs),
                "low": min(lows),
            }
            zs_list.append(zs)
            i += min_bi  # 跳过已消费的三笔
        else:
            i += 1
    return zs_list


# ============================================================
# 3. 背驰判断
# ============================================================

def check_divergence(df: pd.DataFrame, m: pd.DataFrame, lookback: int = 80) -> Dict[str, bool]:
    """
    综合背离检测：
      bottom: 价格创新低 + MACD绿柱面积缩小（或DIF不创新低）
      top:    价格创新高 + MACD红柱面积缩小（或DIF不创新高）
    """
    return {
        "bottom": macd_bottom_divergence(df["close"], m, lookback),
        "top": macd_top_divergence(df["close"], m, lookback),
    }


def bi_area_compare(df: pd.DataFrame, m: pd.DataFrame, bi_list: List[Dict]) -> Dict[str, bool]:
    """
    笔级别背驰比较：最近两笔同向笔的MACD柱面积比较。
    下跌笔：第二笔绿柱面积 < 第一笔绿柱面积 → 下跌背驰
    上涨笔：第二笔红柱面积 < 第一笔红柱面积 → 上涨背驰
    """
    result = {"down_back": False, "up_back": False}
    if len(bi_list) < 2:
        return result

    last, prev = bi_list[-1], bi_list[-2]
    if last["type"] == "down" and prev["type"] == "down":
        a2 = macd_area(m, prev["start_idx"], prev["end_idx"])["green_area"]
        a1 = macd_area(m, last["start_idx"], last["end_idx"])["green_area"]
        if a2 > 0 and a1 < a2 * 0.90:
            result["down_back"] = True
    elif last["type"] == "up" and prev["type"] == "up":
        a2 = macd_area(m, prev["start_idx"], prev["end_idx"])["red_area"]
        a1 = macd_area(m, last["start_idx"], last["end_idx"])["red_area"]
        if a2 > 0 and a1 < a2 * 0.90:
            result["up_back"] = True
    return result


# ============================================================
# 4. 买卖点分类（文档定义）
# ============================================================

def classify_buy_points(
    df: pd.DataFrame, bi_list: List[Dict], zs_list: List[Dict], m: pd.DataFrame, div: Dict[str, bool]
) -> Dict[str, Any]:
    """
    按文档定义分类买点：
      buy_1:  一买 —— 长期下跌 + 日线MACD底背离 + 底分型（慎用）
      buy_2:  二买 —— 一买确认后回调不破一买低点 + 底分型（主买点）
      buy_2class: 类二买 —— 上涨中枢回踩不破ZG + 底分型（辅助）
      sell_1: 一卖 —— 日线上涨背驰 + 顶分型
      sell_2: 二卖 —— 一卖后反弹不破前高 + 顶分型
    """
    out = {
        "buy_1": None, "buy_2": None, "buy_2class": None, "buy_3": None,
        "sell_1": None, "sell_2": None,
        "latest_fractal": "",
        "chan_status": "",
    }

    if len(df) < 20:
        out["chan_status"] = "数据不足"
        return out

    fd = find_fractals(df)
    last_fx = {"type": "", "idx": -1, "price": 0.0}
    for i in range(len(fd) - 1, -1, -1):
        t = fd["fractal_type"].iloc[i]
        if t in ("top", "bottom"):
            last_fx = {"type": t, "idx": i, "price": float(fd["fractal_high"].iloc[i]) if t == "top" else float(fd["fractal_low"].iloc[i])}
            break
    out["latest_fractal"] = last_fx["type"]
    out["latest_fractal_idx"] = last_fx["idx"]

    close = df["close"]
    latest = float(close.iloc[-1])

    # ---------- 一卖：日线上涨背驰 + 顶分型 ----------
    if div.get("top") and last_fx["type"] == "top":
        out["sell_1"] = {
            "detected": True, "price": latest,
            "reason": "日线上涨背驰 + 顶分型确认",
            "action": "清仓",
        }
    # ---------- 二卖：反弹不破前高 + 顶分型 ----------
    if len(bi_list) >= 2:
        b2, b1 = bi_list[-1], bi_list[-2]
        if b2["type"] == "up" and b1["type"] == "down" and b2["high"] <= b1["high"] * 1.0:
            if last_fx["type"] == "top":
                out["sell_2"] = {
                    "detected": True, "price": latest,
                    "reason": "反弹不破前高 + 顶分型（二卖）",
                    "action": "清仓",
                }

    # ---------- 一买：长期下跌 + 底背离 + 底分型 ----------
    if len(bi_list) >= 2:
        last_bi = bi_list[-1]
        if last_bi["type"] == "down" and div.get("bottom") and last_fx["type"] == "bottom":
            out["buy_1"] = {
                "detected": True,
                "low": last_bi["low"],
                "low_idx": last_bi["end_idx"],
                "price": latest,
                "reason": "下跌笔背驰/底背离 + 底分型",
            }

    # ---------- 二买：一买后回调不破一买低点 + 底分型 ----------
    if out["buy_1"] is not None and len(bi_list) >= 2:
        b1 = out["buy_1"]
        for bi in reversed(bi_list):
            if bi["type"] == "down" and bi["end_idx"] > b1["low_idx"]:
                # 回调笔低点 > 一买低点（差距≥0.5%）
                gap_pct = (bi["low"] - b1["low"]) / b1["low"]
                if gap_pct >= 0.005 and last_fx["type"] == "bottom" and last_fx["idx"] >= bi["end_idx"]:
                    out["buy_2"] = {
                        "detected": True,
                        "low": bi["low"],
                        "low_idx": bi["end_idx"],
                        "price": latest,
                        "gap_pct": gap_pct,
                        "reason": "一买后回调不破前低 + 底分型（二买）",
                    }
                break

    # ---------- 类二买：上涨中枢回踩不破ZG + 底分型 ----------
    if zs_list and len(bi_list) >= 2:
        last_zs = zs_list[-1]
        last_bi = bi_list[-1]
        # 突破中枢后回踩：最后一笔为下跌笔，低点 > ZG（差距≥0.3%）
        if last_bi["type"] == "down" and last_bi["low"] > last_zs["zg"] * 1.003:
            if last_fx["type"] == "bottom" and last_fx["idx"] >= last_bi["end_idx"] - 1:
                out["buy_2class"] = {
                    "detected": True,
                    "low": last_bi["low"],
                    "zg": last_zs["zg"],
                    "price": latest,
                    "reason": "上涨中枢回踩不破ZG + 底分型（类二买）",
                }

    # ---------- 三买：突破中枢后回踩不破ZG（30分钟级别确认用） ----------
    if zs_list and len(bi_list) >= 2:
        last_zs = zs_list[-1]
        last_bi = bi_list[-1]
        if last_bi["type"] == "up" and last_bi["high"] > last_zs["zg"] and last_bi["low"] > last_zs["zg"]:
            out["buy_3"] = {"detected": True, "zg": last_zs["zg"], "reason": "突破中枢回踩不破ZG"}

    # 综合状态
    if out["buy_2"]:
        out["chan_status"] = "日线二买"
    elif out["buy_2class"]:
        out["chan_status"] = "日线类二买"
    elif out["buy_1"]:
        out["chan_status"] = "日线一买(需威科夫验证)"
    elif out["sell_1"]:
        out["chan_status"] = "日线一卖"
    elif out["sell_2"]:
        out["chan_status"] = "日线二卖"
    else:
        out["chan_status"] = "震荡/无明确买卖点"

    return out


# ============================================================
# 5. 周线趋势判断（大级别过滤）
# ============================================================

def week_trend(df_week: pd.DataFrame) -> Dict[str, Any]:
    """
    周线趋势判断（文档三选股条件）：
      1. 周线K线站稳5周均线，且5周均线向上
      2. 周线MACD黄白线在0轴上方，或从0轴下方上穿0轴
      3. 周线未出现顶分型，且未处于连续3根周线下跌状态
    """
    from core.indicators import ma, ma_slope_up, last_fractal

    out = {
        "trend_up": False,
        "above_week_ma5": False,
        "week_ma5_up": False,
        "macd_above_zero": False,
        "macd_cross_up": False,
        "has_top_fractal": False,
        "down_3_weeks": False,
        "detail": "",
    }
    if df_week is None or len(df_week) < 10:
        out["detail"] = "周线数据不足"
        return out

    close = df_week["close"]
    ma5 = ma(close, 5)
    cur_close = float(close.iloc[-1])
    cur_ma5 = float(ma5.iloc[-1])

    out["above_week_ma5"] = cur_close > cur_ma5
    out["week_ma5_up"] = ma_slope_up(close, 5, lookback=3)

    m = macd(close)
    out["macd_above_zero"] = float(m["dif"].iloc[-1]) > 0 and float(m["dea"].iloc[-1]) > 0
    if len(m) >= 2:
        out["macd_cross_up"] = bool(m["dif"].iloc[-2] <= m["dea"].iloc[-2] and m["dif"].iloc[-1] > m["dea"].iloc[-1])

    lf = last_fractal(df_week)
    out["has_top_fractal"] = lf["type"] == "top"

    # 连续3根周线下跌
    if len(close) >= 4:
        out["down_3_weeks"] = bool(
            close.iloc[-1] < close.iloc[-2] < close.iloc[-3] < close.iloc[-4]
        )

    out["trend_up"] = (
        out["above_week_ma5"]
        and out["week_ma5_up"]
        and (out["macd_above_zero"] or out["macd_cross_up"])
        and not out["has_top_fractal"]
        and not out["down_3_weeks"]
    )
    out["detail"] = (
        f"周线收{cur_close:.2f} vs 5周均线{cur_ma5:.2f}；"
        f"MA5{'↑' if out['week_ma5_up'] else '↓'}；"
        f"MACD{'0轴上' if out['macd_above_zero'] else '0轴下'}{'金叉' if out['macd_cross_up'] else ''}；"
        f"顶分型{'有' if out['has_top_fractal'] else '无'}；连跌3周{'是' if out['down_3_weeks'] else '否'}"
    )
    return out


# ============================================================
# 6. 30分钟级别精确定位
# ============================================================

def min30_entry_check(df_30m: pd.DataFrame) -> Dict[str, Any]:
    """
    30分钟级别买入确认（文档：仅用于精准确认买点）：
      30分钟MACD金叉 + 底分型形成 → 入场信号
    """
    from core.indicators import last_fractal, macd_golden_cross

    out = {"entry_ok": False, "detail": ""}
    if df_30m is None or len(df_30m) < 30:
        out["detail"] = "30分钟数据不足"
        return out

    m = macd(df_30m["close"])
    lf = last_fractal(df_30m)
    gc = macd_golden_cross(m)
    has_bottom = lf["type"] == "bottom"

    out["macd_golden_cross"] = gc
    out["bottom_fractal"] = has_bottom
    out["entry_ok"] = gc and has_bottom
    out["detail"] = f"30分MACD{'金叉' if gc else '未金叉'}；底分型{'有' if has_bottom else '无'}"
    return out


def min30_state_check(df_30m: pd.DataFrame) -> Dict[str, Any]:
    """30分钟级别买入确认（**状态**口径，2026-12-04 新增，平台专用）。

    与 ``min30_entry_check`` 的唯一区别：金叉判的是**状态**而不是**当根事件**。

      * ``min30_entry_check``：``dif[-1] > dea[-1] and dif[-2] <= dea[-2]``
        —— 金叉必须**恰好发生在最后一根**（事件定义），所以只认 14:30 那根时
        命中率仅约 1.8%（金叉落点平均 1/15 撞上指定根）。
      * 本函数：``dif[-1] > dea[-1]`` —— 只要最后一根**仍处于金叉状态**
        （未死叉），底分型为底即算成立（状态定义），全市场命中率约 26.7%。

    只改「金叉」的语义，底分型仍是 ``last_fractal(df)["type"] == "bottom"``；
    数据不足 30 根同样 fail-closed。**不改 ``min30_entry_check``**，保证与来源
    项目 ``chan-woolfolk-quant_v1.2`` 的判据逐字一致。
    """
    from core.indicators import last_fractal, macd

    out = {"entry_ok": False, "detail": ""}
    if df_30m is None or len(df_30m) < 30:
        out["detail"] = "30分钟数据不足"
        return out

    m = macd(df_30m["close"])
    lf = last_fractal(df_30m)
    dif_last = float(m["dif"].iloc[-1])
    dea_last = float(m["dea"].iloc[-1])
    dif_prev = float(m["dif"].iloc[-2])
    dea_prev = float(m["dea"].iloc[-2])
    golden_state = dif_last > dea_last
    just_crossed = golden_state and dif_prev <= dea_prev
    has_bottom = lf["type"] == "bottom"

    out["macd_golden_cross"] = bool(golden_state)
    out["golden_state"] = bool(golden_state)
    out["just_crossed"] = bool(just_crossed)
    out["bottom_fractal"] = bool(has_bottom)
    out["entry_ok"] = bool(golden_state and has_bottom)
    out["detail"] = (f"30分MACD{'多头（金叉状态）' if golden_state else '空头（未金叉）'}"
                     f"{'·当根金叉' if just_crossed else ''}；"
                     f"底分型{'有' if has_bottom else '无'}")
    return out


# ============================================================
# 7. 月线趋势判断（V1.0手册：选股初筛参考）
# ============================================================

def month_trend(df_month: pd.DataFrame) -> Dict[str, Any]:
    """
    月线一笔向上判断（V1.0手册第一步参考）：
      1. 月线最新一笔为向上笔
      2. 月线MACD无顶背离
    仅作选股初筛参考，不替代工具周线趋势主判断。
    """
    from core.indicators import last_fractal, macd, macd_top_divergence

    out = {"trend_up": False, "detail": ""}
    if df_month is None or len(df_month) < 8:
        out["detail"] = "月线数据不足（需≥8根）"
        return out

    bi = find_bi(df_month, min_k=3)  # 月线间隔放宽到3根
    if bi:
        last = bi[-1]
        out["last_bi_type"] = last["type"]
        out["last_bi_amp"] = round(last.get("amplitude_pct", 0), 1)
    else:
        out["last_bi_type"] = ""

    m = macd(df_month["close"])
    top_div = macd_top_divergence(df_month["close"], m, lookback=24)
    out["macd_top_div"] = top_div

    if bi and bi[-1]["type"] == "up" and not top_div:
        out["trend_up"] = True
        out["detail"] = f"月线最新笔为向上（幅度{out['last_bi_amp']:.1f}%），MACD无顶背离"
    else:
        why = []
        if not bi or bi[-1]["type"] != "up":
            why.append("月线最新笔非向上")
        if top_div:
            why.append("月线MACD顶背离")
        out["detail"] = "月线未确认向上：" + "；".join(why)
    return out


# ============================================================
# 8. 60分钟验证（V1.0手册：精细验证参考）
# ============================================================

def min60_verify(df_60m: pd.DataFrame) -> Dict[str, Any]:
    """
    60分钟验证（V1.0手册：验证级别辅助确认）：
      60分钟MACD金叉 + 底分型 → 确认信号
    无60分钟数据时降级：返回结构验证提示（不阻断主流程）。
    """
    from core.indicators import last_fractal, macd_golden_cross

    out = {"verify_ok": False, "detail": "", "degraded": False}
    if df_60m is None or len(df_60m) < 30:
        out["degraded"] = True
        out["detail"] = "无60分钟数据，降级跳过（以30分钟确认替代）"
        return out

    m = macd(df_60m["close"])
    lf = last_fractal(df_60m)
    gc = macd_golden_cross(m)
    has_bottom = lf["type"] == "bottom"

    out["macd_golden_cross"] = gc
    out["bottom_fractal"] = has_bottom
    out["verify_ok"] = gc and has_bottom
    out["detail"] = f"60分MACD{'金叉' if gc else '未金叉'}；底分型{'有' if has_bottom else '无'}"
    return out

