# -*- coding: utf-8 -*-
"""回测 #5 全链路归因：信号层 / 仓位层 / 风控层的贡献隔离（只读离线复核）。

不做任何引擎或库修改。用回测 #5 的真实 BUY/SELL 明细与同区间缓存行情，
以相同的等权、50 仓上限、真实双边成本，对照三种退出规则：
  A) actual  —— 按真实 SELL 成交价/时点退出（复现风控链路）
  B) fixed_N —— 无风控，买入后固定持有 N 个交易日退出
  C) trail   —— 无止盈/止损，仅 3% 移动止损（与实盘同口径：峰值从建仓价起算）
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
TRADING_DAYS = 252
MAX_POS = 50
# 由真实成交价/ref_price 反推：买 0.224% 滑点 + 0.025% 佣金；卖 0.237% 滑点 + 0.025% 佣金 + 0.05% 印花税
BUY_COST = 0.00249
SELL_COST = 0.00312


def stats(eq: np.ndarray, br: np.ndarray, cost_total: float, trades: int,
          years: float | None = None) -> dict:
    ret = np.diff(eq) / eq[:-1]
    br = br[1:] if len(br) == len(eq) else br
    # 与平台 evaluator 对齐：年化按自然日 / 365.25，而非交易日 / 252
    years = years if years is not None else len(ret) / TRADING_DAYS
    ann = float(eq[-1] ** (1.0 / years) - 1.0)
    mdd = float((eq / np.maximum.accumulate(eq) - 1.0).min())
    vol = float(np.std(ret, ddof=1) * np.sqrt(TRADING_DAYS))
    up, dn = br > 1e-8, br < -1e-8
    active = ret - br
    te = float(np.std(active, ddof=1) * np.sqrt(TRADING_DAYS))
    return dict(
        ann=round(ann, 4), mdd=round(mdd, 4), vol=round(vol, 4),
        sharpe=round(ann / vol, 3) if vol > 1e-9 else None,
        ir=round((ann - float(np.prod(1 + br) ** (1 / years) - 1)) / te, 3) if te > 1e-9 else None,
        up_capture=round(float(ret[up].mean() / br[up].mean()), 3) if up.any() else None,
        dn_capture=round(float(ret[dn].mean() / br[dn].mean()), 3) if dn.any() else None,
        trades=int(trades), cost_drag=round(cost_total, 4),
        final_eq=round(float(eq[-1]), 3),
    )


def simulate(dates, o, c, br, buys_by_day, sells_by_day, mode, N=13,
             trail_ratio=0.03, tp_ratio=None, sl_ratio=None, years=None):
    """等权组合每日仿真：先处理当日卖出，再处理当日买入。"""
    T, M = o.shape
    cash = 1.0
    pos: dict[int, dict] = {}
    eq = np.ones(T)
    cost_total = 0.0
    n_closed = 0
    for t in range(T):
        # 1) 退出
        sell_list = []
        if mode == "actual":
            sell_list = [(j, float(o[t, j])) for j in sells_by_day.get(t, []) if j in pos]
        else:
            for j, lot in list(pos.items()):
                px = float(o[t, j])
                reason = None
                if t - lot["ti"] >= N:
                    reason = "fixed"
                elif mode in ("trail", "hard"):
                    if sl_ratio and px <= lot["entry"] * (1 - sl_ratio):
                        reason = "stop_loss"
                    elif tp_ratio and px >= lot["entry"] * (1 + tp_ratio):
                        reason = "take_profit"
                    elif mode == "trail" and px <= lot["peak"] * (1 - trail_ratio):
                        reason = "trailing"
                if reason:
                    sell_list.append((j, px if t > lot["ti"] else lot["entry"]))
        for j, px in sell_list:
            if j in pos:
                lot = pos.pop(j)
                cash += lot["qty"] * px * (1 - SELL_COST)
                cost_total += lot["qty"] * px * SELL_COST
                n_closed += 1
        # 2) 盘中标价更新峰值（用当日 close 近似盘中最高，与引擎 daily_close_peak_enabled=false 一致）
        if mode == "trail":
            for j, lot in pos.items():
                if t > lot["ti"]:
                    lot["peak"] = max(lot["peak"], float(c[t, j]))
        # 3) 买入：目标单票市值 = 当前总资产 / MAX_POS
        mtm = cash + sum(l["qty"] * float(c[t, j]) for j, l in pos.items())
        slots = MAX_POS - len(pos)
        cands = buys_by_day.get(t, [])
        for j in cands:
            if slots <= 0:
                break
            if j in pos:
                continue
            px = float(o[t, j])
            if not np.isfinite(px) or px <= 0:
                continue
            budget = mtm / MAX_POS
            qty = budget * (1 - BUY_COST) / px
            if qty * px > cash:
                qty = cash / (px * (1 + BUY_COST))
            if qty <= 0:
                continue
            cash -= qty * px * (1 + BUY_COST)
            cost_total += qty * px * BUY_COST
            pos[j] = dict(ti=t, entry=px, peak=px, qty=qty)
            slots -= 1
        eq[t] = cash + sum(l["qty"] * float(c[t, j]) for j, l in pos.items())
    return stats(eq, br, cost_total, n_closed, years=years), eq


def main():
    con = sqlite3.connect(f"file:{MAIN_DIR / 'data/dev.db'}?mode=ro", uri=True)
    tr = pd.read_sql("select * from backtest_trades where backtest_record_id=5", con)
    sn = pd.read_sql("select snap_date, daily_return, total_value from "
                     "backtest_daily_snapshots where backtest_record_id=5 and "
                     "target_type='portfolio' order by snap_date", con)
    con.close()
    data = pickle.load(open(CACHE / "market_20210101_20261218.pkl", "rb"))
    feat = proto.prepare_features(data, k=30)
    dates, codes = feat["dates"], list(feat["close"].columns)
    ci = {x: i for i, x in enumerate(codes)}
    o = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    c = feat["close"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    bo = feat["bench"].reindex(dates).to_numpy(dtype=float)
    br = np.zeros(len(dates))
    br[1:] = bo[1:] / bo[:-1] - 1.0
    tr["dt"] = pd.to_datetime(tr["bar_time"]).dt.normalize()
    tr["ti"] = dates.get_indexer(tr["dt"])
    tr["cj"] = tr["stock_code"].map(ci)
    tr = tr.dropna(subset=["ti", "cj"]).copy()
    tr["ti"] = tr["ti"].astype(int)
    tr["cj"] = tr["cj"].astype(int)
    buys = tr[tr["trade_type"] == "BUY"]
    sells = tr[tr["trade_type"] == "SELL"]
    buys_by_day: dict[int, list[int]] = {}
    sells_by_day: dict[int, list[int]] = {}
    for t, j in zip(buys["ti"], buys["cj"]):
        buys_by_day.setdefault(int(t), []).append(int(j))
    for t, j in zip(sells["ti"], sells["cj"]):
        sells_by_day.setdefault(int(t), []).append(int(j))

    years = (dates[-1] - dates[0]).days / 365.25
    out = {"model": "equal-weight, MAX_POS=50, BUY_COST=0.249%, SELL_COST=0.312%",
           "note": "缓存后复权价仿真；actual 用真实 SELL 时点价格，fixed_N/trail 用同日开盘价；"
                   "年化统一按自然日/365.25，与平台 evaluator 一致",
           "years": round(years, 4), "variants": {}}
    for N in (5, 10, 13, 20, 40):
        s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "fixed",
                        N=N, years=years)
        out["variants"][f"无风控_固定持有{N}日"] = s
    s, eq_trail = simulate(dates, o, c, br, buys_by_day, sells_by_day, "trail",
                           N=999, trail_ratio=0.03, years=years)
    out["variants"]["仅3%移动止损"] = s
    s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "hard",
                    N=999, tp_ratio=0.45, sl_ratio=0.05, years=years)
    out["variants"]["M3 仅5%止损+45%止盈"] = s
    s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "hard",
                    N=20, sl_ratio=0.05, years=years)
    out["variants"]["M3c 5%止损+20日时间止损"] = s
    s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "trail",
                    N=999, trail_ratio=0.03, sl_ratio=0.05, years=years)
    out["variants"]["M3a 3%移动+5%止损（关止盈）"] = s
    s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "trail",
                    N=999, trail_ratio=0.03, tp_ratio=0.45, years=years)
    out["variants"]["M3b 3%移动+45%止盈（关止损）"] = s
    s, _ = simulate(dates, o, c, br, buys_by_day, sells_by_day, "trail",
                    N=999, trail_ratio=0.03, tp_ratio=0.45, sl_ratio=0.05,
                    years=years)
    out["variants"]["3%移动+5%止损+45%止盈"] = s
    s, eq_act = simulate(dates, o, c, br, buys_by_day, sells_by_day, "actual",
                         years=years)
    out["variants"]["真实风控退出复现"] = s

    # 真实净值曲线指标（库内快照）
    eq = sn["total_value"].to_numpy(dtype=float) / float(sn["total_value"].iloc[0])
    out["backtest5_actual"] = stats(eq, br, 0.0, len(sells), years=years)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    (CACHE / "bt5_risk_attribution.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
