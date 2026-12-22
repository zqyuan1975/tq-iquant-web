# -*- coding: utf-8 -*-
"""指数增强离线 PIT 事件层原型（只读验证，不接实盘/不改看板内核）。

验证目标：用户提出的「行业内相对强度 + 回调确认事件 + 20–40 日窗口 + 滞回退出，
强度只做减法」在 TE<=7.5% 约束下能否产生正的主动收益，并给出 IR / TE / 换手。

数据口径（严格 PIT）：
- 基准：中证 500（000905.SH）；成分取 stock_pool_memberships 中 pool_id=577 的
  历史区间，effective_from <= day <= effective_to（两端含，NULL=延续至今）。
- 行情：TQ 后复权日线（back），同源同 vintage，一次性全区间拉取，过滤非正价。
- 行业：128 个通达信二级行业指数（881xxx.SH）日线；个股->行业映射取当前板块
  （非 PIT，见报告局限说明）。
- 成交：信号在 t 日收盘生成，t+1 日开盘成交；T+1 与 PIT 成分同日校验。
- 强度减法：直接复用 core.engine.rating_core.compute_rating_frame（tqgate_py_v4）
  产出的 cur_str，仅作为拥挤度风险刻度，绝不作为加分项。

对照实验（逐层加减，判断每层是收益项还是成本项）：
  B0 基准买入持有
  S1 纯事件层（无强度减法、无行业中性、无 TE 事前缩放）
  S2 + 强度减法（cur_str>=75 禁买 / >=85 提前退出）
  S3 + 行业中性（每行业上限 2 只、行业等权）+ TE 事前缩放 7.5%
"""
from __future__ import annotations

import argparse
import json
import pickle
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl

MAIN_DIR = Path(__file__).resolve().parents[1]
if str(MAIN_DIR) not in sys.path:
    sys.path.insert(0, str(MAIN_DIR))

from core.engine.rating_core import RATING_FORMULA_VERSION, compute_rating_frame
from core.tq.data import TQData
from core.tq.utils import get_tdx_lock, get_tq

BENCHMARK = "000905.SH"
POOL_ID = 577
TRADING_DAYS = 252
BUY_COST = 0.0005    # 佣金 + 冲击 5bp
SELL_COST = 0.0015   # 印花税 10bp + 佣金 + 冲击 5bp


def _datestr(d) -> str:
    return pd.Timestamp(d).strftime("%Y%m%d")


def load_memberships(db_path: Path, pool_id: int = POOL_ID):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        "select stock_code, effective_from, effective_to "
        "from stock_pool_memberships where pool_id=?", (pool_id,)).fetchall()
    con.close()
    return [(c, pd.Timestamp(a).date(),
             pd.Timestamp(b).date() if b else None) for c, a, b in rows]


def fetch_market(start: str, end: str, cache_path: Path,
                 db_path: Path, force: bool = False) -> dict:
    if cache_path.exists() and not force:
        with cache_path.open("rb") as f:
            return pickle.load(f)
    t0 = time.monotonic()
    memberships = load_memberships(db_path)
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)
    codes = sorted({c for c, a, b in memberships
                    if a <= end_ts.date() and (b is None or b >= start_ts.date())})
    td = TQData()
    chunk = 100
    panels: dict[str, pd.DataFrame] = {}
    for i in range(0, len(codes), chunk):
        part = codes[i:i + chunk]
        raw = td.get_history_raw(stocks=part, periods=["1d"],
                                 start=start, end=end,
                                 dividend_type="back", count=-1)
        for field in ("Open", "High", "Low", "Close", "Volume", "Amount"):
            df = raw["1d"].get(field)
            if df is None:
                continue
            prev = panels.get(field)
            panels[field] = df if prev is None else pd.concat([prev, df], axis=1)
        print(f"  取数 {min(i + chunk, len(codes))}/{len(codes)} "
              f"({time.monotonic() - t0:.1f}s)", flush=True)
    ind_rows = []
    with get_tdx_lock():
        inds = get_tq().get_sector_list(list_type=1) or []
        ind_codes = sorted({str(x["Code"]) for x in inds
                            if str(x.get("Code") or "").startswith("881")})
        for ic in ind_codes:
            raw = get_tq().get_stock_list_in_sector(
                ic, block_type=3, list_type=1) or []
            for s in raw:
                if s.get("Code"):
                    ind_rows.append((s["Code"], ic))
        print(f"  行业成分 {len(ind_rows)} 条 / {len(ind_codes)} 行业", flush=True)
    stock_ind = dict(ind_rows)
    # 基准 + 行业指数同窗口、同复权口径
    index_codes = [BENCHMARK] + ind_codes
    raw_idx = td.get_history_raw(stocks=index_codes, periods=["1d"],
                                 start=start, end=end,
                                 dividend_type="back", count=-1)
    data = {
        "panels": panels,
        "bench": raw_idx["1d"]["Close"][BENCHMARK],
        "bench_open": raw_idx["1d"]["Open"][BENCHMARK],
        "ind_close": raw_idx["1d"]["Close"],
        "stock_ind": stock_ind,
        "memberships": memberships,
        "start": start, "end": end,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("wb") as f:
        pickle.dump(data, f, protocol=4)
    print(f"  行情缓存写入 {cache_path} ({time.monotonic() - t0:.1f}s)", flush=True)
    return data


def pit_mask(memberships, dates: pd.DatetimeIndex, codes: list[str]) -> np.ndarray:
    """PIT 成分矩阵 (T, N)：True = 当日该股在基准成分内。"""
    by_code: dict[str, list] = {}
    for c, a, b in memberships:
        by_code.setdefault(c, []).append((a, b))
    d_dates = [d.date() for d in dates]
    mask = np.zeros((len(dates), len(codes)), dtype=bool)
    for j, c in enumerate(codes):
        for a, b in by_code.get(c, []):
            lo = np.searchsorted(d_dates, a, side="left")
            hi = (len(d_dates) if b is None
                  else np.searchsorted(d_dates, b, side="right"))
            mask[lo:hi, j] = True
    return mask


def compute_strength(data: dict, cache_path: Path,
                     force: bool = False) -> pd.DataFrame:
    """复用 rating_core v4 产出 cur_str（只做减法使用），缓存为 pickle。"""
    if cache_path.exists() and not force:
        with cache_path.open("rb") as f:
            return pickle.load(f)
    panels = data["panels"]
    close = panels["Close"]
    dates = close.index
    t0 = time.monotonic()
    cols = {}
    for j, code in enumerate(close.columns):
        c = close[code]
        o = panels["Open"].get(code)
        h = panels["High"].get(code)
        l = panels["Low"].get(code)
        v = panels["Volume"].get(code)
        if o is None or h is None or l is None or v is None:
            continue
        valid = c.notna() & (c > 0) & o.notna() & h.notna() & l.notna() & v.notna()
        if valid.sum() < 300:
            continue
        df = pl.DataFrame({
            "datetime": [d.to_pydatetime() for d in dates[valid]],
            "Open": o[valid].to_numpy(dtype=float),
            "High": h[valid].to_numpy(dtype=float),
            "Low": l[valid].to_numpy(dtype=float),
            "Close": c[valid].to_numpy(dtype=float),
            "Volume": v[valid].to_numpy(dtype=float),
        })
        out = compute_rating_frame(df)
        if out.empty:
            continue
        s = pd.Series(out["cur_str"].to_numpy(), index=dates[valid])
        cols[code] = s
    res = pd.DataFrame(cols).reindex(index=dates, columns=close.columns)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("wb") as f:
        pickle.dump(res, f, protocol=4)
    print(f"  rating_core v4 强度计算 {len(cols)} 只 "
          f"({time.monotonic() - t0:.1f}s)", flush=True)
    return res


def prepare_features(data: dict, k: int = 30) -> dict:
    """计算行业内相对强度、分位、回调确认事件（全向量化，无前视）。"""
    panels = data["panels"]
    close = panels["Close"]
    amount = panels["Amount"]
    ind_close = data["ind_close"]
    dates = close.index
    codes = list(close.columns)
    mask = pit_mask(data["memberships"], dates, codes)
    stock_ind = data["stock_ind"]
    ind_series = {}
    for ic in ind_close.columns:
        s = ind_close[ic].reindex(dates)
        ind_series[ic] = s
    missing_ind = pd.Series(np.nan, index=dates, dtype=float)
    ind_mat = pd.DataFrame(
        {c: ind_series.get(stock_ind.get(c), missing_ind) for c in codes},
        index=dates).astype(float)
    # 行业内相对收益（对数收益差），k 日窗口
    log_c = np.log(close.astype(float).where(close > 0))
    log_ind = np.log(ind_mat.where(ind_mat > 0))
    rs_k = log_c - log_c.shift(k) - (log_ind - log_ind.shift(k))
    rs_5 = log_c - log_c.shift(5) - (log_ind - log_ind.shift(5))
    rs_1 = log_c.diff() - log_ind.diff()
    ma20 = close.rolling(20, min_periods=20).mean()
    # 横截面分位：行业内 rank（行业内 >=3 只有效），否则全池 rank
    valid_rs = rs_k.where(mask & np.isfinite(rs_k))
    rs_rank = valid_rs.rank(axis=1, pct=True, method="average")
    pct = pd.DataFrame(np.nan, index=dates, columns=codes)
    for ic in ind_close.columns:
        group = [c for c in codes if stock_ind.get(c) == ic]
        if len(group) < 3:
            continue
        sub = valid_rs[group]
        cnt = sub.notna().sum(axis=1)
        rk = sub.rank(axis=1, pct=True, method="average")
        pct.loc[cnt >= 3, group] = rk.loc[cnt >= 3]
    full_rank = valid_rs.rank(axis=1, pct=True, method="average")
    pct = pct.fillna(full_rank)
    prior_strong = pct.shift(1) >= 0.70
    pullback = (rs_5 < 0) & (close >= ma20 * 0.97)
    confirm = (rs_1 > 0) & (pct >= 0.65)
    # TQ Amount 单位为万元；>=1000 万元 = 1000 万成交额流动性下限
    liquid = amount.reindex(index=dates, columns=codes).fillna(0) >= 1000
    event = (mask & prior_strong & pullback & confirm & liquid
             & np.isfinite(pct) & np.isfinite(rs_k))
    return dict(dates=dates, codes=codes, close=close, open_=panels["Open"],
                mask=mask, pct=pct, rs_k=rs_k, event=event,
                stock_ind=stock_ind, ind_codes=list(ind_close.columns),
                bench=data["bench"], bench_open=data["bench_open"])


def run_variant(name: str, feat: dict, strength: pd.DataFrame,
                hold_days: int = 20, max_hold: int = 40,
                n_target: int = 25, max_per_ind: int = 99,
                ind_neutral: bool = False,
                strength_subtract: bool = False,
                block_high_buy: bool = False,
                exit_high: bool = False,
                block_low_buy: bool = False,
                cand_filter: str = "",
                te_target: float | None = None,
                max_weight: float = 0.02) -> dict:
    """逐日构建主动组合权重 (T, N) + 基准权重，计算收益/TE/IR/换手。"""
    dates = feat["dates"]
    codes = feat["codes"]
    T, N = len(dates), len(codes)
    event = feat["event"].to_numpy()
    pct = feat["pct"].to_numpy()
    mask = np.asarray(feat["mask"], dtype=bool)
    close = feat["close"].to_numpy(dtype=float)
    open_ = feat["open_"].reindex(index=dates, columns=codes).to_numpy(dtype=float)
    bench_c = feat["bench"].reindex(dates).to_numpy(dtype=float)
    bench_o = feat["bench_open"].reindex(dates).to_numpy(dtype=float)
    str_arr = strength.reindex(index=dates, columns=codes).to_numpy(dtype=float)
    ind_arr = np.array([feat["stock_ind"].get(c) for c in codes])
    block_high_buy = block_high_buy or strength_subtract
    exit_high = exit_high or strength_subtract

    # 持有状态：entry_idx[j], expire_idx[j]
    entry = np.full(N, -1, dtype=int)
    expire = np.full(N, -1, dtype=int)
    w_active = np.zeros((T, N), dtype=float)
    events_fired = 0
    rng = np.random.default_rng(20261221)
    for t in range(T):
        # 1) 到期 / 滞回退出 / 调出成分 / 拥挤度退出（t 日收盘判定）
        for j in range(N):
            if entry[j] < 0:
                continue
            held = t - entry[j]
            crowded = exit_high and np.isfinite(str_arr[t, j]) and str_arr[t, j] >= 85
            out_of_pool = not mask[t, j]
            weak = (held >= hold_days) and (pct[t, j] < 0.50)
            if crowded or out_of_pool or weak or (held >= max_hold):
                entry[j] = -1
                expire[j] = -1
        # 2) 事件选股（t 日收盘触发，t+1 开盘买入）；n_target = 目标持仓总数上限
        if t + 1 < T:
            slots = max(0, n_target - int((entry >= 0).sum()))
            cand = np.flatnonzero(event[t])
            if block_high_buy:
                cand = cand[~((np.isfinite(str_arr[t, cand])) & (str_arr[t, cand] >= 75))]
            if block_low_buy:
                cand = cand[~((np.isfinite(str_arr[t, cand])) & (str_arr[t, cand] <= 25))]
            if cand_filter == "random20":
                cand = cand[rng.random(len(cand)) >= 0.20]
            elif cand_filter == "mid_str":
                cand = cand[(str_arr[t, cand] > 25) & (str_arr[t, cand] < 75)]
            elif cand_filter == "random_mid20":
                # 用随机阈值替代 25/75 强度带，控制"剔除中间 50%"的样本量效应
                cand = cand[(rng.random(len(cand)) >= 0.25)
                            & (rng.random(len(cand)) >= 0.25)]
            cand = cand[mask[t, cand] & np.isfinite(pct[t, cand])
                        & (entry[cand] < 0)]
            cand = cand[np.argsort(-pct[t, cand])]
            picked = 0
            for j in cand:
                if picked >= slots:
                    break
                ic = ind_arr[j]
                if ind_neutral and ic:
                    same = sum(1 for q in range(N)
                               if entry[q] >= 0 and ind_arr[q] == ic)
                    if same >= max_per_ind:
                        continue
                entry[j] = t
                expire[j] = t + max_hold
                picked += 1
                events_fired += 1
        # 3) 目标权重
        held_idx = np.flatnonzero(entry >= 0)
        w = np.zeros(N, dtype=float)
        if len(held_idx) > 0:
            if ind_neutral:
                inds = ind_arr[held_idx]
                uniq = sorted({x for x in inds if x})
                ind_w = 1.0 / max(len(uniq), 1)
                for ic in uniq:
                    members = held_idx[inds == ic]
                    if len(members):
                        w[members] = ind_w / len(members)
                unknown = held_idx[inds == ""]
                if len(unknown):
                    w[unknown] = 0.0
            else:
                w[held_idx] = 1.0 / len(held_idx)
            w = np.minimum(w, max_weight)
            w = w / max(w.sum(), 1e-9) if w.sum() > 1.0 else w
        w_active[t] = w

    # 成交价：信号 t 日收盘 -> t+1 开盘买入；卖出同理按次日开盘
    # 用 t-1 的目标权重在 t 日开盘成交，避免同 bar 前视
    w_exec = np.vstack([np.zeros((1, N)), w_active[:-1]])
    delta = w_exec - np.vstack([np.zeros((1, N)), w_exec[:-1]])
    turnover_daily = np.abs(delta).sum(axis=1) / 2.0  # 单边换手
    cost_rate = np.where(delta > 0, BUY_COST, SELL_COST)
    cost = (np.abs(delta) * cost_rate).sum(axis=1)

    # 个股日收益（开盘到开盘近似：用 t 日 Open 到 t+1 日 Open）
    ret_stock = np.zeros((T, N), dtype=float)
    ret_stock[:-1] = open_[1:] / np.where(open_[:-1] > 0, open_[:-1], np.nan) - 1.0
    ret_stock = np.nan_to_num(ret_stock, nan=0.0, posinf=0.0, neginf=0.0)
    bench_ret = np.zeros(T, dtype=float)
    bench_ret[:-1] = bench_o[1:] / np.where(bench_o[:-1] > 0, bench_o[:-1], np.nan) - 1.0
    bench_ret = np.nan_to_num(bench_ret, nan=0.0)

    # 事前 TE 缩放（只用过去 60 日已实现主动收益，无前视）
    scale = np.ones(T, dtype=float)
    if te_target is not None:
        active_raw = (w_exec * ret_stock).sum(axis=1) - bench_ret
        for t in range(T):
            if t < 60:
                scale[t] = 0.0
                continue
            te_est = np.std(active_raw[max(0, t - 60):t], ddof=1) * np.sqrt(TRADING_DAYS)
            scale[t] = min(1.0, te_target / te_est) if te_est > 1e-9 else 1.0
    # 主动仓位按 scale 缩放，剩余敞口配置基准
    w_total = w_exec * scale[:, None]
    bench_w = 1.0 - w_total.sum(axis=1)
    port_ret = (w_total * ret_stock).sum(axis=1) + bench_w * bench_ret - cost
    series = dict(port_ret=port_ret, bench_ret=bench_ret,
                  turnover_daily=turnover_daily)
    metrics = metrics_from_series(name, series, events_fired,
                                  float((w_active > 0).sum(axis=1).mean()))
    return metrics, series


def metrics_from_series(name: str, series: dict,
                        events_fired: int = 0, avg_holdings: float = 0.0) -> dict:
    port_ret = series["port_ret"]
    bench_ret = series["bench_ret"]
    turnover_daily = series["turnover_daily"]
    active_ret = port_ret - bench_ret
    years = len(port_ret) / TRADING_DAYS
    te = float(np.std(active_ret, ddof=1) * np.sqrt(TRADING_DAYS))
    ann_port = float((1.0 + port_ret).prod() ** (1.0 / years) - 1.0)
    ann_bench = float((1.0 + bench_ret).prod() ** (1.0 / years) - 1.0)
    ann_active = ann_port - ann_bench
    ir = ann_active / te if te > 1e-9 else 0.0
    eq = np.cumprod(1.0 + port_ret)
    max_dd = float((eq / np.maximum.accumulate(eq) - 1.0).min())
    turn_ann = float(turnover_daily.sum() / years)
    return {
        "name": name,
        "years": round(years, 2),
        "ann_ret": round(ann_port, 4),
        "bench_ann_ret": round(ann_bench, 4),
        "active_ann_ret": round(ann_active, 4),
        "te": round(te, 4),
        "ir": round(ir, 3),
        "ann_turnover": round(turn_ann, 2),
        "max_drawdown": round(max_dd, 4),
        "events_fired": int(events_fired),
        "events_per_year": round(events_fired / years, 1),
        "avg_holdings": round(avg_holdings, 1),
    }


def main():
    ap = argparse.ArgumentParser(description="指数增强 PIT 事件层离线原型")
    ap.add_argument("--start", default="20210101")
    ap.add_argument("--end", default="20261218")
    ap.add_argument("--db", default=str(MAIN_DIR / "data/dev.db"))
    ap.add_argument("--cache-dir", default=str(MAIN_DIR / "data/idx_enh_cache"))
    ap.add_argument("--k", type=int, default=30, help="相对强度窗口 20-40")
    ap.add_argument("--hold", type=int, default=20, help="最短持有日数")
    ap.add_argument("--max-hold", type=int, default=40, help="最长持有日数")
    ap.add_argument("--sweep", action="store_true", help="参数敏感性扫描")
    ap.add_argument("--ablate", action="store_true", help="强度减法消融与反向对照")
    ap.add_argument("--control", action="store_true", help="随机过滤对照实验")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    cache_dir = Path(args.cache_dir)
    data = fetch_market(args.start, args.end,
                        cache_dir / f"market_{args.start}_{args.end}.pkl",
                        Path(args.db), args.force)
    strength = compute_strength(
        data, cache_dir / f"strength_{args.start}_{args.end}.pkl", args.force)
    common = dict(hold_days=args.hold, max_hold=args.max_hold)
    variants = [
        ("B0 基准", dict(n_target=0)),
        ("S1 纯事件层", dict()),
        ("S2 +强度减法", dict(strength_subtract=True)),
        ("S3a +行业中性", dict(strength_subtract=True,
                               ind_neutral=True, max_per_ind=2)),
        ("S3b +TE7.5%缩放", dict(strength_subtract=True, te_target=0.075)),
        ("S3 全开", dict(strength_subtract=True, ind_neutral=True,
                         max_per_ind=2, te_target=0.075)),
    ]

    if args.sweep:
        grid = []
        for k in (20, 30, 40):
            for hold in (20, 30):
                feat = prepare_features(data, k=k)
                for label, kw in (("S2", dict(strength_subtract=True)),
                                  ("S3", dict(strength_subtract=True,
                                              ind_neutral=True, max_per_ind=2,
                                              te_target=0.075))):
                    m, _ = run_variant(
                        f"k{k}/h{hold}/{label}", feat, strength,
                        hold_days=hold, max_hold=hold + 20, **kw)
                    grid.append(m)
        print(json.dumps({"formula_version": RATING_FORMULA_VERSION,
                          "sweep": grid}, ensure_ascii=False, indent=2))
        (cache_dir / f"sweep_{args.start}_{args.end}.json").write_text(
            json.dumps({"formula_version": RATING_FORMULA_VERSION,
                        "sweep": grid}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return

    if args.ablate:
        grid = []
        ablations = [
            ("无减法", dict()),
            ("仅禁买高>=75", dict(block_high_buy=True)),
            ("仅退出高>=85", dict(exit_high=True)),
            ("避拥挤(两者)", dict(block_high_buy=True, exit_high=True)),
            ("反向:禁买低<=25", dict(block_low_buy=True)),
        ]
        for k, hold in ((30, 20), (20, 30)):
            feat = prepare_features(data, k=k)
            for label, kw in ablations:
                m, _ = run_variant(f"k{k}/h{hold}/{label}", feat, strength,
                                   hold_days=hold, max_hold=hold + 20, **kw)
                grid.append(m)
        print(json.dumps({"formula_version": RATING_FORMULA_VERSION,
                          "ablation": grid}, ensure_ascii=False, indent=2))
        (cache_dir / f"ablation_{args.start}_{args.end}.json").write_text(
            json.dumps({"formula_version": RATING_FORMULA_VERSION,
                        "ablation": grid}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return

    if args.control:
        grid = []
        controls = [
            ("无过滤", dict()),
            ("随机剔除20%", dict(cand_filter="random20")),
            ("随机剔除~44%", dict(cand_filter="random_mid20")),
            ("只留强度25-75", dict(cand_filter="mid_str")),
            ("避拥挤>=75", dict(block_high_buy=True, exit_high=True)),
            ("避弱势<=25", dict(block_low_buy=True)),
        ]
        for k, hold in ((30, 20), (20, 30)):
            feat = prepare_features(data, k=k)
            for label, kw in controls:
                m, _ = run_variant(f"k{k}/h{hold}/{label}", feat, strength,
                                   hold_days=hold, max_hold=hold + 20, **kw)
                grid.append(m)
        print(json.dumps({"formula_version": RATING_FORMULA_VERSION,
                          "control": grid}, ensure_ascii=False, indent=2))
        (cache_dir / f"control_{args.start}_{args.end}.json").write_text(
            json.dumps({"formula_version": RATING_FORMULA_VERSION,
                        "control": grid}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return

    feat = prepare_features(data, k=args.k)
    print(f"公式版本 {RATING_FORMULA_VERSION} | 区间 {args.start}-{args.end} | "
          f"标的 {len(feat['codes'])} | 事件命中 {int(feat['event'].sum().sum())}",
          flush=True)
    runs, series_map = [], {}
    for label, kw in variants:
        m, s = run_variant(label, feat, strength, **common, **kw)
        runs.append(m)
        series_map[label] = s
    half = len(feat["dates"]) // 2
    split = {}
    for label, s in series_map.items():
        if label.startswith("B0"):
            continue
        sub = {k: v[:half] for k, v in s.items()}
        sub2 = {k: v[half:] for k, v in s.items()}
        split[label] = {
            "前半段": metrics_from_series(label + " 前半", sub),
            "后半段": metrics_from_series(label + " 后半", sub2),
        }
    payload = {"formula_version": RATING_FORMULA_VERSION,
               "window_k": args.k, "hold": args.hold,
               "max_hold": args.max_hold,
               "results": runs, "split_halves": split}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    out = cache_dir / f"result_{args.start}_{args.end}_k{args.k}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")


if __name__ == "__main__":
    main()
