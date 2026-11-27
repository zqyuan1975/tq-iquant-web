"""
指标层 — 量化指标计算
======================
MA(5/20/60)、MACD(默认参数)、VOL5/VOL10、量比、分型检测、量能状态判定。
全部按文档定义实现，参数固定。

输入统一为标准K线 DataFrame:
  列: date, open, high, low, close, volume(手), amount(元)
"""
from typing import Dict, List, Optional, Tuple, Any

import pandas as pd
import numpy as np


# ============================================================
# 1. 均线
# ============================================================

def ma(close: pd.Series, n: int) -> pd.Series:
    """简单移动平均"""
    return close.rolling(window=n, min_periods=1).mean()


def ma_slope_up(close: pd.Series, n: int, lookback: int = 5) -> bool:
    """
    判断 n 日均线是否向上（当前值 > 若干周期前值）。
    用于周线趋势判断：5周均线向上。
    """
    if len(close) < n + 2:
        return False
    series = ma(close, n)
    cur = series.iloc[-1]
    prev = series.iloc[-1 - lookback] if len(series) >= lookback + 1 else series.iloc[0]
    if pd.isna(cur) or pd.isna(prev):
        return False
    return cur > prev


# ============================================================
# 2. MACD（默认参数 EMA12/EMA26/DEA9）
# ============================================================

def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """
    计算 MACD。返回 DataFrame: [dif, dea, macd_bar]
    macd_bar = 2*(DIF-DEA)，与国内行情软件一致（红/绿柱）。
    """
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=signal, adjust=False).mean()
    bar = 2.0 * (dif - dea)
    return pd.DataFrame({"dif": dif, "dea": dea, "macd_bar": bar})


def macd_golden_cross(m: pd.DataFrame) -> bool:
    """最近一根K线 MACD 金叉（DIF 上穿 DEA）"""
    if len(m) < 2:
        return False
    return bool(m["dif"].iloc[-2] <= m["dea"].iloc[-2] and m["dif"].iloc[-1] > m["dea"].iloc[-1])


def macd_dead_cross(m: pd.DataFrame) -> bool:
    """最近一根K线 MACD 死叉"""
    if len(m) < 2:
        return False
    return bool(m["dif"].iloc[-2] >= m["dea"].iloc[-2] and m["dif"].iloc[-1] < m["dea"].iloc[-1])


def macd_area(m: pd.DataFrame, start: Optional[int] = None, end: Optional[int] = None) -> Dict[str, float]:
    """
    计算 MACD 柱体面积。
    返回: {red_area: 红柱面积和, green_area: 绿柱面积和(绝对值)}
    """
    seg = m["macd_bar"].iloc[start:end]
    red = float(seg[seg > 0].sum())
    green = float(abs(seg[seg < 0].sum()))
    return {"red_area": red, "green_area": green}


def macd_bottom_divergence(close: pd.Series, m: pd.DataFrame, lookback: int = 60) -> bool:
    """
    底背离：价格创新低，但 MACD 绿柱面积缩小 / DIF 不创新低。
    取最近两段下跌的绿柱面积比较，面积比 ≤0.9 视为背离。
    """
    n = len(close)
    if n < 30 or len(m) < 30:
        return False
    lb = min(lookback, n)
    # 找最近两个局部低点（价格）
    seg_close = close.iloc[-lb:].values
    seg_dif = m["dif"].iloc[-lb:].values
    lows = []
    for i in range(2, len(seg_close) - 1):
        if seg_close[i] < seg_close[i - 1] and seg_close[i] < seg_close[i + 1]:
            lows.append((i, seg_close[i], seg_dif[i]))
    if len(lows) < 2:
        # 退化为仅对比最近两段MACD绿柱
        return False
    p1, p2 = lows[-2], lows[-1]
    if p2[1] >= p1[1]:
        return False  # 价格未创新低
    # DIF 不创新低 或 绿柱面积缩小
    dif_not_lower = p2[2] > p1[2]
    # 绿柱面积比较
    g1 = float(abs(m["macd_bar"].iloc[-lb:].values[p1[0] - 3:p1[0] + 3].min())) if p1[0] >= 3 else 0
    g2 = float(abs(m["macd_bar"].iloc[-lb:].values[p2[0] - 3:p2[0] + 3].min())) if p2[0] >= 3 else 0
    area_shrink = g2 < g1 * 0.95 if g1 > 0 else True
    return bool(dif_not_lower or area_shrink)


def macd_top_divergence(close: pd.Series, m: pd.DataFrame, lookback: int = 60) -> bool:
    """
    顶背离：价格创新高，DIF 不创新高 / 红柱面积缩小。
    """
    n = len(close)
    if n < 30 or len(m) < 30:
        return False
    lb = min(lookback, n)
    seg_close = close.iloc[-lb:].values
    seg_dif = m["dif"].iloc[-lb:].values
    highs = []
    for i in range(2, len(seg_close) - 1):
        if seg_close[i] > seg_close[i - 1] and seg_close[i] > seg_close[i + 1]:
            highs.append((i, seg_close[i], seg_dif[i]))
    if len(highs) < 2:
        return False
    p1, p2 = highs[-2], highs[-1]
    if p2[1] <= p1[1]:
        return False
    dif_not_higher = p2[2] < p1[2]
    return bool(dif_not_higher)


# ============================================================
# 3. 成交量指标
# ============================================================

def vol_ma(volume: pd.Series, n: int) -> pd.Series:
    """N日成交量均线（VOL5/VOL10）"""
    return volume.rolling(window=n, min_periods=1).mean()


def volume_state(volume: pd.Series, vol5: pd.Series, idx: int = -1) -> str:
    """
    量能状态（文档定义）:
      重度缩量: vol < VOL5*0.6
      轻度缩量: vol < VOL5*0.8
      轻度放量: vol > VOL5*1.2
      重度放量: vol > VOL5*1.5
      正常
    """
    if len(volume) == 0 or len(vol5) == 0:
        return "未知"
    v = float(volume.iloc[idx])
    v5 = float(vol5.iloc[idx])
    if v5 <= 0:
        return "未知"
    ratio = v / v5
    eps = 1e-9
    if ratio < 0.6 - eps:
        return "重度缩量"
    if ratio < 0.8 - eps:
        return "轻度缩量"
    if ratio > 1.5 + eps:
        return "重度放量"
    if ratio > 1.2 + eps:
        return "轻度放量"
    return "正常"


def volume_ratio_vs(volume: pd.Series, vol5: pd.Series, idx: int = -1) -> float:
    """当日量 / VOL5 的倍数"""
    if len(volume) == 0 or len(vol5) == 0:
        return 1.0
    v = float(volume.iloc[idx])
    v5 = float(vol5.iloc[idx])
    return v / v5 if v5 > 0 else 1.0


# ============================================================
# 4. 分型检测（文档定义）
# ============================================================

def find_fractals(df: pd.DataFrame) -> pd.DataFrame:
    """
    顶分型：连续3根K线，中间高点 > 左右高点，且低点 ≥ 左右低点
    底分型：连续3根K线，中间低点 < 左右低点，且高点 ≤ 左右高点
    返回: 增加列 fractal_type('top'/'bottom'/''), fractal_high, fractal_low
    """
    result = df.copy()
    result["fractal_type"] = ""
    result["fractal_high"] = 0.0
    result["fractal_low"] = 0.0
    if len(result) < 3:
        return result
    high = result["high"].values
    low = result["low"].values
    for i in range(1, len(result) - 1):
        if high[i] > high[i - 1] and high[i] > high[i + 1] and low[i] >= low[i - 1] and low[i] >= low[i + 1]:
            result.loc[result.index[i], "fractal_type"] = "top"
            result.loc[result.index[i], "fractal_high"] = high[i]
        if low[i] < low[i - 1] and low[i] < low[i + 1] and high[i] <= high[i - 1] and high[i] <= high[i + 1]:
            result.loc[result.index[i], "fractal_type"] = "bottom"
            result.loc[result.index[i], "fractal_low"] = low[i]
    return result


def last_fractal(df: pd.DataFrame) -> Dict[str, any]:
    """最近一个分型（含方向/价格/索引）"""
    fd = find_fractals(df)
    for i in range(len(fd) - 1, -1, -1):
        t = fd["fractal_type"].iloc[i]
        if t in ("top", "bottom"):
            return {
                "type": t,
                "idx": i,
                "price": float(fd["fractal_high"].iloc[i]) if t == "top" else float(fd["fractal_low"].iloc[i]),
                "date": fd["date"].iloc[i] if "date" in fd.columns else i,
            }
    return {"type": "", "idx": -1, "price": 0.0}


# ============================================================
# 5. 其他辅助
# ============================================================

def highest_lowest(high: pd.Series, low: pd.Series, n: int) -> Tuple[float, float]:
    """最近 n 日的最高价与最低价"""
    h = float(high.iloc[-n:].max()) if len(high) >= 1 else 0
    l = float(low.iloc[-n:].min()) if len(low) >= 1 else 0
    return h, l


def amplitude_pct(high: pd.Series, low: pd.Series, n: int) -> float:
    """最近 n 日区间振幅（百分比）：(最高-最低)/最低*100"""
    h, l = highest_lowest(high, low, n)
    if l <= 0:
        return 0.0
    return (h - l) / l * 100.0


def n_day_return(close: pd.Series, n: int) -> float:
    """最近 n 个交易日涨跌幅（百分比）"""
    if len(close) <= n or n <= 0:
        return 0.0
    base = float(close.iloc[-n - 1])
    if base <= 0:
        return 0.0
    return (float(close.iloc[-1]) / base - 1) * 100.0


def swing_range_amplitude(high: pd.Series, low: pd.Series, start: int, end: int) -> float:
    """指定区间[start, end)内的振幅（百分比）"""
    seg_h = high.iloc[start:end]
    seg_l = low.iloc[start:end]
    if len(seg_h) == 0:
        return 0.0
    lo = float(seg_l.min())
    if lo <= 0:
        return 0.0
    return (float(seg_h.max()) - lo) / lo * 100.0


# ============================================================
# 6. 8条斐波那契均线评分（V1.0手册：选股排序维度）
# ============================================================

FIB_PERIODS = [5, 13, 21, 34, 55, 89, 144, 233]


def calc_ma_score(close: pd.Series, periods: Optional[List[int]] = None) -> Dict[str, Any]:
    """
    8条斐波那契均线强弱评分（V1.0手册第三步）：
      周期：5/13/21/34/55/89/144/233
      评分：收盘价站上几条均线计几分（0-8分）
      操作标准：≥5分方可操作
    数据不足的周期跳过（不计分也不扣分）。
    """
    periods = periods or FIB_PERIODS
    if close is None or len(close) == 0:
        return {"score": 0, "max_score": len(periods), "close": 0, "level": "数据不足",
                "ma_values": {}, "details": "无数据"}

    cur = float(close.iloc[-1])
    score = 0
    ma_values = {}
    details = []

    for p in periods:
        if len(close) >= p:
            ma_val = float(close.rolling(window=p).mean().iloc[-1])
        else:
            ma_val = None
        ma_values[f"MA{p}"] = ma_val

        if ma_val is not None:
            if cur > ma_val:
                score += 1
                details.append(f"↑{p}日({ma_val:.2f})")
            else:
                details.append(f"↓{p}日({ma_val:.2f})")
        else:
            details.append(f"{p}日(数据不足)")

    level = "强势" if score >= 8 else ("偏强" if score >= 6 else ("可操作" if score >= 5 else "弱势"))
    return {
        "score": score,
        "max_score": len(periods),
        "close": cur,
        "ma_values": ma_values,
        "details": " | ".join(details),
        "level": level,
        "operable": score >= 5,
    }

