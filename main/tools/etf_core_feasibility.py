# -*- coding: utf-8 -*-
"""核心卫星策略的 ETF 核心部分：可交易性与跟踪误差只读探测。

目的：验证「无摩擦指数核心」能否替换为真实指数 ETF（510500.SH 南方中证500ETF），
给出：ETF 数据可得性、价格/流动性、相对 000905.SH 的跟踪误差与年化偏差。
只读，不改库、不改引擎、不接实盘。缓存写 data/idx_enh_cache（gitignored）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MAIN = Path(__file__).resolve().parents[1]
if str(MAIN) not in sys.path:
    sys.path.insert(0, str(MAIN))

from core.tq.data import TQData
from core.tq.utils import get_tq

CACHE = MAIN / "data" / "idx_enh_cache"
START, END = "2021-01-01", "2026-12-18"
TRADING_DAYS = 252

# 候选 ETF：中证500 主流宽基
ETF_CANDIDATES = ["510500.SH", "512500.SH", "159922.SZ"]  # 南方/华夏/嘉实中证500ETF
INDEX_CODE = "000905.SH"
# 全收益指数（含分红再投）：ETF 后复权含分红，必须对照全收益指数才是真跟踪误差
TOTAL_RETURN_CODE = "H00905.CSI"


def fetch(codes: list[str]) -> dict:
    td = TQData()
    raw = td.get_history_raw(stocks=codes, periods=["1d"], start=START, end=END,
                             dividend_type="back", count=-1)
    return raw["1d"]


def stats(idx_ret: pd.Series, etf_ret: pd.Series, etf_close: pd.Series,
          etf_amount: pd.Series | None, tr_ret: pd.Series | None = None) -> dict:
    cols = {"idx": idx_ret, "etf": etf_ret}
    if tr_ret is not None:
        cols["tr"] = tr_ret
    df = pd.DataFrame(cols).dropna()
    years = (df.index[-1] - df.index[0]).days / 365.25
    active = df["etf"] - df["idx"]
    te = float(active.std(ddof=1) * np.sqrt(TRADING_DAYS))
    idx_cagr = float((1 + df["idx"]).prod() ** (1 / years) - 1)
    etf_cagr = float((1 + df["etf"]).prod() ** (1 / years) - 1)
    # 相对全收益指数的真跟踪误差（ETF 后复权含分红，口径对齐）
    tr_stats = None
    if "tr" in df:
        active_tr = df["etf"] - df["tr"]
        tr_cagr = float((1 + df["tr"]).prod() ** (1 / years) - 1)
        tr_stats = {
            "tr_cagr": round(tr_cagr, 4),
            "active_vs_tr": round(etf_cagr - tr_cagr, 4),
            "te_vs_tr": round(float(active_tr.std(ddof=1) * np.sqrt(TRADING_DAYS)), 4),
        }
    # 年度跟踪误差
    yearly = {}
    for yr, g in df.groupby(df.index.year):
        a = g["etf"] - g["idx"]
        yearly[str(yr)] = {
            "te": round(float(a.std(ddof=1) * np.sqrt(TRADING_DAYS)), 4),
            "active_cagr": round(float((1 + g["etf"]).prod() - (1 + g["idx"]).prod()), 4),
        }
    out = {
        "bars": len(df),
        "years": round(years, 4),
        "etf_cagr": round(etf_cagr, 4),
        "idx_cagr": round(idx_cagr, 4),
        "annual_active": round(etf_cagr - idx_cagr, 4),
        "te_annual": round(te, 4),
        "vs_total_return": tr_stats,
        "max_active_abs": round(float(active.abs().max()), 4),
        "yearly": yearly,
        "etf_price_min": round(float(etf_close.min()), 4),
        "etf_price_max": round(float(etf_close.max()), 4),
        "etf_price_last": round(float(etf_close.iloc[-1]), 4),
    }
    if etf_amount is not None:
        amt = etf_amount.reindex(df.index).dropna()
        out["etf_daily_amount_median"] = round(float(amt.median()), 2)
        out["etf_daily_amount_p10"] = round(float(amt.quantile(0.1)), 2)
    return out


def main():
    codes = [INDEX_CODE, TOTAL_RETURN_CODE] + ETF_CANDIDATES
    print(f"取数 {codes} {START}~{END} ...", flush=True)
    raw = fetch(codes)
    close = raw["Close"]
    amount = raw.get("Amount")
    idx_close = close[INDEX_CODE]
    idx_ret = idx_close / idx_close.shift(1) - 1
    tr_close = close[TOTAL_RETURN_CODE].replace(0, np.nan).dropna()
    # 全收益指数可能提前停更（末值恒定），截到最后一次真实变动，避免
    # 停更期的 tr_ret=0 与 ETF 继续交易制造虚假 active（实测 2026-11 有此问题）。
    tr_chg = tr_close.diff().abs()
    last_live = tr_chg[tr_chg > 1e-9].index[-1] if (tr_chg > 1e-9).any() else tr_close.index[-1]
    tr_close = tr_close.loc[:last_live]
    tr_ret = tr_close / tr_close.shift(1) - 1

    result = {"version": "etf_feasibility_v3", "index": INDEX_CODE,
              "total_return_index": TOTAL_RETURN_CODE,
              "total_return_last_valid": str(last_live.date()),
              "start": START, "end": END, "etfs": {}}
    for etf in ETF_CANDIDATES:
        if etf not in close.columns:
            result["etfs"][etf] = {"available": False, "reason": "无该标的数据"}
            print(f"{etf}: 无数据", flush=True)
            continue
        etf_close = close[etf].dropna()
        if len(etf_close) < 100:
            result["etfs"][etf] = {"available": False, "reason": f"数据不足 {len(etf_close)} 根"}
            print(f"{etf}: 数据不足 {len(etf_close)} 根", flush=True)
            continue
        etf_ret = etf_close / etf_close.shift(1) - 1
        amt = amount[etf] if amount is not None and etf in amount.columns else None
        s = stats(idx_ret, etf_ret, etf_close, amt, tr_ret=tr_ret)
        s["available"] = True
        s["bars"] = int(len(etf_close))
        result["etfs"][etf] = s
        tv = s.get("vs_total_return") or {}
        print(f"{etf}: bars={s['bars']} ETF年化={s['etf_cagr']:.4f} "
              f"TE(vs价格)={s['te_annual']:.4f} TE(vs全收益)={tv.get('te_vs_tr')} "
              f"active(vs全收益)={tv.get('active_vs_tr')} "
              f"价格={s['etf_price_min']:.3f}~{s['etf_price_max']:.3f}", flush=True)

    path = CACHE / "etf_core_feasibility.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果写入 {path}", flush=True)
    get_tq()  # 确保连接对象存在以便 close
    return result


if __name__ == "__main__":
    main()
