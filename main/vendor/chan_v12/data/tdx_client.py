"""
通达信 MCP 数据客户端 — 数据标准化与缓存层
=============================================
职责：
  1. 将通达信 MCP 返回的 JSON 原始数据解析为统一格式（DataFrame / dict）
  2. 提供数据缓存读写（state/data_cache/ 目录），供分析引擎使用
  3. 解析 K 线 / 选股结果 / 实时行情三种数据源

说明：
  MCP 数据获取由 AI 会话主进程执行（调用 tdx_screener / tdx_kline / tdx_quotes），
  结果通过 save_* 系列函数落盘为 JSON 缓存；分析引擎通过 load_* 系列读取。
  本模块不直接发起网络请求。
"""
import json
import os
import glob
from typing import Dict, List, Optional, Any
from datetime import datetime

import pandas as pd
import numpy as np

# 数据缓存根目录（相对于项目根）
CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "data_cache")


# ============================================================
# 0. 历史回放截止日（PIT 截断上下文）
# ============================================================
# 语义：设置后，所有 load_kline_cache 读取仅返回 date <= 截止日 的K线，
#       使大盘判据/三步法/持仓监控全部基于"当时能看到的数据"重算，避免未来数据泄露。
# 用法：main.py 解析 --date 后调用 set_asof_date()；正常实时复盘不设置（None）。
_ASOF_DATE: Optional[str] = None  # 标准化为 "YYYY-MM-DD"；None 表示不截断


def set_asof_date(date_str: Optional[str]) -> Optional[str]:
    """设置全局回放截止日。支持 YYYYMMDD / YYYY-MM-DD；传 None 或空清除。返回标准化日期或 None。"""
    global _ASOF_DATE
    if not date_str:
        _ASOF_DATE = None
        return None
    s = str(date_str).strip().replace("-", "")
    if len(s) != 8 or not s.isdigit():
        raise ValueError(f"日期格式非法：{date_str}（应为 YYYYMMDD，如 20261110）")
    norm = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    _ASOF_DATE = norm
    return norm


def get_asof_date() -> Optional[str]:
    """返回当前回放截止日（YYYY-MM-DD），未设置返回 None。"""
    return _ASOF_DATE


def _apply_asof(df: pd.DataFrame) -> pd.DataFrame:
    """按截止日截断 DataFrame（仅保留 date <= 截止日 的行）。"""
    if _ASOF_DATE is None or df is None or df.empty or "date" not in df.columns:
        return df
    try:
        col = df["date"].astype(str)
        return df[col <= _ASOF_DATE].reset_index(drop=True)
    except Exception:
        return df


# ============================================================
# 1. 目录与缓存管理
# ============================================================

def ensure_cache_dir() -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    return CACHE_DIR


def _cache_path(name: str, sub: str = "") -> str:
    d = os.path.join(CACHE_DIR, sub) if sub else CACHE_DIR
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, name)


# ============================================================
# 2. K线数据解析（tdx_kline 返回）
# ============================================================

def kline_to_df(raw: Dict[str, Any]) -> pd.DataFrame:
    """
    将 tdx_kline 返回的 JSON 转换为标准 K 线 DataFrame。
    列: date, open, high, low, close, volume(手), amount(元), pct_change(%)

    若返回数据为空或格式异常，返回空 DataFrame（调用方需检查 len()）。
    """
    if not isinstance(raw, dict):
        return pd.DataFrame()

    # 兼容两种返回形态：直接 Rows / 嵌套 dict
    rows = raw.get("Rows") or raw.get("rows") or raw.get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("Rows") or rows.get("rows") or []

    if not rows:
        return pd.DataFrame()

    recs = []
    for r in rows:
        try:
            recs.append({
                "date": str(r.get("Data") or r.get("date") or ""),
                "second": int(r.get("Second") or 0),
                "open": float(r.get("Open") if r.get("Open") is not None else r.get("open", np.nan)),
                "high": float(r.get("High") if r.get("High") is not None else r.get("high", np.nan)),
                "low": float(r.get("Low") if r.get("Low") is not None else r.get("low", np.nan)),
                "close": float(r.get("Close") if r.get("Close") is not None else r.get("close", np.nan)),
                "volume": float(r.get("Volume") if r.get("Volume") is not None else r.get("volume", 0)),
                "amount": float(r.get("Amount") if r.get("Amount") is not None else r.get("amount", 0)),
            })
        except (TypeError, ValueError):
            continue

    if not recs:
        return pd.DataFrame()

    df = pd.DataFrame(recs)
    # 统一日期格式 YYYYMMDD -> YYYY-MM-DD
    def _fmt(d: str) -> str:
        d = d.strip()
        if len(d) == 8 and d.isdigit():
            return f"{d[:4]}-{d[4:6]}-{d[6:]}"
        return d

    df["date"] = df["date"].apply(_fmt)
    # 分钟级K线同一天多根：按 second 排序（日/周线 second=0 不受影响）
    df = df.sort_values(["date", "second"]).reset_index(drop=True)
    df["pct_change"] = df["close"].pct_change() * 100.0
    return df


def valid_ohlcv_row(row: Dict[str, Any]) -> bool:
    """OHLC 为有限正数、量额有限且非负，且高低价包络开收盘。"""
    try:
        o, h, l, c, v, a = (float(row[k]) for k in
                            ("open", "high", "low", "close", "volume", "amount"))
    except (KeyError, TypeError, ValueError):
        return False
    values = (o, h, l, c, v, a)
    if not all(np.isfinite(x) for x in values):
        return False
    if min(o, h, l, c) <= 0 or v < 0 or a < 0:
        return False
    return h >= max(o, l, c) and l <= min(o, h, c)


def save_kline_cache(code: str, period: str, df: pd.DataFrame, market: str = "A") -> str:
    """保存 K 线缓存；任一非法 OHLCV 行都拒绝落盘，避免污染既有文件。"""
    records = df.to_dict(orient="records")
    invalid = [i for i, row in enumerate(records) if not valid_ohlcv_row(row)]
    if invalid:
        raise ValueError(
            f"{market}_{code}_{period} 含非法 OHLCV/amount {len(invalid)} 行，"
            f"首处行索引 {invalid[0]}，未落盘"
        )
    for row in records:
        pct = row.get("pct_change")
        if isinstance(pct, (float, np.floating)) and not np.isfinite(pct):
            row["pct_change"] = None
    ensure_cache_dir()
    path = _cache_path(f"{market}_{code}_{period}.json")
    payload = {
        "code": code, "period": period, "market": market,
        "saved_at": datetime.now().isoformat(),
        "rows": records,
    }
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def load_kline_cache(code: str, period: str, market: str = "A") -> pd.DataFrame:
    """读取 K 线缓存；不存在返回空表，历史遗留非法行不得进入分析引擎。"""
    path = _cache_path(f"{market}_{code}_{period}.json")
    if not os.path.exists(path):
        return pd.DataFrame()
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        df = pd.DataFrame(payload["rows"])
        if not df.empty:
            valid = [valid_ohlcv_row(row) for row in df.to_dict(orient="records")]
            df = df.loc[valid].reset_index(drop=True)
        return _apply_asof(df)
    except (json.JSONDecodeError, KeyError, TypeError):
        return pd.DataFrame()


# ============================================================
# 3. 选股结果解析（tdx_screener 返回）
# ============================================================

def screener_to_df(raw: Dict[str, Any]) -> pd.DataFrame:
    """
    将 tdx_screener 返回 JSON 解析为标准选股结果 DataFrame。
    列: sec_code, sec_name, market, now_price, chg, 以及动态字段(市值/成交额/换手率等)
    """
    if not isinstance(raw, dict):
        return pd.DataFrame()

    data = raw.get("data") or raw.get("Data") or raw.get("rows") or []
    if isinstance(data, dict):
        data = data.get("data") or data.get("rows") or []

    if not data:
        return pd.DataFrame()

    # 动态字段：把 "<br>2026.08.07" 之类后缀清洗为短名
    def _clean_field(k: str) -> str:
        k = str(k)
        for sep in ["<br>", "(", "（"]:
            if sep in k:
                k = k.split(sep)[0]
        return k.strip()

    recs = []
    for item in data:
        rec = {}
        for k, v in item.items():
            kk = _clean_field(k)
            if kk in ("POS",):
                continue
            rec[kk] = v
        recs.append(rec)

    if not recs:
        return pd.DataFrame()

    df = pd.DataFrame(recs)
    # 确保关键列存在
    for col in ("sec_code", "sec_name", "now_price", "chg"):
        if col not in df.columns:
            df[col] = ""
    return df


def save_screener_cache(query: str, df: pd.DataFrame, tag: str = "default") -> str:
    ensure_cache_dir()
    path = _cache_path(f"screener_{tag}.json")
    payload = {
        "query": query, "saved_at": datetime.now().isoformat(), "rows": df.to_dict(orient="records"),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def load_screener_cache(tag: str = "default") -> pd.DataFrame:
    path = _cache_path(f"screener_{tag}.json")
    if not os.path.exists(path):
        return pd.DataFrame()
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return pd.DataFrame(payload["rows"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return pd.DataFrame()


# ============================================================
# 4. 实时行情解析（tdx_quotes 返回）
# ============================================================

def quote_to_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    从 tdx_quotes 返回中提取关键行情字段。
    返回: {code, name, price, change_pct, turnover_rate, volume_ratio, total_mv, pe, ...}
    """
    if not isinstance(raw, dict):
        return {}

    out: Dict[str, Any] = {}
    hq = raw.get("HQInfo") or {}
    ext = raw.get("ExtInfo") or {}
    base = raw.get("BaseInfo") or {}

    out["code"] = str(base.get("Code") or hq.get("code") or "")
    out["name"] = str(base.get("Name") or raw.get("name") or "")
    out["price"] = float(hq.get("Now") or 0)
    out["prev_close"] = float(hq.get("Close") or 0)
    out["open"] = float(hq.get("Open") or 0)
    out["high"] = float(hq.get("MaxP") or 0)
    out["low"] = float(hq.get("MinP") or 0)
    out["amount"] = float(hq.get("Amount") or 0)          # 当日成交额(元)
    out["volume"] = float(hq.get("Volume") or 0)          # 成交量(手)
    out["turnover_rate"] = float(hq.get("HSL") or 0)      # 换手率(%)
    out["volume_ratio"] = float(hq.get("LB") or 0)        # 量比
    out["total_mv"] = float(ext.get("ZSZ") or 0)          # 总市值(元)
    out["pe"] = float(ext.get("SYL") or 0)                # 市盈率
    out["change_pct"] = (out["price"] / out["prev_close"] - 1) * 100 if out["prev_close"] else 0.0
    return out


def save_quote_cache(code: str, quote: Dict[str, Any]) -> str:
    ensure_cache_dir()
    path = _cache_path(f"quote_{code}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(quote, f, ensure_ascii=False)
    return path


def load_quote_cache(code: str) -> Dict[str, Any]:
    path = _cache_path(f"quote_{code}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, TypeError):
        return {}


# ============================================================
# 5. 辅助工具
# ============================================================

def infer_setcode(code: str) -> str:
    """根据A股代码推断通达信市场代码: 沪市1 / 深市0"""
    c = str(code).zfill(6)
    if c.startswith(("6", "68", "9")):
        return "1"
    if c.startswith(("5", "51", "58")):
        return "1"  # ETF/基金沪市
    return "0"


def resample_week(df_day: pd.DataFrame) -> pd.DataFrame:
    """
    将日线K线重采样为周线K线（用于周线趋势判断）。
    周线规则：日期对齐到当周周五（2026-11-27 平台侧修复：原 W-MON 会把本周
    标到下周一），open取周首，close取周末，high/low取周内极值，volume/amount求和。
    """
    if df_day is None or len(df_day) == 0 or "date" not in df_day.columns:
        return pd.DataFrame()
    df = df_day.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    weekly = df.resample("W-FRI").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "amount": "sum",
    }).dropna(subset=["close"])
    weekly = weekly.reset_index()
    weekly["date"] = weekly["date"].dt.strftime("%Y-%m-%d")
    weekly["pct_change"] = weekly["close"].pct_change() * 100.0
    return weekly


def ensure_week_from_day(code: str, market: str = "A") -> pd.DataFrame:
    """若存在日线缓存但缺周线缓存，则从日线重采样生成周线并保存。
    历史回放（ASOF 已设置）时派生结果只在内存返回，绝不落盘，避免截断数据污染实时缓存。"""
    dfw = load_kline_cache(code, "week", market=market)
    if len(dfw) >= 15:
        return dfw
    dfd = load_kline_cache(code, "day", market=market)
    if len(dfd) < 15:
        return pd.DataFrame()
    wk = resample_week(dfd)
    if not wk.empty and _ASOF_DATE is None:
        save_kline_cache(code, "week", wk, market=market)
    return wk


def resample_month(df_day: pd.DataFrame) -> pd.DataFrame:
    """
    将日线K线重采样为月线K线（用于月线趋势参考初筛）。
    月线规则：open取月首，close取月末，high/low取月内极值，volume/amount求和。
    """
    if df_day is None or len(df_day) == 0 or "date" not in df_day.columns:
        return pd.DataFrame()
    df = df_day.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    monthly = df.resample("ME").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "amount": "sum",
    }).dropna(subset=["close"])
    monthly = monthly.reset_index()
    monthly["date"] = monthly["date"].dt.strftime("%Y-%m")
    monthly["pct_change"] = monthly["close"].pct_change() * 100.0
    return monthly


def ensure_month_from_day(code: str, market: str = "A") -> pd.DataFrame:
    """若存在日线缓存但缺月线缓存，则从日线重采样生成月线并保存。
    历史回放（ASOF 已设置）时派生结果只在内存返回，绝不落盘。"""
    dfm = load_kline_cache(code, "month", market=market)
    if len(dfm) >= 12:
        return dfm
    dfd = load_kline_cache(code, "day", market=market)
    if len(dfd) < 30:
        return pd.DataFrame()
    mo = resample_month(dfd)
    if not mo.empty and _ASOF_DATE is None:
        save_kline_cache(code, "month", mo, market=market)
    return mo


def get_all_kline_cache(codes: List[str], period: str) -> Dict[str, pd.DataFrame]:
    """批量读取多只股票同一周期的K线缓存"""
    result = {}
    for code in codes:
        df = load_kline_cache(code, period)
        if len(df) > 0:
            result[code] = df
    return result


def market_name_of(code: str) -> str:
    """判断市场板块: 主板/创业板/科创板"""
    c = str(code).zfill(6)
    if c.startswith("68"):
        return "科创板"
    if c.startswith("30"):
        return "创业板"
    if c.startswith(("00", "60")):
        return "主板"
    return "其他"
