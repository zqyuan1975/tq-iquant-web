"""核心腿择时探针·公式1（周线MACD金叉转强版），只读研究。

用公式1逻辑在 512500 代理（中证500成分等权指数）上判断多空切换：
  金叉 = 周DIF上穿周DEA；死叉 = 周DIF下穿周DEA；转强 = 金叉后DIF从-0.12下方上穿-0.12且周MACD>0。
严格无未来函数：日线T用「上一完整周」的周线状态。

回答三个问题：
1) 切换频率/滞后（慢变量验证）：金叉死叉次数、每次空头持续天数；
2) 大盘转空期间，成分股自身「由空转多」(自己的周DIF金叉) 的数量分布 -> 减配资金能否用完；
3) 减配 X% 均分给这些股的单票占比。

用法: python tools/idx_core_timing_probe_v1.py [--start 2024-01-01] [--end 2025-06-30]
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

DB = Path("data/dev.db")
POOL_ID = 577


def weekly_macd(close_daily: pd.Series) -> pd.DataFrame:
    """日线收盘聚合成周线，算MACD(12,26,9)，返回周线状态表。"""
    s = close_daily.copy()
    s.index = pd.to_datetime(s.index)
    wk = s.resample("W-FRI").last().dropna()
    ema12 = wk.ewm(span=12, adjust=False).mean()
    ema26 = wk.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    macd = (dif - dea) * 2
    cross_up = (dif > dea) & (dif.shift(1) <= dea.shift(1))
    cross_dn = (dif < dea) & (dif.shift(1) >= dea.shift(1))
    # 转强：金叉后最低DIF<-0.12，DIF上穿-0.12，MACD>0
    jc_idx = dif.index[cross_up]
    low_since = pd.Series(index=dif.index, dtype=float)
    last_jc = None
    for d, v in dif.items():
        if cross_up.loc[d]:
            last_jc = d
        if last_jc is not None:
            low_since[d] = dif.loc[last_jc:d].min()
        else:
            low_since[d] = np.nan
    turn_strong = (dif > -0.12) & (dif.shift(1) <= -0.12) & (low_since < -0.12) & (macd > 0)
    out = pd.DataFrame({"dif": dif, "dea": dea, "macd": macd,
                        "cross_up": cross_up, "cross_dn": cross_dn,
                        "turn_strong": turn_strong})
    return out


def weekly_state(w: pd.DataFrame, mode: str = "macd") -> pd.Series:
    """周线多空状态：金叉后持有多头直到死叉(mode=macd)；或转强确认后持有(turn_strong)。"""
    up = pd.Series(index=w.index, dtype=object)
    cur = False
    for d in w.index:
        if w.loc[d, "cross_up"] or (mode == "turn_strong" and w.loc[d, "turn_strong"]):
            cur = True
        if w.loc[d, "cross_dn"]:
            cur = False
        up[d] = cur
    return up.astype(bool)


def map_to_daily(w_state: pd.Series, daily_index: pd.DatetimeIndex) -> pd.Series:
    """日线T用上一完整周状态（无未来函数）。"""
    shifted = w_state.shift(1)
    out = pd.Series(index=daily_index, dtype=object)
    for d in daily_index:
        prev_week = d - pd.Timedelta(days=7)
        avail = shifted.index[shifted.index <= prev_week]
        out[d] = shifted.loc[avail[-1]] if len(avail) else np.nan
    return out.astype(float)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2025-06-30")
    ap.add_argument("--warmup-start", default="2023-06-01")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, args.end, args.start))]
    ph = ",".join("?" * len(codes))
    df = pd.read_sql_query(
        f"select code,trade_date,close from selection_wh_daily "
        f"where code in ({ph}) and trade_date between ? and ? order by code,trade_date",
        con, params=codes + [args.warmup_start, args.end])
    con.close()

    # 等权指数：每日成分收益均值累乘
    daily_ret = df.groupby("trade_date")["close"].apply(lambda s: np.nan).copy()
    rets = {}
    for code, g in df.groupby("code"):
        g = g.drop_duplicates("trade_date").set_index("trade_date").sort_index()
        rets[code] = g["close"].pct_change()
    all_dates = sorted(df["trade_date"].unique())
    lvl, eq = 1.0, {}
    for d in all_dates:
        rr = [rets[c].get(d, np.nan) for c in rets]
        rr = [x for x in rr if np.isfinite(x)]
        if rr:
            lvl *= (1 + np.mean(rr))
        eq[d] = lvl
    eqs = pd.Series(eq).sort_index()
    eqs.index = pd.to_datetime(eqs.index)

    w = weekly_macd(eqs)
    w_state = weekly_state(w, mode="macd")
    daily_index = eqs.index[eqs.index >= pd.Timestamp(args.start)]
    state = map_to_daily(w_state, daily_index).astype(bool)

    jc = int(w["cross_up"][w.index >= pd.Timestamp(args.start)].sum())
    jd = int(w["cross_dn"][w.index >= pd.Timestamp(args.start)].sum())
    print(f"[等权代理·公式1] 区间金叉 {jc} 次 / 死叉 {jd} 次 / "
          f"多头占比 {state.mean():.1%} / 空头 {int((~state).sum())}/{len(state)} 日")

    # 每次空头段长度
    segs = []
    cur = 0
    for s in state:
        if not s:
            cur += 1
        elif cur:
            segs.append(cur); cur = 0
    if cur:
        segs.append(cur)
    if segs:
        print(f"  空头段长度(交易日): 中位 {np.median(segs):.0f} / 最长 {max(segs)} / 段数 {len(segs)}")

    # 成分股自身周线金叉=由空转多；统计大盘空头期间每日金叉只数
    comp_up = {}
    for code in rets:
        r = rets[code].dropna()
        if len(r) < 200:
            continue
        px = (1 + r).cumprod()
        cw = weekly_macd(px)
        cst = weekly_state(cw, mode="macd")
        prev = cst.shift(1).fillna(False)
        flip = cst & (~prev)  # 新金叉
        for d in cw.index[cw.index >= pd.Timestamp(args.start)]:
            if flip.get(d, False):
                comp_up[d] = comp_up.get(d, 0) + 1

    bear_flips = [comp_up.get(d, 0) for d in state.index if not state.loc[d]]
    nz = [x for x in bear_flips if x > 0]
    print(f"  大盘空头期间 有成分金叉(由空转多)的交易日 {len(nz)}/{len(bear_flips)} "
          f"({len(nz)/max(len(bear_flips),1):.1%})")
    if nz:
        a = np.array(nz)
        print(f"  每日由空转多只数: p10={np.percentile(a,10):.0f} p50={np.median(a):.0f} "
              f"p75={np.percentile(a,75):.0f} max={a.max():.0f}")
        med = np.median(a)
        for pct in (0.05, 0.10, 0.15, 0.20):
            print(f"    减配{pct:.0%}均分{med:.0f}只 → 单票{pct/med:.2%}")


if __name__ == "__main__":
    main()
