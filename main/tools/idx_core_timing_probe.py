"""核心腿择时增强可行性探针（只读研究，不接入引擎）。

用公式2「多空趋势判断」的方向逻辑，在中证500池(577)成分股上复现：
1) 大盘(成分等权代理)多空状态切换频率与持续天数；
2) 大盘「多转空」区间内，池内自身「由空转多」的成分股每日数量分布；
3) 减配资金X%按这些股均分时的单票占组合比例，与容量上限对照。

用法: python tools/idx_core_timing_probe.py [--start 2024-01-01] [--end 2025-06-30]
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

DB = Path("data/dev.db")
POOL_ID = 577


def ma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def count_true(s: pd.Series, n: int) -> pd.Series:
    return s.astype(int).rolling(n, min_periods=n).sum()


def direction(c: pd.DataFrame) -> pd.DataFrame:
    """公式2方向判断(UP_ENH/DOWN_ENH)，向量化。"""
    C, O, H, L = c["close"], c["open"], c["high"], c["low"]
    AO = ma(C, 26).round(2)
    AH = (ma(C, 26) * 1.006).round(2)
    AL = (ma(C, 26) * 0.994).round(2)
    BO = ma(C, 55).round(2)
    ZO = ma(C, 144).round(2)
    CO = ma(C, 288).round(2)
    CH = (ma(C, 288) * 1.006).round(2)
    CL = (ma(C, 288) * 0.994).round(2)

    AVGP = (C + O + H + L) / 4
    MAVGP = ma(AVGP, 26)
    SIGNAL = np.where(C >= MAVGP, 1, np.where(C < MAVGP, -1, 0))
    S = pd.Series(SIGNAL, index=c.index).rolling(3, min_periods=3).mean().apply(np.sign)
    S3 = S < 0

    WO = ma(C, 13).round()
    JD = np.arctan((WO / WO.shift(1) - 1) * 100) * 180 / np.pi
    S1_ENH = (JD > 10) & (S > 0) & (S.shift(1) < 0)
    S2 = (JD < -10) & (S > 0) & (S.shift(1) < 0)

    D_ENH = (AH >= AH.shift(1)) & ((C > AH) | (C.shift(1) > AH.shift(1))) & (~S3)
    E = C < AL
    Q = (count_true(C.shift(1) >= AH.shift(1), 5) == 5) & (L > AL) & (L <= AH)
    I = (count_true(C.shift(1) >= CO.shift(1), 5) == 0) & (H > CL) & (H <= CH)

    M_IN = S1_ENH | S2 | D_ENH | Q
    M_OUT = S3 | E | I
    M_NOW = np.where(M_IN, 1, np.where(M_OUT, -1, 0))
    M_NOW = pd.Series(M_NOW, index=c.index)
    T_M = M_NOW.where(M_NOW != 0).ffill()
    M1 = M_NOW.where(M_NOW != 0, T_M).fillna(0)

    JJ = (count_true(C.shift(1) < AH.shift(1), 5) == 5) & (AO < BO) & (BO < ZO) & (ZO < CO) & (C > BO)
    M = M1.mask(JJ, 2)
    out = pd.DataFrame(index=c.index)
    out["up"] = M.isin([1, 2])
    out["down"] = M == -1
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2025-06-30")
    ap.add_argument("--warmup-start", default="2023-12-01")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, args.end, args.start))]
    ph = ",".join("?" * len(codes))
    df = pd.read_sql_query(
        f"select code,trade_date,open,high,low,close from selection_wh_daily "
        f"where code in ({ph}) and trade_date between ? and ? order by code,trade_date",
        con, params=codes + [args.warmup_start, args.end])
    con.close()

    panels = {}
    for code, g in df.groupby("code"):
        g = g.drop_duplicates("trade_date").set_index("trade_date").sort_index()
        if len(g) >= 300:
            panels[code] = direction(g)
    print(f"成分股有效样本 {len(panels)} 只 / 池内 {len(codes)} 只")

    dates = sorted({d for p in panels.values() for d in p.index})
    up_cnt, dn_cnt = {}, {}
    rets = {}
    for code, p in panels.items():
        g = df[df.code == code].drop_duplicates("trade_date").set_index("trade_date").sort_index()
        r = g.close.pct_change()
        for d in p.index:
            up_cnt[d] = up_cnt.get(d, 0) + int(p.loc[d, "up"])
            dn_cnt[d] = dn_cnt.get(d, 0) + int(p.loc[d, "down"])
        for d, v in r.items():
            rets.setdefault(d, []).append(v)

    # 等权beta代理指数（有预热期，公式2可直接判断）
    idx, eq = [], []
    lvl = 1.0
    for d in dates:
        rr = [x for x in rets.get(d, []) if np.isfinite(x)]
        if rr:
            lvl *= (1 + np.mean(rr))
        idx.append(d); eq.append(lvl)
    eqs = pd.Series(eq, index=pd.to_datetime(idx))
    beta = pd.DataFrame({"close": eqs, "open": eqs, "high": eqs, "low": eqs})
    bdir = direction(beta)
    raw_up = bdir["up"].where(bdir["up"], np.where(bdir["down"], False, np.nan)).ffill()
    # 只保留分析区间
    mask = (beta.index >= pd.Timestamp(args.start))
    state = raw_up[mask]
    sw = state.ne(state.shift(1)) & state.notna()
    bear_days = int((~state).sum())
    print(f"大盘(等权代理·公式2) 多头占比 {state.mean():.1%} / 空头天数 {bear_days}/{len(state)} / 状态切换 {int(sw.sum())} 次")

    # 成分「由空转多」：昨日 down 今日 up
    flip_up = {}
    for code, p in panels.items():
        prev_down = p["down"].shift(1).fillna(False)
        flip = p["up"] & prev_down
        for d in p.index[flip]:
            flip_up[d] = flip_up.get(d, 0) + 1

    bear_flips = [flip_up.get(pd.Timestamp(d), 0) for d in state.index if not state.loc[d]]
    bear_flips = [x for x in bear_flips if x > 0]
    if bear_flips:
        arr = np.array(bear_flips)
        print(f"大盘转空期间 有『由空转多』成分股的交易日 {len(arr)} 天 "
              f"(占空头日的 {len(arr)/max(bear_days,1):.1%})")
        print(f"  每日由空转多只数: p10={np.percentile(arr,10):.0f} "
              f"p50={np.median(arr):.0f} p75={np.percentile(arr,75):.0f} max={arr.max():.0f}")
        med = np.median(arr)
        for pct in (0.05, 0.10, 0.15, 0.20):
            print(f"  若减配组合 {pct:.0%} 均分给 {med:.0f} 只 → 单票 {pct/med:.2%} 组合")
    else:
        print("大盘转空期间几乎没有『由空转多』成分股 -> 减配资金无处可投")


if __name__ == "__main__":
    main()
