# -*- coding: utf-8 -*-
"""只读核对回测记录 #5（创懿积恒中证500绝对收益）的成交真实性。

核查项：
1) BUY 的 ref_price 落在哪根 bar（当日 open / 前日 close / 当日 close / 次日 open）；
2) BUY 后在_cache_ 内的个股 open-to-open 超额，是否与离线事件研究同量级；
3) BUY→SELL 配对收益按卖出原因拆解，确认移动止损等风控的贡献；
4) 日收益集中度与基准相关性。
"""
from __future__ import annotations

import json
import pickle
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MAIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN_DIR / "tools"))
import idx_enh_pit_prototype as proto

CACHE = MAIN_DIR / "data" / "idx_enh_cache"


def main():
    con = sqlite3.connect(f"file:{MAIN_DIR / 'data/dev.db'}?mode=ro", uri=True)
    tr = pd.read_sql("select * from backtest_trades where backtest_record_id=5", con)
    sn = pd.read_sql(
        "select snap_date, daily_return, cumulative_return, benchmark_value, total_value "
        "from backtest_daily_snapshots where backtest_record_id=5 and target_type='portfolio' "
        "order by snap_date", con)
    con.close()
    tr["dt"] = pd.to_datetime(tr["bar_time"]).dt.normalize()

    data = pickle.load(open(CACHE / "market_20210101_20261218.pkl", "rb"))
    feat = proto.prepare_features(data, k=30)
    close = feat["close"]
    open_ = feat["open_"]
    bench = feat["bench"]
    bench_o = feat["bench_open"]
    dates = close.index

    buys = tr[tr["trade_type"] == "BUY"].copy()
    print(f"BUY 笔数 {len(buys)} | 在缓存内 {buys['stock_code'].isin(close.columns).sum()} "
          f"| 日期在缓存内 {buys['dt'].isin(dates).sum()}")
    b = buys[buys["stock_code"].isin(close.columns) & buys["dt"].isin(dates)].copy()
    b["ti"] = dates.get_indexer(b["dt"])
    b["cj"] = [close.columns.get_loc(c) for c in b["stock_code"]]
    ref = b["ref_price"].to_numpy(dtype=float)

    # 1) 定位 ref_price 对应的 bar（用每只股票的中位数复权因子消除 exact/back 差异）
    cands = {}
    for label, dshift, field in (("t-1 close", -1, "close"), ("t open", 0, "open"),
                                 ("t close", 0, "close"), ("t+1 open", 1, "open"),
                                 ("t+1 close", 1, "close")):
        tbl = close if field == "close" else open_
        vals = np.full(len(b), np.nan)
        for k, (ti, cj) in enumerate(zip(b["ti"], b["cj"])):
            j = ti + dshift
            if 0 <= j < len(dates):
                vals[k] = tbl.iloc[j, cj]
        ratio = ref / np.where(vals > 0, vals, np.nan)
        # 每只股票自身中位数为基准，看残差离散度
        s = pd.Series(ratio, index=b["stock_code"].to_numpy())
        med = s.groupby(level=0).transform("median").to_numpy()
        rel = ratio / np.where(med > 0, med, np.nan)
        ok = np.isfinite(rel) & (rel > 0.5) & (rel < 2.0)
        cands[label] = dict(med_abs_dev=round(float(np.median(np.abs(rel[ok] - 1.0))) * 10000, 1),
                            p90_abs_dev=round(float(np.percentile(np.abs(rel[ok] - 1.0), 90)) * 10000, 1),
                            coverage=int(ok.sum()))
    print("=== ref_price 与缓存后复权价的残差（bp，越小越吻合） ===")
    for k, v in cands.items():
        print(f"  {k:<10} 中位偏差={v['med_abs_dev']:>6.1f}bp  P90={v['p90_abs_dev']:>7.1f}bp  样本={v['coverage']}")

    # 2) 买入后 H 日 open-to-open 超额（与离线事件研究同口径）
    open_arr = open_.to_numpy(dtype=float)
    bo = bench_o.reindex(dates).to_numpy(dtype=float)
    ret_o2o = np.zeros_like(open_arr)
    ret_o2o[:-1] = open_arr[1:] / np.where(open_arr[:-1] > 0, open_arr[:-1], np.nan) - 1.0
    ret_o2o = np.nan_to_num(ret_o2o)
    b_ret = np.zeros(len(dates))
    b_ret[:-1] = bo[1:] / np.where(bo[:-1] > 0, bo[:-1], np.nan) - 1.0
    b_ret = np.nan_to_num(b_ret)
    csum = np.concatenate([np.zeros((1, open_arr.shape[1])), np.cumsum(ret_o2o, axis=0)], axis=0)
    cb = np.concatenate([[0.0], np.cumsum(b_ret)])
    print("=== 平台实际 BUY 之后个股超额（后复权 open-to-open，未扣平台 costs） ===")
    for H in (5, 10, 20, 40):
        ex = np.full(len(b), np.nan)
        for k, (ti, cj) in enumerate(zip(b["ti"], b["cj"])):
            if ti + 1 + H < len(dates):
                ex[k] = (csum[ti + 1 + H, cj] - csum[ti + 1, cj]) - (cb[ti + 1 + H] - cb[ti + 1])
        b[f"ex{H}"] = ex
        for sig, g in b.groupby("signal_name"):
            v = g[f"ex{H}"].dropna()
            if len(v) >= 20:
                t = v.mean() / (v.std() / np.sqrt(len(v)) + 1e-12)
                print(f"  H={H:<2} {sig:<6} n={len(v):<5} 均值={v.mean()*100:>6.2f}% t={t:>5.2f} 中位={v.median()*100:>6.2f}%")

    # 3) BUY->SELL 配对（按股票 FIFO 匹配，忽略加仓粒度差异，仅看卖出原因与毛收益）
    tr["seq"] = np.arange(len(tr))
    sells = tr[tr["trade_type"] == "SELL"].copy()
    open_lots: dict[str, list] = {}
    pairs = []
    for _, r in tr.sort_values("seq").iterrows():
        code = r["stock_code"]
        if r["trade_type"] == "BUY":
            open_lots.setdefault(code, []).append((r["seq"], float(r["price"]), r["signal_name"], r["dt"]))
        elif r["trade_type"] == "SELL":
            lots = open_lots.get(code, [])
            if lots:
                seq0, p0, sig0, dt0 = lots.pop(0)
                pairs.append(dict(sig_in=sig0, sig_out=r["signal_name"],
                                  ret=(float(r["price"]) / p0 - 1.0) if p0 > 0 else np.nan,
                                  hold_days=(r["dt"] - dt0).days))
    pdf = pd.DataFrame(pairs)
    print(f"=== BUY→SELL FIFO 配对 {len(pdf)} 笔（毛收益，未扣费；含公司行为口径差异） ===")
    print(pdf.groupby("sig_out").agg(n=("ret", "size"), mean_ret=("ret", "mean"),
                                     med_ret=("ret", "median"), mean_hold=("hold_days", "mean")).to_string())
    print("=== 按入场信号看配对毛收益 ===")
    print(pdf.groupby("sig_in").agg(n=("ret", "size"), mean_ret=("ret", "mean"),
                                    med_ret=("ret", "median"), mean_hold=("hold_days", "mean")).to_string())

    # 4) 日收益集中度
    dr = pd.to_numeric(sn["daily_return"], errors="coerce").dropna().to_numpy()
    eq = np.cumprod(1.0 + dr)
    top = np.sort(dr)[-20:]
    print("=== 日收益集中度 ===")
    print(f"  交易日={len(dr)} 累计净值={eq[-1]:.3f} 最大20日贡献={np.sum(top):.3f} (占累计 {np.sum(top)/max(eq[-1]-1,1e-9)*100:.1f}%)")
    print(f"  日收益均值={dr.mean()*100:.3f}% 标准差={dr.std()*100:.3f}% 单日最大={dr.max()*100:.2f}% 单日最小={dr.min()*100:.2f}%")


if __name__ == "__main__":
    main()
