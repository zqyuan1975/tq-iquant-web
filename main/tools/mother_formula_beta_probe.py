# -*- coding: utf-8 -*-
"""母公式 beta 能力与指增因子属性离线验证（只读，不接实盘/不改看板内核）。

对象：
- 动量模型（事件型单点信号）：动量1号普通金叉 / 动量2号强势金叉 / 动量3号转强
- 母公式（多空趋势判别）：周线 MACD(12,26,9) 的 DIF/DEA/MACD，
  强多 MACD>0 & DIF>0.10 / 过渡 MACD>0 & -0.12<=DIF<=0.10 / 空头 MACD<0

与平台口径一致：
- 系统公式 MACD: DIF=EMA(C,12)-EMA(C,26); DEA=EMA(DIF,9); MACD=(DIF-DEA)*2
  （backtest_service._SYSTEM_FORMULA_SOURCES，EMA=ewm(span,adjust=False)）
- formulas.no_leak_cross=0 → _align_cross 默认 TDX 语义：日线取所属周整根终值
  （周内含未来引用）。本脚本同时给出严格 PIT（仅用上一根已完成周线）对照。

数据：复用 idx_enh_pit_prototype 缓存（中证500 PIT 成分、后复权日线、基准/行业指数）。
成交：信号日收盘判定 → 次日开盘成交；买入 5bp / 卖出 15bp。
"""
from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MAIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import idx_enh_pit_prototype as proto

TRADING_DAYS = 252
BUY_COST = 0.0005
SELL_COST = 0.0015
WARMUP_DAYS = 60  # 跳过 EMA 预热段


def _ema(s: pd.DataFrame, span: int) -> pd.DataFrame:
    return s.ewm(span=span, adjust=False).mean()


def weekly_macd(close: pd.DataFrame):
    """周线 MACD(12,26,9) 与事件线，完全按母公式/动量模型口径。"""
    wc = close.resample("W-FRI").last()
    e12 = _ema(wc, 12)
    e26 = _ema(wc, 26)
    dif = e12 - e26
    dea = _ema(dif, 9)
    macd = (dif - dea) * 2.0
    D = dif.to_numpy(dtype=float)
    E = dea.to_numpy(dtype=float)
    M = macd.to_numpy(dtype=float)
    W, N = D.shape
    prev_D = np.vstack([np.full((1, N), np.nan), D[:-1]])
    prev_E = np.vstack([np.full((1, N), np.nan), E[:-1]])

    gold = (D > E) & (prev_D <= prev_E)
    m1 = gold & (D < -0.12)                       # 动量1号 普通金叉
    m2 = gold & (D >= -0.12)                      # 动量2号 强势金叉

    # BARSLAST(金叉) 与 LLV(周DIF, 金叉后周期数+1)
    barslast = np.full((W, N), np.nan)
    min_dif = np.full((W, N), np.nan)
    last_g = np.full(N, -1, dtype=int)
    cur_min = np.full(N, np.nan)
    for i in range(W):
        last_g = np.where(gold[i], i, last_g)
        cur_min = np.where(gold[i], D[i], np.minimum(cur_min, D[i]))
        barslast[i] = np.where(last_g >= 0, i - last_g, np.nan)
        min_dif[i] = cur_min
    m3 = ((barslast > 0) & (min_dif < -0.12)
          & (D > -0.12) & (prev_D <= -0.12) & (M > 0))  # 动量3号 转强

    # 母公式柱体着色四态：2 强多 / 1 过渡 / 0 空头 / -1 未着色缺口(MACD>0但DIF<-0.12)
    state = np.full((W, N), -1, dtype=np.int8)
    state[M < 0] = 0
    state[(M > 0) & (D >= -0.12) & (D <= 0.10)] = 1
    state[(M > 0) & (D > 0.10)] = 2
    state[np.isnan(D)] = -9

    cols = close.columns
    idx = wc.index
    return dict(
        w_index=idx, codes=list(cols),
        dif=pd.DataFrame(D, index=idx, columns=cols),
        dea=pd.DataFrame(E, index=idx, columns=cols),
        macd=pd.DataFrame(M, index=idx, columns=cols),
        state=pd.DataFrame(state, index=idx, columns=cols),
        m1=pd.DataFrame(m1, index=idx, columns=cols),
        m2=pd.DataFrame(m2, index=idx, columns=cols),
        m3=pd.DataFrame(m3, index=idx, columns=cols),
    )


def align_to_daily(w_frame: pd.DataFrame, dates: pd.DatetimeIndex,
                   mode: str) -> np.ndarray:
    """把周线序列折回日线。tdx=所属周终值(平台 no_leak_cross=0)；pit=上一已完成周。"""
    w_index = w_frame.index
    fri = dates + pd.to_timedelta(4 - dates.weekday, unit="D")
    pos = w_index.get_indexer(fri)
    if mode == "pit":
        pos = pos - 1
    elif mode != "tdx":
        raise ValueError(mode)
    arr = w_frame.to_numpy(dtype=float)
    out = np.full((len(dates), arr.shape[1]), np.nan, dtype=float)
    ok = pos >= 0
    out[ok] = arr[pos[ok]]
    return out


def metrics(name: str, ret: np.ndarray, bench_ret: np.ndarray,
            pos_series: np.ndarray | None = None) -> dict:
    ret = np.asarray(ret, dtype=float)
    bench_ret = np.asarray(bench_ret, dtype=float)
    years = len(ret) / TRADING_DAYS
    eq = np.cumprod(1.0 + ret)
    beq = np.cumprod(1.0 + bench_ret)
    mdd = float((eq / np.maximum.accumulate(eq) - 1.0).min())
    bmdd = float((beq / np.maximum.accumulate(beq) - 1.0).min())
    ann = float(eq[-1] ** (1.0 / years) - 1.0)
    bann = float(beq[-1] ** (1.0 / years) - 1.0)
    vol = float(np.std(ret, ddof=1) * np.sqrt(TRADING_DAYS))
    up = bench_ret > 1e-8
    dn = bench_ret < -1e-8
    up_cap = float(ret[up].mean() / bench_ret[up].mean()) if up.any() else np.nan
    dn_cap = float(ret[dn].mean() / bench_ret[dn].mean()) if dn.any() else np.nan
    active = ret - bench_ret
    te = float(np.std(active, ddof=1) * np.sqrt(TRADING_DAYS))
    d = dict(
        name=name, ann_ret=round(ann, 4), bench_ann=round(bann, 4),
        vol=round(vol, 4), max_dd=round(mdd, 4), bench_max_dd=round(bmdd, 4),
        calmar=round(ann / abs(mdd), 3) if mdd < 0 else None,
        up_capture=round(up_cap, 3) if np.isfinite(up_cap) else None,
        dn_capture=round(dn_cap, 3) if np.isfinite(dn_cap) else None,
        win_rate=round(float((ret > 0).mean()), 4),
        te=round(te, 4), ir=round((ann - bann) / te, 3) if te > 1e-9 else 0.0,
    )
    if pos_series is not None:
        d["avg_pos"] = round(float(np.mean(pos_series)), 3)
        d["switches"] = int((np.diff(np.round(pos_series, 6)) != 0).sum())
    return d


def o2o_ret(prices: pd.Series | np.ndarray) -> np.ndarray:
    """t 日收益 = open[t+1]/open[t]-1（t 日收盘决策、t+1 开盘成交）。"""
    p = np.asarray(prices, dtype=float)
    r = np.zeros(len(p), dtype=float)
    r[:-1] = p[1:] / np.where(p[:-1] > 0, p[:-1], np.nan) - 1.0
    return np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=0.0)


def benchmark_timing(dates, bench_open, state_bench: np.ndarray,
                     breadth: np.ndarray) -> dict:
    """母公式作为 beta 择时器：基准自身状态 / 成分股广度 / 随机对照。"""
    br = o2o_ret(bench_open)
    s = state_bench  # 已按 pit 口径折回，t 日可见
    T = len(dates)
    # 决策在 t 日收盘 → 作用于 t 日收益槽（t+1 开盘进出）
    prev_s = np.concatenate([[s[0]], s[:-1]])
    pos_map = {
        "B0 始终满仓": np.ones(T),
        "T1 多头满仓/空头空仓": np.where(prev_s >= 1, 1.0, 0.0),
        "T2 强多满仓/过渡半仓/空头空仓":
            np.where(prev_s == 2, 1.0, np.where(prev_s == 1, 0.5, 0.0)),
        "T3 仅强多满仓/其余半仓": np.where(prev_s == 2, 1.0, 0.5),
        "T4 避未着色缺口与空头": np.where(prev_s >= 1, 1.0, 0.5),
    }
    out = []
    for name, pos in pos_map.items():
        cost = np.abs(np.diff(np.concatenate([[0.0], pos]))) * np.where(
            np.diff(np.concatenate([[0.0], pos])) > 0, BUY_COST, SELL_COST)
        r = pos * br - cost
        out.append(metrics(name, r, br, pos))
    # 广度择时：PIT 成分中 state>=1 的占比
    b = np.where(np.isnan(breadth), 0.5, breadth)
    pb = np.concatenate([[b[0]], b[:-1]])
    breadth_map = {
        "Breadth>=0.5 满仓否则空仓": np.where(pb >= 0.50, 1.0, 0.0),
        "Breadth>=0.6 满仓/0.4-0.6半仓": np.where(pb >= 0.60, 1.0,
                                          np.where(pb >= 0.40, 0.5, 0.0)),
        "Breadth 线性映射[0.2,0.8]": np.clip((pb - 0.2) / 0.6, 0.0, 1.0),
    }
    for name, pos in breadth_map.items():
        cost = np.abs(np.diff(np.concatenate([[0.0], pos]))) * np.where(
            np.diff(np.concatenate([[0.0], pos])) > 0, BUY_COST, SELL_COST)
        out.append(metrics(name, pos * br - cost, br, pos))
    # 随机对照：与 T1 相同平均仓位、相近切换频率
    rng = np.random.default_rng(20261222)
    target = np.where(prev_s >= 1, 1.0, 0.0)
    n_switch = int((np.diff(target) != 0).sum())
    fake = np.zeros(T)
    cur = 0.0
    switch_pos = np.sort(rng.choice(np.arange(5, T - 1), size=min(n_switch, T - 6),
                                    replace=False))
    for p in switch_pos:
        cur = 1.0 - cur
        fake[p:] = cur
    cost = np.abs(np.diff(np.concatenate([[0.0], fake]))) * np.where(
        np.diff(np.concatenate([[0.0], fake])) > 0, BUY_COST, SELL_COST)
    out.append(metrics("RC 随机同频同仓位", fake * br - cost, br, fake))
    # 前后半段稳定性（T1）
    half = T // 2
    pos = target
    cost = np.abs(np.diff(np.concatenate([[0.0], pos]))) * np.where(
        np.diff(np.concatenate([[0.0], pos])) > 0, BUY_COST, SELL_COST)
    r = pos * br - cost
    out.append(metrics("T1 前半段", r[:half], br[:half], pos[:half]))
    out.append(metrics("T1 后半段", r[half:], br[half:], pos[half:]))
    return {"timing": out}


def event_study(feat: dict, wm: dict, dates, codes, mask,
                daily_state_tdx, daily_state_pit, strength: pd.DataFrame) -> dict:
    """动量 1/2/3 号事件研究：T+1 开盘买入，持有 H 日相对基准/行业超额。"""
    T, N = len(dates), len(codes)
    open_ = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    ret_o2o = np.zeros((T, N), dtype=float)
    ret_o2o[:-1] = open_[1:] / np.where(open_[:-1] > 0, open_[:-1], np.nan) - 1.0
    ret_o2o = np.nan_to_num(ret_o2o, nan=0.0, posinf=0.0, neginf=0.0)
    b_o = feat["bench_open"].reindex(dates).to_numpy(dtype=float)
    bench_ret = np.zeros(T, dtype=float)
    bench_ret[:-1] = b_o[1:] / np.where(b_o[:-1] > 0, b_o[:-1], np.nan) - 1.0
    bench_ret = np.nan_to_num(bench_ret, nan=0.0)

    # 缓存仅含行业指数 close（无 open）：行业超额用 close-to-close 收益近似，报告中注明
    raw = _CACHE["raw_ind_close"]
    ind_ret = {ic: o2o_ret(raw[ic].reindex(dates).to_numpy(dtype=float))
               for ic in raw.columns}
    stock_ind = np.array([feat["stock_ind"].get(c, "") for c in codes])

    # 周首日索引：每个周线 bar 对应的首个日线索引
    fri = dates + pd.to_timedelta(4 - dates.weekday, unit="D")
    dpos = wm["w_index"].get_indexer(fri)
    week_first = {}
    for t in range(T):
        wi = dpos[t]
        if wi >= 0 and wi not in week_first:
            week_first[wi] = t

    str_arr = strength.reindex(index=dates, columns=codes).to_numpy(dtype=float)
    rows = []
    for mode, daily_state in (("tdx", daily_state_tdx), ("pit", daily_state_pit)):
        for sig_name, w_key in (("动量1号普通金叉", "m1"),
                                ("动量2号强势金叉", "m2"),
                                ("动量3号转强", "m3")):
            ev = wm[w_key].to_numpy(dtype=bool)
            W, _ = ev.shape
            # 同一自然周只算一次；tdx=本周首日可见(平台 no_leak_cross=0)，
            # pit=下一周首日才可见（上周已完成周线），均按可见日收盘判定→次日开盘买
            for wi in range(W):
                vis_wi = wi if mode == "tdx" else wi + 1
                if wi not in week_first or vis_wi not in week_first:
                    continue
                t0 = week_first[vis_wi]
                js = np.flatnonzero(ev[wi] & mask[t0])
                for j in js:
                    t_exec = t0 + 1  # t0 收盘出信号 -> t0+1 开盘成交
                    rows.append((mode, sig_name, t0, t_exec, j,
                                 int(daily_state[t0, j]) if not np.isnan(daily_state[t0, j]) else -9,
                                 str_arr[t0, j] if np.isfinite(str_arr[t0, j]) else np.nan))
    ev_df = pd.DataFrame(rows, columns=["mode", "sig", "t", "t_exec", "j", "state", "strength"])
    horizons = (5, 10, 20, 40)
    # cs[t] = 从 open[t+1] 到 open[t+1+H] 的累计收益（t 为信号日，t+1 开盘买入）
    cum = {}
    for H in horizons:
        csum = np.concatenate([np.zeros((1, N)), np.cumsum(ret_o2o, axis=0)], axis=0)
        cs = csum[np.minimum(np.arange(T) + 1 + H, T)] - csum[np.minimum(np.arange(T) + 1, T)]
        cb = np.concatenate([[0.0], np.cumsum(bench_ret)])
        bcs = cb[np.minimum(np.arange(T) + 1 + H, T)] - cb[np.minimum(np.arange(T) + 1, T)]
        cum[H] = (cs, bcs)

    def summarize(g: pd.DataFrame, label_extra: dict | None = None) -> dict:
        rec = dict(label_extra or {})
        rec["events"] = len(g)
        for H in horizons:
            cs, bcs = cum[H]
            gg = g[g["t"] + 1 + H < T]
            if gg.empty:
                continue
            t_idx = gg["t"].to_numpy()
            j_idx = gg["j"].to_numpy()
            ex = cs[t_idx, j_idx] - bcs[t_idx]
            ind_ex = np.full(len(gg), np.nan)
            for k, (ti, ji) in enumerate(zip(t_idx, j_idx)):
                ic = stock_ind[ji]
                if ic and ic in ind_ret:
                    ind_ex[k] = cs[ti, ji] - ind_ret[ic][ti + 1:ti + 1 + H].sum()
            rec[f"ex{H}"] = round(float(np.nanmean(ex)), 4)
            rec[f"t{H}"] = round(float(np.nanmean(ex) / (np.nanstd(ex) / np.sqrt(len(ex)) + 1e-12)), 2)
            rec[f"win{H}"] = round(float((ex > 0).mean()), 3)
            rec[f"ind_ex{H}"] = round(float(np.nanmean(ind_ex)), 4)
        return rec

    summary = [summarize(g, dict(mode=mode, sig=sig))
               for (mode, sig), g in ev_df.groupby(["mode", "sig"], sort=False)]

    # 平台实盘口径：通达信公式信号仅在周一产生、次日交易日开盘成交
    pit = ev_df[ev_df["mode"] == "pit"]
    weekday = pd.Series(dates[pit["t"].to_numpy()].weekday).value_counts().sort_index()
    monday = pit[dates[pit["t"].to_numpy()].weekday == 0]
    monday_rows = [summarize(g, dict(mode="pit_monday", sig=sig))
                   for sig, g in monday.groupby("sig", sort=False)]
    # 次日确有有效开盘价（可成交）的严格子集
    open_arr = open_
    exec_ok = (open_arr[monday["t_exec"].to_numpy(), monday["j"].to_numpy()] > 0) & np.isfinite(
        open_arr[monday["t_exec"].to_numpy(), monday["j"].to_numpy()])
    monday_exec = monday[exec_ok]
    monday_exec_rows = [summarize(g, dict(mode="pit_monday_exec", sig=sig))
                        for sig, g in monday_exec.groupby("sig", sort=False)]

    # 条件 alpha：按母公式状态 / 强度分层（pit 口径，H=20）
    cs, bcs = cum[20]
    cond = []
    for mode in ("tdx", "pit"):
        gm = ev_df[ev_df["mode"] == mode].copy()
        gm = gm[gm["t"] + 21 < T]
        gm["ex20"] = cs[gm["t"].to_numpy(), gm["j"].to_numpy()] - bcs[gm["t"].to_numpy()]
        for st, label in ((2, "强多"), (1, "过渡"), (0, "空头")):
            sub = gm[gm["state"] == st]
            if len(sub) >= 20:
                cond.append(dict(mode=mode, layer=f"母态={label}", n=len(sub),
                                 ex20=round(float(sub["ex20"].mean()), 4),
                                 t=round(float(sub["ex20"].mean() / (sub["ex20"].std() / np.sqrt(len(sub)) + 1e-12)), 2)))
        for lo, hi, label in ((-1, 25, "弱强度<=25"), (25, 75, "中强度25-75"), (75, 101, "高强度>=75")):
            sub = gm[(gm["strength"] >= lo) & (gm["strength"] < hi)]
            if len(sub) >= 20:
                cond.append(dict(mode=mode, layer=f"强度={label}", n=len(sub),
                                 ex20=round(float(sub["ex20"].mean()), 4),
                                 t=round(float(sub["ex20"].mean() / (sub["ex20"].std() / np.sqrt(len(sub)) + 1e-12)), 2)))
    return {"events": summary, "conditional": cond,
            "pit_signal_weekday_dist": {str(k): int(v) for k, v in weekday.items()},
            "monday_only": monday_rows, "monday_only_exec": monday_exec_rows}


def factor_ic(feat: dict, wm: dict, dates, codes, mask,
              daily_arrays: dict, strength: pd.DataFrame) -> dict:
    """横截面因子 RankIC 与五分组收益（按周频采样，T+1 开盘到 T+1+H 开盘超额）。"""
    T, N = len(dates), len(codes)
    open_ = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    ret_o2o = np.zeros((T, N), dtype=float)
    ret_o2o[:-1] = open_[1:] / np.where(open_[:-1] > 0, open_[:-1], np.nan) - 1.0
    ret_o2o = np.nan_to_num(ret_o2o, nan=0.0, posinf=0.0, neginf=0.0)
    b_o = feat["bench_open"].reindex(dates).to_numpy(dtype=float)
    bench_ret = np.zeros(T, dtype=float)
    bench_ret[:-1] = b_o[1:] / np.where(b_o[:-1] > 0, b_o[:-1], np.nan) - 1.0
    bench_ret = np.nan_to_num(bench_ret, nan=0.0)
    csum = np.concatenate([np.zeros((1, N)), np.cumsum(ret_o2o, axis=0)], axis=0)
    cb = np.concatenate([[0.0], np.cumsum(bench_ret)])
    close = feat["close"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    str_arr = strength.reindex(index=dates, columns=codes).to_numpy(dtype=float)

    # 每周最后一个交易日采样
    wk = pd.Series(np.arange(T), index=dates).groupby(
        dates.to_period("W-FRI")).max().to_numpy()
    wk = wk[(wk >= WARMUP_DAYS) & (wk + 21 < T)]
    factors = {
        "母态(4档)": daily_arrays["state_pit"],
        "周DIF原值": daily_arrays["dif_pit"],
        "周DIF/价格%": daily_arrays["dif_pit"] / np.where(close > 0, close, np.nan) * 100.0,
        "周MACD/价格%": daily_arrays["macd_pit"] / np.where(close > 0, close, np.nan) * 100.0,
        "看板强度cur_str": str_arr,
    }
    out = []
    for fname, fmat in factors.items():
        rec = {"factor": fname}
        for H in (5, 10, 20):
            ics = []
            group_ex = np.zeros((len(wk), 5))
            group_cnt = np.zeros((len(wk), 5))
            for k, t in enumerate(wk):
                ok = mask[t] & np.isfinite(fmat[t]) & np.isfinite(close[t]) & (close[t] > 0)
                if ok.sum() < 50:
                    continue
                f = fmat[t, ok]
                fwd = csum[t + 1 + H, ok] - csum[t + 1, ok]
                ex = fwd - (cb[t + 1 + H] - cb[t + 1])
                # Spearman = rank 后 Pearson
                rk_f = pd.Series(f).rank().to_numpy()
                rk_y = pd.Series(ex).rank().to_numpy()
                if np.std(rk_f) < 1e-9 or np.std(rk_y) < 1e-9:
                    continue
                ics.append(float(np.corrcoef(rk_f, rk_y)[0, 1]))
                if H == 20:
                    q = pd.qcut(pd.Series(f).rank(method="first"), 5, labels=False)
                    for b in range(5):
                        m = q.to_numpy() == b
                        if m.any():
                            group_ex[k, b] = ex[m].mean()
                            group_cnt[k, b] = m.sum()
            if not ics:
                continue
            arr = np.array(ics)
            rec[f"IC{H}"] = round(float(arr.mean()), 4)
            rec[f"ICIR{H}"] = round(float(arr.mean() / (arr.std(ddof=1) + 1e-12)), 3)
            rec[f"t{H}"] = round(float(arr.mean() / (arr.std(ddof=1) / np.sqrt(len(arr)) + 1e-12)), 2)
            rec[f"pos{H}"] = round(float((arr > 0).mean()), 3)
            if H == 20:
                rec["q20"] = [round(float(np.nanmean(group_ex[:, b])), 4) for b in range(5)]
        out.append(rec)
    # 与 cur_str 的截面 rank 相关
    corrs = []
    for t in wk[::5]:
        ok = mask[t] & np.isfinite(str_arr[t]) & np.isfinite(daily_arrays["dif_pct_pit"][t])
        if ok.sum() < 50:
            continue
        a = pd.Series(str_arr[t, ok]).rank().to_numpy()
        b = pd.Series(daily_arrays["dif_pct_pit"][t, ok]).rank().to_numpy()
        corrs.append(float(np.corrcoef(a, b)[0, 1]))
    return {"ic": out, "corr_difpct_vs_curstr": round(float(np.mean(corrs)), 4),
            "sample_weeks": int(len(wk))}


def idx_enh_incremental(feat: dict, strength: pd.DataFrame,
                        daily_arrays: dict, breadth: np.ndarray,
                        state_bench: np.ndarray) -> dict:
    """母公式对上一轮 S2 事件层原型的增量贡献（IR/TE/换手 + 随机/反向对照）。"""
    dates, codes = feat["dates"], feat["codes"]
    T, N = len(dates), len(codes)
    event = feat["event"].to_numpy()
    pct = feat["pct"].to_numpy()
    mask = np.asarray(feat["mask"], dtype=bool)
    close = feat["close"].to_numpy(dtype=float)
    open_ = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    bench_c = feat["bench"].reindex(dates).to_numpy(dtype=float)
    bench_o = feat["bench_open"].reindex(dates).to_numpy(dtype=float)
    str_arr = strength.reindex(index=dates, columns=codes).to_numpy(dtype=float)
    state_pit = daily_arrays["state_pit"]
    dif_pct = daily_arrays["dif_pct_pit"]
    rng = np.random.default_rng(20261222)

    ret_stock = np.zeros((T, N), dtype=float)
    ret_stock[:-1] = open_[1:] / np.where(open_[:-1] > 0, open_[:-1], np.nan) - 1.0
    ret_stock = np.nan_to_num(ret_stock, nan=0.0, posinf=0.0, neginf=0.0)
    bench_ret = np.zeros(T, dtype=float)
    bench_ret[:-1] = bench_o[1:] / np.where(bench_o[:-1] > 0, bench_o[:-1], np.nan) - 1.0
    bench_ret = np.nan_to_num(bench_ret, nan=0.0)

    # 强度分位（用于混合打分）
    dif_rank = np.full((T, N), np.nan)
    for t in range(T):
        ok = mask[t] & np.isfinite(dif_pct[t])
        if ok.sum() >= 50:
            rk = pd.Series(dif_pct[t, ok]).rank(pct=True).to_numpy()
            dif_rank[t, np.flatnonzero(ok)] = rk

    def run(label, ev_override=None, rank_override=None,
            active_timing=None, exit_on_bear=False, te_target=0.075,
            strength_subtract=True):
        ev = event if ev_override is None else ev_override
        rk = pct if rank_override is None else rank_override
        entry = np.full(N, -1, dtype=int)
        w_active = np.zeros((T, N), dtype=float)
        fired = 0
        for t in range(T):
            for j in range(N):
                if entry[j] < 0:
                    continue
                held = t - entry[j]
                bear_exit = exit_on_bear and state_pit[t, j] == 0
                crowded = strength_subtract and np.isfinite(str_arr[t, j]) and str_arr[t, j] >= 85
                if (not mask[t, j]) or crowded or bear_exit or (held >= 20 and rk[t, j] < 0.50) or held >= 40:
                    entry[j] = -1
            if t + 1 < T:
                slots = max(0, 25 - int((entry >= 0).sum()))
                cand = np.flatnonzero(ev[t])
                if strength_subtract:
                    cand = cand[~((np.isfinite(str_arr[t, cand])) & (str_arr[t, cand] >= 75))]
                cand = cand[mask[t, cand] & np.isfinite(rk[t, cand]) & (entry[cand] < 0)]
                cand = cand[np.argsort(-rk[t, cand])]
                for j in cand[:slots]:
                    entry[j] = t
                    fired += 1
            idx = np.flatnonzero(entry >= 0)
            w = np.zeros(N, dtype=float)
            if len(idx):
                w[idx] = 1.0 / len(idx)
                w = np.minimum(w, 0.02)
                if w.sum() > 1.0:
                    w /= w.sum()
            w_active[t] = w
        w_exec = np.vstack([np.zeros((1, N)), w_active[:-1]])
        delta = w_exec - np.vstack([np.zeros((1, N)), w_exec[:-1]])
        turnover = np.abs(delta).sum(axis=1) / 2.0
        cost = (np.abs(delta) * np.where(delta > 0, BUY_COST, SELL_COST)).sum(axis=1)
        active_raw = (w_exec * ret_stock).sum(axis=1) - bench_ret
        scale = np.ones(T, dtype=float)
        for t in range(T):
            if te_target is None:
                continue
            if t < 60:
                scale[t] = 0.0
                continue
            te_est = np.std(active_raw[max(0, t - 60):t], ddof=1) * np.sqrt(TRADING_DAYS)
            scale[t] = min(1.0, te_target / te_est) if te_est > 1e-9 else 1.0
        if active_timing is not None:
            # 只缩放主动仓位，基准敞口保持 1 → 不改变对基准的 beta
            scale = scale * active_timing
        w_total = w_exec * scale[:, None]
        bench_w = 1.0 - w_total.sum(axis=1)
        port_ret = (w_total * ret_stock).sum(axis=1) + bench_w * bench_ret - cost
        return proto.metrics_from_series(label, dict(port_ret=port_ret,
                                                     bench_ret=bench_ret,
                                                     turnover_daily=turnover),
                                         fired, float((w_active > 0).sum(axis=1).mean()))

    variants = []
    variants.append(run("S2 基线(事件层+强度减法)", te_target=None))
    variants.append(run("S3b 基线(+TE7.5%缩放)"))
    # 横截面过滤：仅母公式非空的成分可买
    ev_bull = event & (state_pit >= 1)
    variants.append(run("M1 禁买母态空头", ev_override=ev_bull))
    ev_strong = event & (state_pit == 2)
    variants.append(run("M2 只买母态强多", ev_override=ev_strong))
    ev_rand = event.copy()
    # 随机剔除约等于 state_pit==0 的比例
    drop_rate = float(np.mean(state_pit[event] == 0)) if event.any() else 0.0
    keep = rng.random(ev_rand.shape) >= drop_rate
    variants.append(run(f"RC 随机剔除{drop_rate:.0%}", ev_override=ev_rand & keep))
    # 仅买母态空头（反向对照）
    variants.append(run("REV 只买母态空头", ev_override=event & (state_pit == 0)))
    # 持有期转空头提前退出
    variants.append(run("M3 禁买空头+转空退出", ev_override=ev_bull, exit_on_bear=True))
    # 混合打分：pct 与归一化 DIF 分位 7:3
    mix = np.where(np.isfinite(dif_rank), 0.7 * pct + 0.3 * dif_rank, pct)
    variants.append(run("M4 禁买空头+7:3混合打分", ev_override=ev_bull, rank_override=mix))
    # 主动仓位择时（基准敞口不变）
    timing_breadth = np.where(np.isnan(breadth), 1.0,
                              np.clip(breadth / 0.6, 0.0, 1.0))
    timing_breadth = np.concatenate([[1.0], timing_breadth[:-1]])
    variants.append(run("M5 +广度缩放主动仓位", ev_override=ev_bull,
                        active_timing=timing_breadth))
    timing_state = np.where(state_bench == 2, 1.0,
                            np.where(state_bench == 1, 0.7, 0.3))
    timing_state = np.concatenate([[1.0], timing_state[:-1]])
    variants.append(run("M6 +指数母态缩放主动仓位", ev_override=ev_bull,
                        active_timing=timing_state))
    return {"incremental": variants, "random_drop_rate": round(drop_rate, 3)}


def main():
    cache_dir = MAIN_DIR / "data" / "idx_enh_cache"
    data = pickle.load(open(cache_dir / "market_20210101_20261218.pkl", "rb"))
    strength = pickle.load(open(cache_dir / "strength_20210101_20261218.pkl", "rb"))
    global _CACHE
    _CACHE = dict(raw_ind_close=data["ind_close"])  # 行业 open 未缓存，事件研究里用 close 近似需注明
    feat = proto.prepare_features(data, k=30)
    dates, codes = feat["dates"], feat["codes"]
    close = feat["close"]
    mask = np.asarray(feat["mask"], dtype=bool)

    print("计算周线 MACD 与母公式/动量三事件...", flush=True)
    wm = weekly_macd(close)
    wbm = weekly_macd(feat["bench"].to_frame("BENCH"))
    daily = {}
    for key in ("dif", "dea", "macd", "state", "m1", "m2", "m3"):
        daily[key + "_tdx"] = align_to_daily(wm[key], dates, "tdx")
        daily[key + "_pit"] = align_to_daily(wm[key], dates, "pit")
    for key in ("state_tdx", "state_pit"):
        daily[key] = np.where(daily[key] == -9, np.nan, daily[key])
    bench_state_pit = align_to_daily(wbm["state"], dates, "pit")[:, 0]
    bench_state_pit = np.where(bench_state_pit == -9, np.nan, bench_state_pit)
    bench_dif_pit = align_to_daily(wbm["dif"], dates, "pit")[:, 0]
    daily["dif_pct_pit"] = daily["dif_pit"] / np.where(
        close.to_numpy(dtype=float) > 0, close.to_numpy(dtype=float), np.nan) * 100.0

    # 市场广度：PIT 成分中母态 >= 1 的占比
    st = daily["state_pit"]
    breadth = np.array([np.nanmean(st[t, mask[t]] >= 1) if mask[t].any() else np.nan
                        for t in range(len(dates))])

    summary = {}
    summary["coverage"] = {
        "dates": len(dates), "codes": len(codes),
        "start": str(dates[0].date()), "end": str(dates[-1].date()),
        "tdx_vs_pit_state_diff_pct": round(float(np.nanmean(
            daily["state_tdx"][WARMUP_DAYS:] != daily["state_pit"][WARMUP_DAYS:])) * 100, 2),
        "events_week": {k: int(wm[k].to_numpy().sum()) for k in ("m1", "m2", "m3")},
    }
    # 固定阈值 -0.12/0.10 的量纲诊断
    wclose = close.resample("W-FRI").last().to_numpy(dtype=float)
    D = wm["dif"].to_numpy(dtype=float)
    S = wm["state"].to_numpy(dtype=np.int8)
    bD = wbm["dif"].iloc[:, 0].to_numpy(dtype=float)
    bS = wbm["state"].iloc[:, 0].to_numpy(dtype=np.int8)
    px = np.nanmedian(wclose, axis=0)
    by_price = {}
    for lo, hi in ((0, 10), (10, 30), (30, 100), (100, 1e9)):
        sel = np.isfinite(px) & (px >= lo) & (px < hi)
        if not sel.any():
            continue
        sub = S[:, sel]
        sub = sub[sub >= 0]
        by_price[f"[{lo},{hi})"] = {
            "n": int(sel.sum()),
            "transition_pct": round(float(np.mean(sub == 1)) * 100, 2),
            "strong_pct": round(float(np.mean(sub == 2)) * 100, 2),
            "bear_pct": round(float(np.mean(sub == 0)) * 100, 2),
            "median_abs_dif": round(float(np.nanmedian(np.abs(D[:, sel]))), 4),
        }
    summary["threshold_diagnostic"] = {
        "bench_dif_min_med_max": [round(float(np.nanmin(bD)), 2),
                                  round(float(np.nanmedian(bD)), 2),
                                  round(float(np.nanmax(bD)), 2)],
        "bench_state_weeks": {str(k): int((bS == k).sum()) for k in (-9, 0, 1, 2)},
        "stock_state_cells": {str(k): int((S == k).sum()) for k in (-9, 0, 1, 2)},
        "stock_abs_dif_pctiles": [round(float(x), 4) for x in
                                  np.nanpercentile(np.abs(D), [5, 25, 50, 75, 95])],
        "by_price_band": by_price,
    }
    print("检验基准 beta 择时...", flush=True)
    summary["beta_timing"] = benchmark_timing(
        dates, feat["bench_open"], bench_state_pit, breadth)
    print("检验动量事件 alpha...", flush=True)
    summary["event_alpha"] = event_study(
        feat, wm, dates, codes, mask,
        daily["state_tdx"], daily["state_pit"], strength)
    print("检验横截面因子 IC...", flush=True)
    summary["factor_ic"] = factor_ic(
        feat, wm, dates, codes, mask, daily, strength)
    print("检验指增增量...", flush=True)
    summary["idx_enh"] = idx_enh_incremental(
        feat, strength, daily, breadth, bench_state_pit)

    out = cache_dir / "mother_formula_beta_probe.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n已写入 {out}", flush=True)


if __name__ == "__main__":
    main()
