# -*- coding: utf-8 -*-
"""指增视角的「信号筛选 + 仓位约束 + 风控退出」组合链离线探测（只读）。

用回测 #5 的真实 TQ BUY 信号，替换仓位上限、单票权重、退出规则与行业约束，
观察能否同时满足：较高超额、不弱的绝对收益、β≈1 / TE 受控 / IR 稳定的指增特征值。

不接实盘、不改引擎、不改库。结果写 main/data/idx_enh_cache/idx_enh_chain_probe.json。
"""
from __future__ import annotations

import json
import pickle
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

MAIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN_DIR / "tools"))
import idx_enh_pit_prototype as proto

CACHE = MAIN_DIR / "data" / "idx_enh_cache"
TRADING_DAYS = 252
BUY_COST = 0.00249
SELL_COST = 0.00312


def metrics(eq, br, trade_notional, pos_counts, years=None):
    ret = np.diff(eq) / eq[:-1]
    br = br[1:]
    # 与平台 evaluator 对齐：年化按自然日 / 365.25
    years = years if years is not None else len(ret) / TRADING_DAYS
    ann = float(eq[-1] ** (1 / years) - 1)
    bann = float(np.prod(1 + br) ** (1 / years) - 1)
    active = ret - br
    te = float(np.std(active, ddof=1) * np.sqrt(TRADING_DAYS))
    beta = float(np.cov(ret, br, ddof=1)[0, 1] / np.var(br, ddof=1))
    mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
    ae = np.cumprod(1 + active)
    amdd = float((ae / np.maximum.accumulate(ae) - 1).min())
    up, dn = br > 1e-8, br < -1e-8
    return dict(
        ann=round(ann, 4), excess_ann=round(ann - bann, 4),
        te=round(te, 4), ir=round((ann - bann) / te, 3) if te > 1e-9 else None,
        beta=round(beta, 3), mdd=round(mdd, 4), active_mdd=round(amdd, 4),
        turnover=round(float(np.sum(trade_notional[1:]) / years), 2),
        avg_pos=round(float(np.mean(pos_counts)), 1),
        up_dn=round(float(ret[up].mean() / br[up].mean()), 3),
        dn_dn=round(float(ret[dn].mean() / br[dn].mean()), 3),
        final_eq=round(float(eq[-1]), 3),
    )


def simulate(o, c, br, buys_by_day, sells_by_day, stock_ind,
             max_pos=50, rule="full", N=999, trail=0.03, sl=0.05, tp=0.45,
             ind_cap=None, years=None):
    T, M = o.shape
    cash, pos, eq = 1.0, {}, np.ones(T)
    trade_notional = np.zeros(T)
    pos_counts = np.zeros(T)
    ind_count: dict[str, int] = defaultdict(int)
    for t in range(T):
        sold = []
        if rule == "full":
            sold = [(j, float(o[t, j])) for j in sells_by_day.get(t, []) if j in pos]
        else:
            for j, lot in list(pos.items()):
                px = float(o[t, j])
                reason = None
                if t - lot["ti"] >= N:
                    reason = "time"
                elif rule == "trail_time":
                    if px <= lot["peak"] * (1 - trail):
                        reason = "trailing"
                    elif tp and px >= lot["entry"] * (1 + tp):
                        reason = "take_profit"
                elif rule == "fixed":
                    pass
                if reason:
                    sold.append((j, px if t > lot["ti"] else lot["entry"]))
        for j, px in sold:
            if j in pos:
                lot = pos.pop(j)
                ind_count[lot["ind"]] -= 1
                cash += lot["qty"] * px * (1 - SELL_COST)
                trade_notional[t] += lot["qty"] * px
        if rule in ("trail_time", "full"):
            for j, lot in pos.items():
                if t > lot["ti"]:
                    lot["peak"] = max(lot["peak"], float(c[t, j]))
        mtm = cash + sum(l["qty"] * float(c[t, j]) for j, l in pos.items())
        slots = max_pos - len(pos)
        for j in buys_by_day.get(t, []):
            if slots <= 0:
                break
            if j in pos:
                continue
            ind = stock_ind.get(j, "")
            if ind_cap and ind_count[ind] >= ind_cap:
                continue
            px = float(o[t, j])
            if not np.isfinite(px) or px <= 0:
                continue
            budget = mtm / max_pos * 0.97
            qty = budget * (1 - BUY_COST) / px
            if qty * px > cash:
                qty = cash / (px * (1 + BUY_COST))
            if qty <= 0:
                continue
            cash -= qty * px * (1 + BUY_COST)
            trade_notional[t] += qty * px
            pos[j] = dict(ti=t, entry=px, peak=px, qty=qty, ind=ind)
            ind_count[ind] += 1
            slots -= 1
        eq[t] = cash + sum(l["qty"] * float(c[t, j]) for j, l in pos.items())
        pos_counts[t] = len(pos)
    return metrics(eq, br, trade_notional, pos_counts, years=years), eq


def main():
    con = sqlite3.connect(f"file:{MAIN_DIR / 'data/dev.db'}?mode=ro", uri=True)
    tr = pd.read_sql("select * from backtest_trades where backtest_record_id=5", con)
    con.close()
    data = pickle.load(open(CACHE / "market_20210101_20261218.pkl", "rb"))
    feat = proto.prepare_features(data, k=30)
    dates, codes = feat["dates"], list(feat["close"].columns)
    ci = {x: i for i, x in enumerate(codes)}
    o = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    c = feat["close"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    bo = feat["bench"].reindex(dates).to_numpy(dtype=float)
    br = np.zeros(len(dates)); br[1:] = bo[1:] / bo[:-1] - 1.0
    stock_ind = {ci[code]: ind for code, ind in feat["stock_ind"].items() if code in ci}
    tr["dt"] = pd.to_datetime(tr["bar_time"]).dt.normalize()
    tr["ti"] = dates.get_indexer(tr["dt"])
    tr["cj"] = tr["stock_code"].map(ci)
    tr = tr.dropna(subset=["ti", "cj"]).copy()
    tr["ti"] = tr["ti"].astype(int); tr["cj"] = tr["cj"].astype(int)
    bb, sb = {}, {}
    for t, j in zip(tr.loc[tr.trade_type == "BUY", "ti"], tr.loc[tr.trade_type == "BUY", "cj"]):
        bb.setdefault(int(t), []).append(int(j))
    for t, j in zip(tr.loc[tr.trade_type == "SELL", "ti"], tr.loc[tr.trade_type == "SELL", "cj"]):
        sb.setdefault(int(t), []).append(int(j))

    variants = [
        ("V1 原始口径 50仓 全风控", dict(max_pos=50, rule="full")),
        ("V2 集中 30仓 全风控", dict(max_pos=30, rule="full")),
        ("V3 集中 20仓 全风控", dict(max_pos=20, rule="full")),
        ("V4 30仓 固定持有20日", dict(max_pos=30, rule="fixed", N=20)),
        ("V5 50仓 固定持有20日", dict(max_pos=50, rule="fixed", N=20)),
        ("V6 30仓 6%移动+20日时间止损", dict(max_pos=30, rule="trail_time", N=20, trail=0.06)),
        ("V7 50仓 6%移动+20日时间止损+行业<=3", dict(max_pos=50, rule="trail_time", N=20, trail=0.06, ind_cap=3)),
        ("V8 100仓 6%移动+20日时间止损+行业<=3", dict(max_pos=100, rule="trail_time", N=20, trail=0.06, ind_cap=3)),
        ("V9 100仓 固定持有20日+行业<=3", dict(max_pos=100, rule="fixed", N=20, ind_cap=3)),
    ]
    years = (dates[-1] - dates[0]).days / 365.25
    out = {"years": round(years, 4)}
    eqs = {}
    for name, kw in variants:
        m, eq = simulate(o, c, br, bb, sb, stock_ind, years=years, **kw)
        out[name] = m
        eqs[name] = eq
        print(f"{name:<34} ann={m['ann']:>7.4f} ex={m['excess_ann']:>7.4f} "
              f"TE={m['te']:.4f} IR={str(m['ir']):>6} β={m['beta']:.3f} "
              f"MDD={m['mdd']:>7.4f} turn={m['turnover']:.1f} pos={m['avg_pos']:.1f}")

    # 核心-卫星：w 仓位放在无摩擦指数基准（用基准收益代表 ETF 核心），其余放信号链
    mix_out = {}
    for name in ("V1 原始口径 50仓 全风控", "V4 30仓 固定持有20日",
                 "V6 30仓 6%移动+20日时间止损"):
        rs = np.diff(eqs[name]) / eqs[name][:-1]
        for w in (0.3, 0.5, 0.7):
            rmix = (1 - w) * rs + w * br[1:]
            eqmix = np.concatenate([[1.0], np.cumprod(1 + rmix)])
            # 核心部分无换手，卫星换手按 (1-w) 折算
            m = metrics(eqmix, br,
                        np.full(len(dates), out[name]["turnover"] * (1 - w) / TRADING_DAYS),
                        np.full(len(dates), out[name]["avg_pos"]), years=years)
            key = f"{name} + 核心{int(w*100)}%"
            mix_out[key] = m
            print(f"  {key:<42} ann={m['ann']:>7.4f} ex={m['excess_ann']:>7.4f} "
                  f"TE={m['te']:.4f} IR={str(m['ir']):>6} β={m['beta']:.3f} "
                  f"turn={m['turnover']:.1f}")
    out["核心卫星混合"] = mix_out
    (CACHE / "idx_enh_chain_probe.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
