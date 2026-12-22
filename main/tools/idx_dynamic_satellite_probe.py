# -*- coding: utf-8 -*-
"""公式1动态卫星·TQ真实不复权信号 × alpha四种退出模式 试算（只读研究）。

严格按用户设想，纠正此前两处错误：
  1) 信号：直接调 TQ 公式引擎（创懿动量模型，dividend_type=0 不复权），
     见 idx_tq_signal_fetch.py 缓存；不再用复权价自算 MACD。
  2) 持仓：事件驱动增量买入——不固定股票数量，每周有几只信号就买几只；
     未触发退出的旧持仓继续持有，不做每周全持仓等权再平衡。
     买入金额 = min(卫星净值 × 单票占比, 可用现金 / 本次信号只数)。
  3) 卖出：alpha 四种退出模式 live/signal/trailing/hybrid（+ 周线死叉基线）。
  4) 资金平衡：方案A = beta 固定 80% 减半到 40%（卫星 40%）；
     方案B = 信号多/资金不够时再减 beta（卫星 60%/80%/100%）。
     以 beta 权重网格一次给出全貌，并报告卫星现金占用率（是否用满）。

信号日期 T（约 95% 为周一）→ 次一交易日 open 买入（周一信号次日交易）。
风控判定用 close、峰值用 close，与 Portfolio._check_risks_locked 一致。

不接实盘、不改引擎、不改库。
用法: python tools/idx_dynamic_satellite_probe.py [--start 2026-07-06] [--end 2026-12-18] [--tag bear]
"""
from __future__ import annotations

import argparse
import json
import pickle
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

MAIN = Path(__file__).resolve().parents[1]
CACHE = MAIN / "data" / "idx_enh_cache"
DB = MAIN / "data" / "dev.db"
POOL_ID = 577
BUY_COST = 0.00249
SELL_COST = 0.00312
TRADING_DAYS = 252

EXIT_CFG = {
    "live":       dict(sl=0.05, tp=0.45, trail=0.03, tstop=None),
    "signal":     dict(sl=None, tp=None, trail=None, tstop=20),
    "trailing":   dict(sl=None, tp=None, trail=0.03, tstop=None),
    "hybrid":     dict(sl=0.05, tp=0.45, trail=0.03, tstop=20),
    "deathcross": dict(sl=None, tp=None, trail=None, tstop=None, deathcross=True),
}
SIGNAL_COLS = {
    "动量1号_普通金叉": "动量1号",
    "动量2号_强势金叉": "动量2号",
    "动量3号_转强": "动量3号",
    "任一信号并集": None,
}
BETA_GRID = (0.9, 0.8, 0.75, 0.7, 0.6, 0.5, 0.4, 0.2, 0.0)
SLOT_PCT = 0.02  # 单票目标金额 = 卫星净值 × 2%（即约 50 只满仓的资金刻度）


def load_prices(start: str, end: str):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, end, end))]
    ph = ",".join("?" * len(codes))
    df = pd.read_sql_query(
        f"select code,trade_date,open,close from selection_wh_daily "
        f"where code in ({ph}) and trade_date between ? and ? order by code,trade_date",
        con, params=codes + [start, end])
    con.close()
    dates = sorted(set(pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")))
    codes = sorted(df["code"].unique())
    ci = {c: j for j, c in enumerate(codes)}
    di = {d: t for t, d in enumerate(dates)}
    T, M = len(dates), len(codes)
    O = np.full((T, M), np.nan)
    C = np.full((T, M), np.nan)
    for code, g in df.groupby("code"):
        j = ci[code]
        g = g.copy()
        g["d"] = pd.to_datetime(g["trade_date"]).dt.strftime("%Y-%m-%d")
        g = g.set_index("d")
        for row in g.itertuples():
            t = di.get(row.Index)
            if t is not None:
                O[t, j] = row.open
                C[t, j] = row.close
    return codes, dates, O, C


def load_prices_pkl(start: str, end: str, filename: str):
    """从 OHLC 缓存读取日线（按 end 时点 PIT 成分股取列）。"""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    pool = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, end, end))]
    con.close()
    mk = pickle.load(open(CACHE / filename, "rb"))
    op, cl = (mk["Open"], mk["Close"]) if "Open" in mk else (mk["panels"]["Open"], mk["panels"]["Close"])
    idx = op.index[(op.index >= pd.Timestamp(start)) & (op.index <= pd.Timestamp(end))]
    cols = sorted(set(pool) & set(op.columns))
    dates = [d.strftime("%Y-%m-%d") for d in idx]
    O = op.loc[idx, cols].to_numpy(dtype=float)
    C = cl.loc[idx, cols].to_numpy(dtype=float)
    return cols, dates, O, C


def load_prices_none(start: str, end: str):
    """TQ 不复权日线（dividend_type='none'，与回测 exact / selection_wh_daily 同口径）。"""
    return load_prices_pkl(start, end, "ohlc_none_2021_2026.pkl")


def map_signals(sig_cache: dict, codes: list, dates: list, col: str | None):
    """返回 {买入日索引 t: [股票列索引 j]}；信号日次一交易日买入。"""
    di = {d: t for t, d in enumerate(dates)}
    all_dates = np.array(dates)
    buys: dict[int, list[int]] = {}
    ci = {c: j for j, c in enumerate(codes)}
    for code in codes:
        per = sig_cache.get("signals", {}).get(code, {})
        ds = []
        if col is None:
            ds = sorted(set(per.get("动量1号", [])) | set(per.get("动量2号", [])) |
                        set(per.get("动量3号", [])))
        else:
            ds = per.get(col, [])
        for d in ds:
            dt = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            if dt < dates[0] or dt > dates[-1]:
                continue  # 跳过窗口外信号，避免历史信号堆积到 t=0
            k = int(np.searchsorted(all_dates, dt, side="right"))
            if 0 < k < len(all_dates):
                buys.setdefault(k, []).append(ci[code])
    return buys


def weekly_deathcross(C: np.ndarray, dates: list) -> dict:
    """中证500等权代理的周线 DIF 下穿 DEA（仅作 deathcross 基线对照）。

    返回 {交易日索引 t: 全持仓卖出标记列表}；信号来自上一完整周，无未来函数。
    """
    px = pd.DataFrame(C, index=pd.to_datetime(dates))
    ret = px.pct_change().mean(axis=1).fillna(0.0)
    eq = (1 + ret).cumprod()
    wk = eq.resample("W-FRI").last().dropna()
    dif = wk.ewm(span=12, adjust=False).mean() - wk.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    dn = (dif < dea) & (dif.shift(1) >= dea.shift(1))
    dn_weeks = {(d.isocalendar().year, d.isocalendar().week)
                for d in wk.index[dn]}
    all_cols = list(range(C.shape[1]))
    sell_days = {}
    for t, d in enumerate(dates):
        dt = pd.Timestamp(d)
        y, w = dt.isocalendar().year, dt.isocalendar().week
        # 上上完整周（本周首日只用已结束的周线）
        prev = (dt - pd.Timedelta(days=7)).isocalendar()
        if (prev.year, prev.week) in dn_weeks:
            sell_days[t] = all_cols
    return sell_days


def simulate(O: np.ndarray, C: np.ndarray, buys: dict, mode: str,
             slot_pct: float = SLOT_PCT, dn_days: dict | None = None):
    """事件驱动增量买入 + 四种退出模式。返回净值/持仓数/现金占比/换手/事件统计。"""
    T, M = C.shape
    cfg = EXIT_CFG[mode]
    cash, pos = 1.0, {}
    eq = np.ones(T)
    counts = np.zeros(T)
    cash_ratio = np.ones(T)
    turnover = np.zeros(T)
    pending_sell = set()
    n_bought = 0
    n_sell_reason = {"stop_loss": 0, "take_profit": 0, "trailing": 0,
                     "time_stop": 0, "deathcross": 0}
    for t in range(T):
        # 1) 昨日触发退出 -> 今日 open 卖出
        for j in list(pending_sell):
            if j in pos:
                px = O[t, j]
                if np.isfinite(px) and px > 0:
                    cash += pos[j]["qty"] * px * (1 - SELL_COST)
                    turnover[t] += pos[j]["qty"] * px
                    del pos[j]
        pending_sell.clear()
        # 2) 今日买入全部新信号（不固定数量）
        new = [j for j in buys.get(t, []) if j not in pos]
        if new:
            nav = cash + sum(p["qty"] * (C[t - 1, j] if t > 0 and np.isfinite(C[t - 1, j])
                                        else p["entry"]) for j, p in pos.items())
            slot = nav * slot_pct
            per = min(slot, cash / max(len(new), 1))
            for j in new:
                px = O[t, j]
                if not (np.isfinite(px) and px > 0):
                    continue
                qty = per * (1 - BUY_COST) / px
                if qty * px > cash:
                    qty = cash / (px * (1 + BUY_COST))
                if qty <= 0:
                    continue
                cash -= qty * px * (1 + BUY_COST)
                turnover[t] += qty * px
                pos[j] = dict(qty=qty, entry=px, peak=px, buy_t=t)
                n_bought += 1
        # 3) 收盘盯市 + 更新峰值 + 检查退出（只用 close，与引擎一致）
        for j, p in pos.items():
            px = C[t, j]
            if not (np.isfinite(px) and px > 0):
                continue
            p["peak"] = max(p["peak"], px)
            reason = None
            if cfg.get("deathcross") and dn_days and t in dn_days:
                reason = "deathcross"
            elif cfg["sl"] is not None and px <= p["entry"] * (1 - cfg["sl"]):
                reason = "stop_loss"
            elif cfg["tp"] is not None and px >= p["entry"] * (1 + cfg["tp"]):
                reason = "take_profit"
            elif cfg["trail"] is not None and px <= p["peak"] * (1 - cfg["trail"]):
                reason = "trailing"
            elif cfg["tstop"] is not None and t - p["buy_t"] >= cfg["tstop"]:
                reason = "time_stop"
            if reason:
                pending_sell.add(j)
                n_sell_reason[reason] += 1
        mv = sum(p["qty"] * (C[t, j] if np.isfinite(C[t, j]) else p["entry"])
                 for j, p in pos.items())
        eq[t] = cash + mv
        counts[t] = len(pos)
        cash_ratio[t] = cash / eq[t] if eq[t] > 0 else 1.0
    return dict(eq=eq, counts=counts, cash_ratio=cash_ratio, turnover=turnover,
                n_bought=n_bought, sell_reasons=n_sell_reason)


def metrics(eq: np.ndarray, br: np.ndarray, years: float) -> dict:
    r = np.diff(eq) / eq[:-1]
    b = br[1:]
    ann = float(eq[-1] ** (1 / years) - 1)
    bann = float(np.prod(1 + b) ** (1 / years) - 1)
    active = r - b
    te = float(np.std(active, ddof=1) * np.sqrt(TRADING_DAYS)) if len(active) > 1 else 0.0
    beta = float(np.cov(r, b, ddof=1)[0, 1] / np.var(b, ddof=1)) if np.var(b) > 0 else 0.0
    mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
    ae = np.cumprod(1 + active)
    amdd = float((ae / np.maximum.accumulate(ae) - 1).min())
    return dict(ann=round(ann, 4), excess=round(ann - bann, 4),
                te=round(te, 4), ir=round((ann - bann) / te, 3) if te > 1e-9 else None,
                beta=round(beta, 3), mdd=round(mdd, 4),
                active_mdd=round(amdd, 4), cum=round(float(eq[-1] - 1), 4))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-07-06")
    ap.add_argument("--end", default="2026-12-18")
    ap.add_argument("--tag", default="bear")
    ap.add_argument("--slot-pct", default=SLOT_PCT, type=float)
    ap.add_argument("--price-source", choices=("db", "none", "market"), default="db",
                    help="db/none=不复权(回测 exact 口径); market=后复权(仅对照)")
    ap.add_argument("--signal-file", default="tq_momentum_signals.json")
    args = ap.parse_args()

    loader = {"db": load_prices, "none": load_prices_none,
              "market": lambda s, e: load_prices_pkl(s, e, "market_20210101_20261218.pkl")}[args.price_source]
    codes, dates, O, C = loader(args.start, args.end)
    sig_cache = json.loads((CACHE / args.signal_file).read_text(encoding="utf-8"))
    assert sig_cache["dividend_type"] == 0
    mk = pickle.load(open(CACHE / "market_20210101_20261218.pkl", "rb"))
    bench = mk["bench"].copy(); bench.index = pd.to_datetime(bench.index)
    br = np.array([float(bench.get(pd.Timestamp(d), np.nan)) for d in dates])
    br = pd.Series(br).ffill().bfill().to_numpy()
    br_ret = np.zeros(len(dates)); br_ret[1:] = br[1:] / br[:-1] - 1.0
    years = (pd.Timestamp(dates[-1]) - pd.Timestamp(dates[0])).days / 365.25
    dn_days = weekly_deathcross(C, dates)

    print(f"[{args.tag}] {args.start}~{args.end} / {len(dates)}日 / {len(codes)}只 / "
          f"TQ信号不复权 dividend_type=0 / 单票目标={args.slot_pct:.1%}", flush=True)
    print(f"基准 000905 区间涨跌 {br[-1]/br[0]-1:+.2%}\n", flush=True)

    out = {"window": f"{args.start}~{args.end}", "days": len(dates),
           "stocks": len(codes), "years": round(years, 4),
           "dividend_type": 0, "price_source": args.price_source,
           "signal_file": args.signal_file, "slot_pct": args.slot_pct,
           "bench_cum": round(float(br[-1] / br[0] - 1), 4), "signals": {}}
    for sname, col in SIGNAL_COLS.items():
        buys = map_signals(sig_cache, codes, dates, col)
        out["signals"][sname] = {}
        for mode in EXIT_CFG:
            sim = simulate(O, C, buys, mode, slot_pct=args.slot_pct,
                           dn_days=dn_days if mode == "deathcross" else None)
            m = metrics(sim["eq"], br_ret, years)
            m.update(avg_hold=round(float(sim["counts"].mean()), 1),
                     max_hold=int(sim["counts"].max()),
                     cash_pct=round(float(sim["cash_ratio"].mean()), 3),
                     n_bought=sim["n_bought"], sell_reasons=sim["sell_reasons"])
            out["signals"][sname][mode] = m
            print(f"  {sname:<16} {mode:<10} 卫星累={m['cum']:+.2%} 超={m['excess']:+.2%} "
                  f"TE={m['te']:.3f} IR={str(m['ir']):>6} β={m['beta']:.2f} "
                  f"MDD={m['mdd']:+.2%} 持仓={m['avg_hold']:.0f}/{m['max_hold']} "
                  f"现金={m['cash_pct']:.0%} 买{sim['n_bought']}笔", flush=True)

    # 核心-卫星 beta 网格（选任一信号 + hybrid，与线上配置同构）
    print("\n[资金平衡 beta 网格] 卫星=任一信号 + hybrid", flush=True)
    buys = map_signals(sig_cache, codes, dates, None)
    sat = simulate(O, C, buys, "hybrid", slot_pct=args.slot_pct)
    r_sat = np.diff(sat["eq"]) / sat["eq"][:-1]
    mix = {}
    for w in BETA_GRID:
        r = w * br_ret[1:] + (1 - w) * r_sat
        eq = np.concatenate([[1.0], np.cumprod(1 + r)])
        m = metrics(eq, br_ret, years)
        mix[f"beta{int(w*100)}"] = m
        print(f"  beta={w:.0%} (卫星{1-w:.0%}): 组合累={m['cum']:+.2%} 超={m['excess']:+.2%} "
              f"TE={m['te']:.3f} IR={str(m['ir']):>6} β={m['beta']:.2f} MDD={m['mdd']:+.2%}",
              flush=True)
    out["mix"] = mix
    dest = CACHE / f"idx_dynamic_satellite_tq_{args.tag}.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入 {dest}", flush=True)


if __name__ == "__main__":
    main()
