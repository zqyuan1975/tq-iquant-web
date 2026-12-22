"""公式1核心腿择时·动态轮换回测（只读研究）。

验证用户设想的完整资金闭环（512500空头期内）：
  - 个股周DIF金叉(由空转多) -> 买入
  - 个股周DIF死叉(由多转空) -> 卖出（执行风控/退出信号）
  - 资金滚动投向新金叉标的，不闲置
  - 等权持有，无未来函数(日线T用上一完整周状态)

对比：
  A) 动态多头组合(全部金叉后未死叉)
  B) 强势多头组合(DIF在自身历史分位>=50 的金叉后未死叉)
  C) 基准：全部500成分等权买入持有

区间 2026-07-06~2026-12-22（512500周线死叉持续期）。

用法: python tools/idx_rotation_probe.py
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

DB = Path("data/dev.db")
POOL_ID = 577
START, END = "2026-07-06", "2026-12-22"
WARMUP = "2025-01-01"


def weekly_macd(close: pd.Series) -> pd.DataFrame:
    s = close.copy(); s.index = pd.to_datetime(s.index)
    wk = s.resample("W-FRI").last().dropna()
    dif = wk.ewm(span=12, adjust=False).mean() - wk.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    up = (dif > dea) & (dif.shift(1) <= dea.shift(1))
    dn = (dif < dea) & (dif.shift(1) >= dea.shift(1))
    return pd.DataFrame({"dif": dif, "up": up, "dn": dn})


def daily_state(w: pd.DataFrame, daily_idx: pd.DatetimeIndex, strong: bool = False):
    """周线状态映射到日线(上一完整周)，返回多头布尔Series。
    strong=True 时要求金叉且DIF处于预热期历史中位数以上(脱离底部)。"""
    st = pd.Series(index=w.index, dtype=object)
    cur = 0.0
    dif_med = w["dif"].median()
    for d in w.index:
        if w.loc[d, "up"] and (not strong or w.loc[d, "dif"] >= dif_med):
            cur = 1.0
        elif w.loc[d, "dn"]:
            cur = 0.0
        st[d] = cur
    out = pd.Series(index=daily_idx, dtype=float)
    for d in daily_idx:
        prev = d - pd.Timedelta(days=7)
        avail = st.index[st.index <= prev]
        out[d] = st.loc[avail[-1]] if len(avail) else np.nan
    return out


def main() -> None:
    con = sqlite3.connect(DB)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, END, END))]
    ph = ",".join("?" * len(codes))
    df = pd.read_sql_query(
        f"select code,trade_date,close from selection_wh_daily "
        f"where code in ({ph}) and trade_date between ? and ? order by code,trade_date",
        con, params=codes + [WARMUP, END])
    con.close()

    close_panel, state_all, state_strong = {}, {}, {}
    for code, g in df.groupby("code"):
        g = g.drop_duplicates("trade_date").set_index("trade_date").sort_index()
        if len(g) < 300:
            continue
        px = g["close"].copy()
        px.index = pd.to_datetime(px.index)
        close_panel[code] = px
        w = weekly_macd(px)
        state_all[code] = daily_state(w, px.index, strong=False)
        state_strong[code] = daily_state(w, px.index, strong=True)

    dates = pd.date_range(START, END, freq="B")
    dates = [d for d in dates if d in next(iter(state_all.values())).index]
    rets = {c: px.pct_change() for c, px in close_panel.items()}

    rows = []
    for d in dates:
        base_codes = list(rets.keys())
        def avg_ret(states):
            codes = [c for c in states if states[c].get(d, np.nan) == 1.0]
            rr = [rets[c].get(d, np.nan) for c in codes]
            rr = [x for x in rr if np.isfinite(x)]
            return (np.mean(rr) if rr else 0.0), len(codes)
        r_up, n_up = avg_ret(state_all)
        r_st, n_st = avg_ret(state_strong)
        r_base = np.mean([x for x in (rets[c].get(d, np.nan) for c in base_codes) if np.isfinite(x)])
        rows.append({"date": d, "n_up": n_up, "n_st": n_st, "r_up": r_up, "r_st": r_st, "r_base": r_base})
    r = pd.DataFrame(rows).dropna()

    for label, col, cnt in [("动态多头(A·全部金叉)", "r_up", "n_up"),
                            ("动态多头(B·强势金叉)", "r_st", "n_st"),
                            ("全成分买入持有(C)", "r_base", None)]:
        eq = (1 + r[col]).cumprod()
        tot = eq.iloc[-1] - 1
        mdd = (eq / eq.cummax() - 1).min()
        cnt_s = f" / 日均持仓 {r[cnt].mean():.0f}只" if cnt else ""
        print(f"{label}: 总收益 {tot:+.2%} / 回撤 {mdd:.2%}{cnt_s}")
    for label, col in [("A", "r_up"), ("B", "r_st")]:
        ex = (1 + r[col]).cumprod() / (1 + r["r_base"]).cumprod() - 1
        print(f"{label} vs 全成分超额: {ex.iloc[-1]:+.2%} / 超额日胜率 {(ex.diff()>0).mean():.1%}")
    print(f"A持仓 p50={r.n_up.median():.0f} / B持仓 p50={r.n_st.median():.0f}")
    print("最近5日 A/B持仓:", [(str(x["date"].date()), int(x["n_up"]), int(x["n_st"])) for _, x in r.tail(5).iterrows()])


if __name__ == "__main__":
    main()
