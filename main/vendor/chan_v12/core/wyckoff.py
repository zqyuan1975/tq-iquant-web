"""
威科夫引擎 — 量能与主力行为分析（气血）
========================================
按文档定义实现：缩/放量判定、Spring/ST/SOS/UT/LPS信号、吸筹/派发阶段识别、
努力与结果定律、供求定律、因果定律。

输入：标准K线 DataFrame（date/open/high/low/close/volume/amount）
"""
from typing import Dict, List, Any, Optional

import pandas as pd
import numpy as np

from core.indicators import (
    vol_ma, volume_state, volume_ratio_vs,
    swing_range_amplitude, highest_lowest, n_day_return,
)

# 量能阈值（对应文档）——默认值与 config.yaml 的 volume / price_volume 段一字不差。
# 2026-12-01 接线：这两段此前是「死配置」（写进 config.yaml 但代码从未读取，改配置
# 无任何效果）；现在启动时读同一份 config.yaml，缺键/读失败一律回落到下列默认值，
# 判据行为与硬编码时期逐字一致（默认值 === 原常量值）。
# 生效时机：模块导入（每次子进程判据运行都会重新读取），改值需重启才生效。
_DEFAULT_THRESHOLDS: Dict[str, float] = {
    "轻度缩量": 0.80, "重度缩量": 0.60, "轻度放量": 1.20, "重度放量": 1.50,
    "spring_threshold": 0.02, "ut_threshold": 0.01,
    "放量不涨_涨幅": 0.005, "缩量不跌_跌幅": 0.003,
    "st_回测距离": 0.03, "st_量比上限": 0.70,
    "sos_涨幅下限": 0.03,
}


def _load_thresholds() -> Dict[str, float]:
    """读取 config.yaml 的 volume / price_volume 段；只取已知键，缺省用默认值。"""
    cfg = dict(_DEFAULT_THRESHOLDS)
    try:
        import os
        import yaml
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "config.yaml")
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        for section in ("volume", "price_volume"):
            for k, v in (raw.get(section) or {}).items():
                if k in cfg:
                    cfg[k] = float(v)
    except Exception:  # noqa: BLE001 — 配置缺失/损坏一律回落默认值，绝不阻断判据
        pass
    return cfg


TH: Dict[str, float] = _load_thresholds()

SHRINK_LIGHT = TH["轻度缩量"]   # 轻度缩量
SHRINK_HEAVY = TH["重度缩量"]   # 重度缩量
EXPAND_LIGHT = TH["轻度放量"]   # 轻度放量
EXPAND_HEAVY = TH["重度放量"]   # 重度放量


# ============================================================
# 1. 基础量能判定
# ============================================================

def volume_profile(df: pd.DataFrame) -> Dict[str, Any]:
    """当日量能状态总览"""
    if len(df) < 6:
        return {}
    v5 = vol_ma(df["volume"], 5)
    v10 = vol_ma(df["volume"], 10)
    return {
        "vol5": float(v5.iloc[-1]),
        "vol10": float(v10.iloc[-1]),
        "state": volume_state(df["volume"], v5, -1),
        "ratio_vs_vol5": volume_ratio_vs(df["volume"], v5, -1),
        "ratio_vs_vol10": volume_ratio_vs(df["volume"], v10, -1),
    }


# ============================================================
# 2. 单一信号检测（均基于最新K线 + 历史窗口）
# ============================================================

def spring_signal(df: pd.DataFrame, threshold: Optional[float] = None) -> Dict[str, Any]:
    """
    Spring（弹簧效应/假跌破）：
      当日最低价跌破前20日低点，跌破幅度≤2%；
      当日收盘价收回至前低之上；
      成交量不显著放量（≤VOL5的120%）。
    文档定义：假跌破区间下沿≤2%，当日快速收回，收盘价＞区间下沿。
    threshold 缺省取 config.yaml volume.spring_threshold（默认 0.02）。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < 25:
        return out

    if threshold is None:
        threshold = TH["spring_threshold"]
    low = df["low"]
    close = df["close"]
    vol = df["volume"]
    v5 = vol_ma(vol, 5)

    prev_low = float(low.iloc[-21:-1].min())
    today_low = float(low.iloc[-1])
    today_close = float(close.iloc[-1])

    if prev_low <= 0:
        return out

    break_pct = (prev_low - today_low) / prev_low
    if today_low < prev_low and break_pct <= threshold and today_close > prev_low:
        vr = volume_ratio_vs(vol, v5, -1)
        if vr <= EXPAND_LIGHT:
            out["detected"] = True
            out["prev_low"] = prev_low
            out["today_low"] = today_low
            out["today_close"] = today_close
            out["break_pct"] = break_pct
            out["vol_ratio"] = vr
            out["detail"] = f"Spring: 假跌破前低{prev_low:.2f}（破幅{break_pct*100:.1f}%），收盘收回{ today_close:.2f}，量比{vr:.2f}"
        else:
            out["detail"] = f"跌破前低但放量({vr:.2f})，非标准Spring"
    else:
        out["detail"] = "未跌破前低或未收回，无Spring"
    return out


def ut_signal(df: pd.DataFrame, threshold: Optional[float] = None) -> Dict[str, Any]:
    """
    UT（上冲回落/假突破）：
      当日最高价突破前20日高点，突破幅度≤1%；
      当日收盘价跌回前高之下；
      成交量放量（>VOL5的150%）。
    threshold 缺省取 config.yaml volume.ut_threshold（默认 0.01）。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < 25:
        return out

    if threshold is None:
        threshold = TH["ut_threshold"]
    high = df["high"]
    close = df["close"]
    vol = df["volume"]
    v5 = vol_ma(vol, 5)

    prev_high = float(high.iloc[-21:-1].max())
    today_high = float(high.iloc[-1])
    today_close = float(close.iloc[-1])

    if prev_high <= 0:
        return out

    break_pct = (today_high - prev_high) / prev_high
    if today_high > prev_high and break_pct <= threshold and today_close < prev_high:
        vr = volume_ratio_vs(vol, v5, -1)
        if vr >= EXPAND_HEAVY:
            out["detected"] = True
            out["prev_high"] = prev_high
            out["today_high"] = today_high
            out["today_close"] = today_close
            out["break_pct"] = break_pct
            out["vol_ratio"] = vr
            out["detail"] = f"UT: 假突破前高{prev_high:.2f}（破幅{break_pct*100:.1f}%），跌回{ today_close:.2f}，量比{vr:.2f}"
        else:
            out["detail"] = f"突破前高但量能不足({vr:.2f})"
    else:
        out["detail"] = "未突破前高，无UT"
    return out


def sos_signal(df: pd.DataFrame) -> Dict[str, Any]:
    """
    SOS（强势信号）：
      当日放量上涨（成交量>VOL5的150% 且 涨幅≥3%），突破前期阻力。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < 6:
        return out

    close = df["close"]
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    vr = volume_ratio_vs(vol, v5, -1)
    chg = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0

    if vr >= EXPAND_HEAVY and chg >= TH["sos_涨幅下限"]:
        out["detected"] = True
        out["vol_ratio"] = vr
        out["pct_change"] = chg
        out["detail"] = f"SOS: 放量上涨 {chg*100:.1f}%，量比{vr:.2f}"
    else:
        out["detail"] = f"非SOS: 涨幅{chg*100:.1f}%，量比{vr:.2f}"
    return out


def lps_signal(df: pd.DataFrame) -> Dict[str, Any]:
    """
    LPS（二次测试/回踩缩量）：
      回调过程中持续缩量（<VOL5的80%），低点抬高，企稳。
      用于确认二买。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < 12:
        return out

    vol = df["volume"]
    low = df["low"]
    v5 = vol_ma(vol, 5)

    # 最近3日回调缩量
    recent_shrink = sum(1 for i in range(-3, 0) if volume_ratio_vs(vol, v5, i) < SHRINK_LIGHT)
    # 低点抬高（对比前5-8日低点）
    base_low = float(low.iloc[-8:-4].min()) if n >= 8 else float(low.iloc[:-1].min())
    cur_low = float(low.iloc[-3:].min())

    if recent_shrink >= 2 and cur_low > base_low * 0.995:
        out["detected"] = True
        out["recent_shrink_days"] = recent_shrink
        out["detail"] = f"LPS: 回调{recent_shrink}日缩量，低点抬高(前低{base_low:.2f}→{cur_low:.2f})"
    else:
        out["detail"] = f"非LPS: 缩量天数{recent_shrink}，低点{cur_low:.2f} vs 前低{base_low:.2f}"
    return out


def st_signal(df: pd.DataFrame) -> Dict[str, Any]:
    """
    ST（二次测试）：
      回调至前期低点附近（不破前低3%），成交量显著萎缩（<VOL5的70%）。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < 12:
        return out

    low = df["low"]
    close = df["close"]
    vol = df["volume"]
    v5 = vol_ma(vol, 5)

    prev_low = float(low.iloc[-11:-1].min())
    cur_close = float(close.iloc[-1])
    vr = volume_ratio_vs(vol, v5, -1)

    if prev_low > 0:
        retrace = abs(cur_close - prev_low) / prev_low
        if retrace <= TH["st_回测距离"] and vr <= TH["st_量比上限"]:
            out["detected"] = True
            out["detail"] = f"ST: 回测前低{prev_low:.2f}（距{retrace*100:.1f}%），缩量至{vr:.2f}倍"
        else:
            out["detail"] = f"非ST: 回测{retrace*100:.1f}%，量比{vr:.2f}"
    else:
        out["detail"] = "无前低参考"
    return out


def effort_result(df: pd.DataFrame) -> Dict[str, Any]:
    """
    努力与结果定律：
      放量不涨：成交量>VOL5的150% 且 涨幅≤0.5% → 主力出货（利空）
      缩量不跌：成交量<VOL5的60% 且 跌幅≤0.3% → 主力吸筹（利多）
    """
    out = {"sell_off": False, "accumulate": False, "detail": ""}
    n = len(df)
    if n < 6:
        return out

    close = df["close"]
    vol = df["volume"]
    v5 = vol_ma(vol, 5)
    vr = volume_ratio_vs(vol, v5, -1)
    chg = float(close.iloc[-1]) / float(close.iloc[-2]) - 1 if n >= 2 else 0

    if vr >= EXPAND_HEAVY and chg <= TH["放量不涨_涨幅"]:
        out["sell_off"] = True
        out["detail"] = f"放量不涨: 量比{vr:.2f}，涨幅{chg*100:.1f}% → 主力出货嫌疑"
    elif vr <= SHRINK_HEAVY and chg >= -TH["缩量不跌_跌幅"]:
        out["accumulate"] = True
        out["detail"] = f"缩量不跌: 量比{vr:.2f}，跌幅{chg*100:.1f}% → 抛压枯竭，吸筹迹象"
    else:
        out["detail"] = f"量价正常: 量比{vr:.2f}，涨跌幅{chg*100:.1f}%"
    return out


# ============================================================
# 3. 阶段识别（吸筹/派发）
# ============================================================

def accumulation_phase(df: pd.DataFrame, lookback: int = 20) -> Dict[str, Any]:
    """
    吸筹阶段识别（文档）：
      近10-20个交易日缩量震荡（区间振幅≤20%）；
      震荡期间整体缩量（日均量 < 前期日均量70%）；
      期间出现至少1次Spring信号。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < lookback + 10:
        out["detail"] = "数据不足"
        return out

    # 区间振幅
    amp = swing_range_amplitude(df["high"], df["low"], n - lookback, n)
    if amp > 20:
        out["detail"] = f"区间振幅{amp:.1f}%>20%，非震荡吸筹"
        return out

    # 震荡期日均量 vs 前期日均量
    recent_vol = float(df["volume"].iloc[-lookback:].mean())
    prev_vol = float(df["volume"].iloc[-2*lookback:-lookback].mean())
    vol_ratio = recent_vol / prev_vol if prev_vol > 0 else 1

    # 期间Spring次数（扫描区间内每天）
    spring_count = 0
    for i in range(n - lookback, n):
        sub = df.iloc[:i+1]
        sig = spring_signal(sub)
        if sig["detected"]:
            spring_count += 1

    ok_amp = amp <= 20
    ok_vol = vol_ratio <= 0.70
    ok_spring = spring_count >= 1

    out.update({
        "amplitude": amp, "vol_ratio": vol_ratio,
        "spring_count": spring_count,
        "ok_amp": ok_amp, "ok_vol": ok_vol, "ok_spring": ok_spring,
    })

    if ok_amp and ok_vol and ok_spring:
        out["detected"] = True
        out["detail"] = (f"吸筹末期: 振幅{amp:.1f}%，震荡量比{vol_ratio:.2f}，Spring{spring_count}次")
    else:
        out["detail"] = (f"非吸筹: 振幅{amp:.1f}%({ '✓' if ok_amp else '✗'})，"
                         f"量比{vol_ratio:.2f}({'✓' if ok_vol else '✗'})，Spring{spring_count}次({'✓' if ok_spring else '✗'})")
    return out


def distribution_phase(df: pd.DataFrame, lookback: int = 20) -> Dict[str, Any]:
    """
    派发阶段识别：
      近10-20个交易日放量震荡，期间出现至少1次UT信号。
    """
    out = {"detected": False, "detail": ""}
    n = len(df)
    if n < lookback + 10:
        out["detail"] = "数据不足"
        return out

    recent_vol = float(df["volume"].iloc[-lookback:].mean())
    prev_vol = float(df["volume"].iloc[-2*lookback:-lookback].mean())
    vol_ratio = recent_vol / prev_vol if prev_vol > 0 else 1

    ut_count = 0
    for i in range(n - lookback, n):
        sub = df.iloc[:i+1]
        sig = ut_signal(sub)
        if sig["detected"]:
            ut_count += 1

    ok_vol = vol_ratio >= 1.10
    ok_ut = ut_count >= 1
    out.update({"vol_ratio": vol_ratio, "ut_count": ut_count, "ok_vol": ok_vol, "ok_ut": ok_ut})

    if ok_vol and ok_ut:
        out["detected"] = True
        out["detail"] = f"派发阶段: 放量比{vol_ratio:.2f}，UT{ut_count}次"
    else:
        out["detail"] = f"非派发: 量比{vol_ratio:.2f}，UT{ut_count}次"
    return out


# ============================================================
# 4. 综合威科夫分析
# ============================================================

def analyze_wyckoff(df: pd.DataFrame) -> Dict[str, Any]:
    """
    完整威科夫分析，返回全部信号。
    """
    return {
        "volume": volume_profile(df),
        "spring": spring_signal(df),
        "ut": ut_signal(df),
        "sos": sos_signal(df),
        "lps": lps_signal(df),
        "st": st_signal(df),
        "effort_result": effort_result(df),
        "accumulation": accumulation_phase(df),
        "distribution": distribution_phase(df),
    }


def count_bullish_signals(wy: Dict[str, Any]) -> int:
    """统计利多威科夫信号数（Spring/ST/SOS/LPS/缩量不跌/吸筹）"""
    c = 0
    for key in ("spring", "st", "sos", "lps"):
        if wy.get(key, {}).get("detected"):
            c += 1
    if wy.get("effort_result", {}).get("accumulate"):
        c += 1
    if wy.get("accumulation", {}).get("detected"):
        c += 1
    return c


def count_bearish_signals(wy: Dict[str, Any]) -> int:
    """统计利空威科夫信号数（UT/放量不涨/派发）"""
    c = 0
    if wy.get("ut", {}).get("detected"):
        c += 1
    if wy.get("effort_result", {}).get("sell_off"):
        c += 1
    if wy.get("distribution", {}).get("detected"):
        c += 1
    return c
