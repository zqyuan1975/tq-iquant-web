"""公式1·当前500成分在区间内的『可买入』数量统计（只读研究）。

背景：512500 周线死叉(多转空)发生于 2026-07-06，持续至今。
在核心腿择时增强设想里，减配资金拟买「同期由空转多」的成分股。
本脚本对当前500成分逐只套用公式1(周线MACD金叉转强版)判定：
  - 金叉    = 周DIF上穿周DEA
  - 转强信号 = 金叉后最低DIF<-0.12，DIF上穿-0.12 且 周MACD>0
  - 强势金叉 = 金叉且周DIF>=-0.12
统计区间 2026-07-06~今 内：
  1) 区间内出现过金叉/转强的成分股数量（曾可买入）
  2) 截至最新周仍处于多头(金叉后未死叉)的成分股数量（当前可持有）
  3) 各信号触发的日子与当日只数分布
严格无未来函数：日线T用上一完整周状态。

用法: python tools/idx_buy_pool_probe.py [--start 2026-07-06] [--end 2026-12-22]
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
    # 转强信号：金叉后最低DIF<-0.12，DIF上穿-0.12，MACD>0
    low_since = pd.Series(index=dif.index, dtype=float)
    last_jc = None
    for d, v in dif.items():
        if cross_up.loc[d]:
            last_jc = d
        low_since[d] = dif.loc[last_jc:d].min() if last_jc is not None else np.nan
    turn_strong = ((dif > -0.12) & (dif.shift(1) <= -0.12) &
                   (low_since < -0.12) & (macd > 0))
    strong_jc = cross_up & (dif >= -0.12)
    return pd.DataFrame({"dif": dif, "dea": dea, "macd": macd,
                         "cross_up": cross_up, "cross_dn": cross_dn,
                         "turn_strong": turn_strong, "strong_jc": strong_jc})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-07-06")
    ap.add_argument("--end", default="2026-12-22")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, args.end, args.end))]
    ph = ",".join("?" * len(codes))
    # 预热从 2025-01 起（周线26周EMA需约半年）
    df = pd.read_sql_query(
        f"select code,trade_date,close from selection_wh_daily "
        f"where code in ({ph}) and trade_date between ? and ? order by code,trade_date",
        con, params=codes + ["2025-01-01", args.end])
    con.close()
    print(f"当前成分 {len(codes)} 只 / 取数样本 {df.code.nunique()} 只")

    start_ts, end_ts = pd.Timestamp(args.start), pd.Timestamp(args.end)
    jc_codes, ts_codes, sj_codes, hold_codes = set(), set(), set(), set()
    daily_jc, daily_ts = {}, {}
    n_valid = 0

    for code, g in df.groupby("code"):
        g = g.drop_duplicates("trade_date").set_index("trade_date").sort_index()
        if len(g) < 150:
            continue
        n_valid += 1
        w = weekly_macd(g["close"])
        seg = w[(w.index >= start_ts - pd.Timedelta(days=7)) & (w.index <= end_ts)]
        if seg.empty:
            continue
        if seg["cross_up"].any():
            jc_codes.add(code)
            for d in seg.index[seg["cross_up"]]:
                daily_jc[d] = daily_jc.get(d, 0) + 1
        if seg["turn_strong"].any():
            ts_codes.add(code)
            for d in seg.index[seg["turn_strong"]]:
                daily_ts[d] = daily_ts.get(d, 0) + 1
        if seg["strong_jc"].any():
            sj_codes.add(code)
        # 当前状态：区间内最后一次信号是否为金叉(未死叉)
        last_signal = None
        for d in seg.index:
            if seg.loc[d, "cross_up"]:
                last_signal = "up"
            elif seg.loc[d, "cross_dn"]:
                last_signal = "dn"
        if last_signal == "up":
            hold_codes.add(code)

    print(f"有效样本 {n_valid} 只\n")
    print(f"【曾可买入】区间内出现过金叉的成分股: {len(jc_codes)} 只 ({len(jc_codes)/n_valid:.1%})")
    print(f"  其中强势金叉(DIF>=-0.12): {len(sj_codes)} 只")
    print(f"  出现转强信号(突破-0.12): {len(ts_codes)} 只")
    print(f"【当前可持有】截至最新周仍处多头(金叉后未死叉): {len(hold_codes)} 只 ({len(hold_codes)/n_valid:.1%})")

    if daily_jc:
        s = pd.Series(daily_jc).sort_index()
        print(f"\n金叉触发周分布(共{int(s.sum())}次, {len(s)}个周):")
        print(f"  单周金叉只数 中位={s.median():.0f} 最大={s.max():.0f} "
              f"p75={s.quantile(.75):.0f}")
        print("  最近6周:", [(str(d.date()), int(v)) for d, v in s.tail(6).items()])
    if daily_ts:
        s = pd.Series(daily_ts).sort_index()
        print(f"转强信号周分布(共{int(s.sum())}次, {len(s)}个周):")
        print("  最近6周:", [(str(d.date()), int(v)) for d, v in s.tail(6).items()])


if __name__ == "__main__":
    main()
