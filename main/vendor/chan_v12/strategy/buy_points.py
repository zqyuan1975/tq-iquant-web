"""
买入信号策略（文档四）— 量化共振，唯一入场时机
================================================
三类买点，优先级：二买(LPS) ＞ 类二买(SOS) ＞ 一买(Spring，慎用)。
共振原则：缠论买点 + 威科夫量能验证，全部满足才入场。
"""
from typing import Dict, List, Any, Optional
import os

import pandas as pd
import numpy as np

from core.indicators import (
    ma, macd, macd_area, volume_state, volume_ratio_vs, vol_ma,
    n_day_return, macd_bottom_divergence, macd_top_divergence,
)
from core.chan import find_bi, find_zhongshu, classify_buy_points, min30_entry_check
from core.wyckoff import (
    lps_signal, sos_signal, spring_signal, st_signal, effort_result,
    SHRINK_LIGHT, EXPAND_LIGHT, EXPAND_HEAVY,
)
from strategy.discipline_config import D  # v1.2 单一权威源（仓位/止损夹取）

# ============================================================
# 仓位参数：统一读 config.yaml（v1.1，2026-11-20）
# 原为硬编码 0.18/0.18/0.10，与实盘纪律 v1.1 冲突，现改为配置驱动
# ============================================================
def _load_buy_cfg() -> Dict[str, Any]:
    try:
        import yaml
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        with open(p, encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("buy") or {}
    except Exception:
        return {}


_BUY_CFG = _load_buy_cfg()


def _pos_of(key: str, default: float) -> float:
    """取 buy.<key>.仓位 的区间上沿；缺失则用默认值"""
    try:
        v = _BUY_CFG[key]["仓位"]
        return float(v[1]) if isinstance(v, list) and v else float(v)
    except Exception:
        return default


POS_MAIN = _pos_of("主买点", 0.05)        # 二买 + LPS
POS_AUX = _pos_of("辅助买点", 0.04)       # 类二买 + SOS
try:
    POS_CAUTION = float(_BUY_CFG["慎用买点"]["仓位上限"])  # 一买 + Spring
except Exception:
    POS_CAUTION = 0.03


# ============================================================
# 止损夹取（v1.2，2026-11-20）
# d = clamp(近端结构位距离, 1.5×ATR, 档位上限)
#   下限 1.5ATR：防止止损被日常噪音打掉（600406 教训：0.27ATR 被贴打）
#   上限 按 ATR 分档：①≤5.3% ②≤8% ③≤12%
# ============================================================
def _atr14(df: pd.DataFrame) -> float:
    """与 discipline_config 共用同一 ATR14 算法（此处保留供其他模块 import）。"""
    try:
        h, l, pc = df["high"], df["low"], df["close"].shift(1)
        tr = pd.concat([(h - l).abs(), (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
        v = float(tr.tail(14).mean())
        return v if v == v else 0.0  # NaN 保护
    except Exception:
        return 0.0


def _clip_stop(cur: float, struct_stop: float, atr: float) -> float:
    """委托 discipline_config.D —— 与风控/回测/报告共用同一夹取口径，禁止本地重算。"""
    return D.clip_stop(cur, struct_stop, atr)


# ============================================================
# 1. 主买点：缠论日线二买 + 威科夫LPS（胜率≥70%）
# ============================================================

def check_buy_2nd_lps(df: pd.DataFrame) -> Dict[str, Any]:
    """
    主买点（文档四(一)）：二买 + LPS
    缠论条件：
      - 日线已出现一买（下跌背驰+底分型），一买后反弹≥10%
      - 回调笔幅度≤5%，回调低点>一买低点（差距≥0.5%）
      - 回调末端出现日线底分型，底分型收盘价>20日线
      - 日线MACD绿柱面积<一买前下跌段绿柱面积（底背离）
    威科夫验证：
      - 回调期间每日缩量（<VOL5×80%），最后1根回调K线重度缩量（<VOL5×60%）
      - 企稳当日轻度放量（>VOL5×120%），量比≥1.2
      - 未跌破前期震荡区间下沿、未跌破20日线
    """
    out = {"detected": False, "type": "二买+LPS", "reasons": [], "missing": []}
    n = len(df)
    if n < 60:
        out["missing"].append("日线数据不足60日")
        return out

    close = df["close"]
    ma20 = ma(close, 20)
    cur = float(close.iloc[-1])
    cur_ma20 = float(ma20.iloc[-1])

    bi_list = find_bi(df)
    if len(bi_list) < 3:
        out["missing"].append("笔结构不足（需≥3笔）")
        return out

    # 缠论买卖点分类
    m = macd(close)
    div = {"bottom": macd_bottom_divergence(close, m), "top": macd_top_divergence(close, m)}
    bp = classify_buy_points(df, bi_list, find_zhongshu(bi_list), m, div)

    # 一买已出现（历史结构）→ 需要找到最近的一买低点
    # 简化：最近一笔为下跌回调笔，其低点>更早下跌笔低点
    down_bis = [b for b in bi_list if b["type"] == "down"]
    if len(down_bis) < 2:
        out["missing"].append("无两段下跌笔（无法确认一买结构）")
        return out

    b1 = down_bis[-2]  # 一买所在下跌笔
    b2 = down_bis[-1]  # 回调笔

    # 一买后反弹幅度≥10%（b2低点 vs b1低点反弹至b2前高点）
    rebound = (b2["low"] - b1["low"]) / b1["low"] if b1["low"] > 0 else 0
    if rebound < 0.10:
        out["missing"].append(f"一买后反弹{rebound*100:.1f}%<10%")

    # 回调笔幅度≤5%
    retrace = b2["amplitude_pct"]
    if retrace > 5.0:
        out["missing"].append(f"回调笔幅度{retrace:.1f}%>5%")

    # 回调低点>一买低点（差距≥0.5%）
    gap = (b2["low"] - b1["low"]) / b1["low"] if b1["low"] > 0 else 0
    if gap < 0.005:
        out["missing"].append(f"回调低点{ b2['low']:.2f}未高于一买低点{b1['low']:.2f}（差{gap*100:.1f}%）")

    # 底分型收盘>20日线
    if cur < cur_ma20:
        out["missing"].append(f"收盘{cur:.2f}<20日线{cur_ma20:.2f}")

    # MACD底背离
    if not div["bottom"]:
        out["missing"].append("日线MACD无底背离")

    # ---- 威科夫验证 ----
    vol = df["volume"]
    v5 = vol_ma(vol, 5)

    # 回调期间缩量（b2段内）
    shrink_days = 0
    for i in range(b2["start_idx"] + 1, min(b2["end_idx"] + 2, n)):
        st = volume_state(vol, v5, i)
        if st in ("轻度缩量", "重度缩量"):
            shrink_days += 1
    seg_len = max(1, b2["end_idx"] - b2["start_idx"])
    if shrink_days < max(2, int(seg_len * 0.6)):
        out["missing"].append(f"回调期缩量天数不足({shrink_days}/{seg_len})")

    # 最后1根回调K线重度缩量（用今日状态近似）
    today_state = volume_state(vol, v5, -1)
    if today_state not in ("重度缩量",):
        # 企稳日可放量，因此这步用"回调末段"评估
        out["reasons"].append(f"今日量能{today_state}（企稳日允许放量）")

    # 企稳当日放量 + 量比≥1.2
    vr = volume_ratio_vs(vol, v5, -1)
    chg_today = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0
    if vr >= EXPAND_LIGHT and chg_today > 0:
        out["reasons"].append(f"企稳放量：量比{vr:.2f}，涨幅{chg_today*100:.1f}%")
    else:
        out["missing"].append(f"企稳未放量（量比{vr:.2f}）")

    # LPS确认
    lps = lps_signal(df)
    if lps["detected"]:
        out["reasons"].append(lps["detail"])

    # 判定
    core_ok = len([x for x in out["missing"] if "反弹" not in x and "企稳" not in x]) == 0
    if bp.get("buy_2") or (len(out["missing"]) <= 1):
        if lps["detected"] or (vr >= EXPAND_LIGHT and chg_today > 0):
            out["detected"] = True
            _atr = _atr14(df)
            _sl = _clip_stop(cur, b2["low"] * 0.995, _atr)
            out["stop_loss"] = _sl
            out["initial_stop"] = _sl          # 持仓端止盈 R 计算的唯一来源
            out["entry_price"] = cur
            out["atr"] = round(_atr, 4)
            out["atr_pct"] = round(_atr / cur, 4) if cur else 0
            out["stop_cap"] = D.stop_cap(out["atr_pct"])
            # 仓位 = min(买点类型上限, 0.6%÷止损幅度反推) —— 四级档位由 D 统一判定
            out["position_pct"] = min(POS_MAIN, D.position_by_tier(out["atr_pct"]))
            out["reasons"].append(f"二买结构确认：一买低点{b1['low']:.2f}，回调低点{b2['low']:.2f}")

    out["latest_fractal"] = bp.get("latest_fractal", "")
    return out


# ============================================================
# 2. 辅助买点：缠论日线类二买 + 威科夫SOS（胜率≥65%）
# ============================================================

def check_buy_2ndclass_sos(df: pd.DataFrame) -> Dict[str, Any]:
    """
    辅助买点（文档四(二)）：类二买 + SOS
    缠论条件：
      - 日线已形成上涨中枢（≥3笔，中枢区间振幅≤15%）
      - 回踩笔不进入中枢（回踩低点>中枢上沿，差距≥0.3%）
      - 回踩末端出现底分型，收盘价>中枢上沿
    威科夫验证：
      - 之前突破中枢上沿时重度放量（>VOL5×150%），突破后站稳≥3日
      - 回踩期间持续缩量（<VOL5×70%）
      - 企稳当日放量（>VOL5×120%），阳线涨幅≥1.5%
    """
    out = {"detected": False, "type": "类二买+SOS", "reasons": [], "missing": []}
    n = len(df)
    if n < 60:
        out["missing"].append("数据不足")
        return out

    close = df["close"]
    cur = float(close.iloc[-1])

    bi_list = find_bi(df)
    zs_list = find_zhongshu(bi_list)
    if not zs_list:
        out["missing"].append("无中枢结构")
        return out

    last_zs = zs_list[-1]
    zg = last_zs["zg"]

    # 中枢振幅≤15%
    zs_amp = (last_zs["high"] - last_zs["low"]) / last_zs["low"] * 100 if last_zs["low"] > 0 else 0
    if zs_amp > 15:
        out["missing"].append(f"中枢振幅{zs_amp:.1f}%>15%")

    # 回踩笔低点>中枢上沿（差距≥0.3%）
    if bi_list:
        last_bi = bi_list[-1]
        if last_bi["type"] == "down":
            gap = (last_bi["low"] - zg) / zg if zg > 0 else 0
            if gap < 0.003:
                out["missing"].append(f"回踩低点{last_bi['low']:.2f}未高于中枢上沿{zg:.2f}（差{gap*100:.2f}%）")
            else:
                out["reasons"].append(f"回踩不破中枢上沿：低点{last_bi['low']:.2f} vs ZG{zg:.2f}")
        else:
            out["missing"].append("当前非回踩笔")

    # 收盘>中枢上沿
    if cur < zg:
        out["missing"].append(f"收盘{cur:.2f}<中枢上沿{zg:.2f}")

    # 威科夫：SOS信号（突破放量）历史检测 + 今日企稳
    sos = sos_signal(df)
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    vr = volume_ratio_vs(vol, v5, -1)
    chg = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0

    if sos["detected"]:
        out["reasons"].append(sos["detail"])

    # 回踩期间缩量（简化：今日缩量或近3日）
    recent_shrink = sum(1 for i in range(-3, 0) if volume_ratio_vs(vol, v5, i) < 0.70)
    if recent_shrink >= 2:
        out["reasons"].append(f"回踩近3日{recent_shrink}日缩量(<70%)")

    # 企稳放量+阳线≥1.5%
    if vr >= EXPAND_LIGHT and chg >= 0.015:
        out["reasons"].append(f"企稳放量阳线：量比{vr:.2f}，涨幅{chg*100:.1f}%")
    else:
        out["missing"].append(f"未企稳放量（量比{vr:.2f}，涨幅{chg*100:.1f}%）")

    # 判定
    if len(out["missing"]) <= 1 and out["reasons"]:
        out["detected"] = True
        _atr = _atr14(df)
        _sl = _clip_stop(cur, zg * 0.99, _atr)
        out["stop_loss"] = _sl
        out["initial_stop"] = _sl
        out["entry_price"] = cur
        out["atr"] = round(_atr, 4)
        out["atr_pct"] = round(_atr / cur, 4) if cur else 0
        out["stop_cap"] = D.stop_cap(out["atr_pct"])
        out["position_pct"] = min(POS_AUX, D.position_by_tier(out["atr_pct"]))
    return out


# ============================================================
# 3. 慎用买点：缠论日线一买 + 威科夫Spring（胜率≥60%）
# ============================================================

def check_buy_1st_spring(df: pd.DataFrame, df_week: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """
    慎用买点（文档四(三)）：一买 + Spring
    缠论条件：
      - 日线长期下跌趋势（连续6根以上下跌，跌幅≥20%）
      - 日线MACD底背离（价格创新低，绿柱面积缩小，黄白线不创新低）
      - 下跌末端出现底分型，收盘价>20日线
    威科夫验证：
      - 最后一跌缩量阴跌（每日<VOL5×80%），或急跌放量后快速收回（Spring）
      - 止涨阳线温和放量（>VOL5×120%），量比≥1.3
      - 周线MACD底背离
    """
    out = {"detected": False, "type": "一买+Spring", "reasons": [], "missing": []}
    n = len(df)
    if n < 60:
        out["missing"].append("数据不足")
        return out

    close = df["close"]
    ma20 = ma(close, 20)
    cur = float(close.iloc[-1])
    cur_ma20 = float(ma20.iloc[-1])

    # 长期下跌：近6根下跌，累计跌幅≥20%
    if n >= 7:
        drop = (float(close.iloc[-7]) - cur) / float(close.iloc[-7])
        down_streak = sum(1 for i in range(-6, 0) if float(close.iloc[i]) < float(close.iloc[i - 1]))
        if down_streak >= 5 and drop >= 0.20:
            out["reasons"].append(f"长期下跌确认：跌幅{drop*100:.1f}%")
        else:
            out["missing"].append(f"非长期下跌（跌幅{drop*100:.1f}%，连跌{down_streak}日）")

    # 日线MACD底背离
    m = macd(close)
    if macd_bottom_divergence(close, m):
        out["reasons"].append("日线MACD底背离")
    else:
        out["missing"].append("日线MACD无底背离")

    # 底分型+收盘>20日线
    if cur > cur_ma20:
        out["reasons"].append(f"收盘{cur:.2f}>20日线{cur_ma20:.2f}")
    else:
        out["missing"].append(f"收盘{cur:.2f}<20日线{cur_ma20:.2f}")

    # 威科夫：Spring
    spring = spring_signal(df)
    if spring["detected"]:
        out["reasons"].append(spring["detail"])
    else:
        out["missing"].append("无Spring信号")

    # 止涨阳线温和放量 + 量比≥1.3
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    vr = volume_ratio_vs(vol, v5, -1)
    chg = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0
    if vr >= EXPAND_LIGHT and chg > 0:
        out["reasons"].append(f"止涨阳线：量比{vr:.2f}，涨幅{chg*100:.1f}%")

    # 周线MACD底背离
    if df_week is not None and len(df_week) >= 30:
        mw = macd(df_week["close"])
        if macd_bottom_divergence(df_week["close"], mw):
            out["reasons"].append("周线MACD底背离")
        else:
            out["missing"].append("周线MACD无底背离")
    else:
        out["missing"].append("无周线数据")

    # 判定：缺项≤1且Spring成立
    if len(out["missing"]) <= 1 and spring["detected"]:
        out["detected"] = True
        _atr = _atr14(df)
        _sl = _clip_stop(cur, cur * 0.95, _atr)
        out["stop_loss"] = _sl
        out["initial_stop"] = _sl
        out["entry_price"] = cur
        out["atr"] = round(_atr, 4)
        out["atr_pct"] = round(_atr / cur, 4) if cur else 0
        out["stop_cap"] = D.stop_cap(out["atr_pct"])
        out["position_pct"] = min(POS_CAUTION, D.position_by_tier(out["atr_pct"]))
    return out


# ============================================================
# 4. 汇总
# ============================================================

def analyze_buy_signals(df: pd.DataFrame, df_week: Optional[pd.DataFrame] = None,
                        df_30m: Optional[pd.DataFrame] = None,
                        entry_gates: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    """综合三类买点检测（含 2026-12-02 文档缺口：周线↑ / 0.8亿 / 结构目标位+1.5R）。

    买点成立只是「结构候选」；还必须同时满足：
      - 周线↑（入场必要条件，数据不足即拒）
      - 当日成交额 >0.8 亿（入场校验，不替代池筛 30亿×k）
      - 第一目标取结构位且 ≥1.5R（③档 ≥2.0R）；第二目标取更高结构位，
        达不到 2.5R 时不阻断建仓（只不做第二批减仓，余仓走移动止盈）
    任一不满足 → ``recommendation.action`` 改为「观望」并在 reason 写明缺口。

    ``entry_gates``（2026-12-02 口径档位）：``{"week": bool, "amount": bool,
    "targets": bool}``。传 None = 三道全开（历史行为不变）；显式 false 的闸
    **只留痕不拦截**——目标位/R 倍数照常计算写入 recommendation，供页面与
    命令单快照留档。
    """
    signals = {
        "buy_2nd_lps": check_buy_2nd_lps(df),
        "buy_2ndclass_sos": check_buy_2ndclass_sos(df),
        "buy_1st_spring": check_buy_1st_spring(df, df_week),
    }
    entry_30m = min30_entry_check(df_30m) if df_30m is not None and len(df_30m) else {"entry_ok": False, "detail": "无30分钟数据"}

    detected = [s for s in signals.values() if s.get("detected")]
    rec = _pick_best(detected)
    rec = _apply_entry_gates(rec, df, df_week, entry_gates)
    return {
        "signals": signals,
        "entry_30m": entry_30m,
        "any_detected": len(detected) > 0,
        "recommendation": rec,
    }


def _apply_entry_gates(rec: Dict[str, Any], df: pd.DataFrame,
                       df_week: Optional[pd.DataFrame],
                       entry_gates: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    """把「文档写了但引擎没做」的三道入场条件接进买点结论（回测/实盘共用）。

    ``entry_gates`` 为 None 时三道全开（严格口径历史行为）；显式 false 的闸
    只计算并在 ``entry_gates_skipped`` 留痕，不把 action 改观望。
    """
    if str(rec.get("action") or "") != "买入":
        return rec
    from strategy.entry_gates import week_trend_gate, amount_gate, structure_targets
    enabled = {"week": True, "amount": True, "targets": True}
    if entry_gates is not None:
        for k in enabled:
            enabled[k] = bool(entry_gates.get(k, True))
    entry = float(rec.get("entry_price") or 0)
    stop = float(rec.get("initial_stop") or rec.get("stop_loss") or 0)
    atr_pct = float(rec.get("atr_pct") or 0)
    zg: Optional[float] = None
    try:
        zs = find_zhongshu(find_bi(df))
        if zs and float(zs[-1].get("zg") or 0) > 0:
            zg = float(zs[-1]["zg"])
    except Exception:  # noqa: BLE001 结构取不到不影响其它判据，目标位会如实报缺
        zg = None
    gates = {
        "week": week_trend_gate(df_week),
        "amount": amount_gate(df),
        "targets": structure_targets(df, entry, stop, atr_pct, zg),
    }
    rec["entry_gates"] = gates
    rec["target1"] = gates["targets"].get("target1")
    rec["target2"] = gates["targets"].get("target2")
    rec["r1"] = gates["targets"].get("r1")
    rec["r2"] = gates["targets"].get("r2")
    rec["target_source"] = gates["targets"].get("target_source")
    rec["target_invalid_below"] = zg
    skipped = [k for k, on in enabled.items() if not on]
    if skipped:
        rec["entry_gates_skipped"] = skipped
    failed = [g.get("detail") for k, g in gates.items()
              if enabled.get(k, True) and not g.get("ok")]
    if failed:
        rec["action"] = "观望"
        rec["gates_failed"] = [k for k, g in gates.items()
                               if enabled.get(k, True) and not g.get("ok")]
        rec["reason"] = "；".join(str(x) for x in failed if x)
    return rec



def _pick_best(detected: List[Dict]) -> Dict[str, Any]:
    """按优先级选取：二买 > 类二买 > 一买"""
    priority = {"二买+LPS": 0, "类二买+SOS": 1, "一买+Spring": 2}
    if not detected:
        return {"action": "观望", "reason": "无共振买点，等待信号"}
    best = min(detected, key=lambda s: priority.get(s.get("type", ""), 99))
    return {
        "action": "买入",
        "type": best["type"],
        "entry_price": best.get("entry_price"),
        "stop_loss": best.get("stop_loss"),
        "initial_stop": best.get("initial_stop") or best.get("stop_loss"),
        "atr": best.get("atr"),
        "atr_pct": best.get("atr_pct"),
        "stop_cap": best.get("stop_cap"),
        "position_pct": best.get("position_pct"),
        "reason": "; ".join(best.get("reasons", [])),
    }
