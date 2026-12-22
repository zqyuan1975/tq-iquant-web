# -*- coding: utf-8 -*-
"""五特征事件层 v2 离线稳健性扫描（只读复用已有行情缓存，不触发 TQ）。

相对 v1（main/tools/idx_enh_pit_prototype.py）的改造点：
- 「刚转折」：pct >= p_enter 且 fresh_lookback 日前 < p_enter，排除连续强势的旧票；
- 「回调确认」：近端相对收益先回撤（相对近期高点 >= min_pullback 且不深破 MA20），
  随后 3 日内出现相对转强确认；
- 滞回退出：min_hold 20 / max_hold 40 / p_exit 0.45（进入 0.70）；
- 强度减法仍只来自 rating_core v4 cur_str，仅禁买 >=75 / 退出 >=85，不参与排序。

检验：跨参数、跨子区间、跨行业上限、随机过滤对照是否出现稳定正 IR。
"""
from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MAIN_DIR = Path(__file__).resolve().parents[1]
if str(MAIN_DIR) not in sys.path:
    sys.path.insert(0, str(MAIN_DIR))

from core.engine.index_event_layer import (
    EventLayerConfig,
    build_event_matrix,
    build_target_weights,
    compute_relative_percentile,
    metrics_from_series,
    simulate_portfolio,
)

CACHE_DIR = MAIN_DIR / "data" / "idx_enh_cache"
MARKET_CACHE = CACHE_DIR / "market_20210101_20261218.pkl"
STRENGTH_CACHE = CACHE_DIR / "strength_20210101_20261218.pkl"
OUT = CACHE_DIR / "idx_enh_event_v2_scan.json"


def pit_mask(memberships, dates: pd.DatetimeIndex, codes: list[str]) -> np.ndarray:
    by_code: dict[str, list] = {}
    for c, a, b in memberships:
        by_code.setdefault(c, []).append((a, b))
    d_dates = [d.date() for d in dates]
    mask = np.zeros((len(dates), len(codes)), dtype=bool)
    for j, c in enumerate(codes):
        for a, b in by_code.get(c, []):
            lo = np.searchsorted(d_dates, a, side="left")
            hi = len(d_dates) if b is None else np.searchsorted(d_dates, b, side="right")
            mask[lo:hi, j] = True
    return mask


def make_features(data: dict, strength: pd.DataFrame, cfg: EventLayerConfig) -> dict:
    panels = data["panels"]
    close = panels["Close"]
    dates = close.index
    codes = list(close.columns)
    mask = pit_mask(data["memberships"], dates, codes)
    ind_close = data["ind_close"]
    ind_map = data["stock_ind"]
    log_i = np.log(ind_close.astype(float).where(ind_close > 0))
    ind_by_code = {c: log_i.get(ind_map.get(c)) for c in codes}
    ind_mat = pd.DataFrame(ind_by_code, index=dates).astype(float)
    log_c = np.log(close.astype(float).where(close > 0))
    rs_1 = log_c.diff() - ind_mat.diff()
    rs_5 = log_c - log_c.shift(cfg.pullback_window) - (ind_mat - ind_mat.shift(cfg.pullback_window))
    swing = rs_5.rolling(cfg.swing_window, min_periods=1).max()
    pct, rs_k = compute_relative_percentile(close, ind_close, ind_map, mask, cfg.lookback)
    ma20 = close.rolling(cfg.ma_window, min_periods=cfg.ma_window).mean()
    feats = dict(dates=dates, codes=codes, mask=mask, pct=pct, rs_k=rs_k,
                 rs_5=rs_5, rs_1=rs_1, rs_swing=swing, close=close, ma20=ma20,
                 amount=panels["Amount"])
    ev = build_event_matrix(feats, cfg)
    return dict(
        feats=feats, event=ev["event"], pct=pct, mask=mask,
        open_=panels["Open"].reindex(index=dates, columns=codes).to_numpy(dtype=float),
        bench_o=data["bench_open"].reindex(dates).to_numpy(dtype=float),
        risk=strength.reindex(index=dates, columns=codes).to_numpy(dtype=float),
        industry_ids=np.array([ind_map.get(c, "") for c in codes]),
        dates=dates,
    )


def evaluate(ctx: dict, label: str, cfg: EventLayerConfig, *,
             use_risk: bool = False, ind_neutral: bool = False,
             te_target: float | None = None,
             random_drop: float = 0.0,
             date_slice: slice | None = None) -> dict:
    event = ctx["event"].to_numpy().copy()
    if random_drop > 0:
        rng = np.random.default_rng(20261222)
        drop = rng.random(event.shape) < random_drop
        event = event & (~drop)
    w, stats = build_target_weights(
        event, ctx["pct"].to_numpy(), ctx["mask"], cfg,
        risk_score=ctx["risk"] if use_risk else None,
        industry_ids=ctx["industry_ids"] if ind_neutral else None,
    )
    res = simulate_portfolio(w, ctx["open_"], ctx["bench_o"], cfg, te_target=te_target)
    if date_slice is not None:
        res = {k: (v[date_slice] if isinstance(v, np.ndarray) and v.shape[0] == len(w) else v)
               for k, v in res.items()}
    m = metrics_from_series(label, res)
    m.update(stats)
    m.update({
        "lookback": cfg.lookback,
        "min_hold": cfg.min_hold,
        "max_hold": cfg.max_hold,
        "use_risk": use_risk,
        "ind_neutral": ind_neutral,
        "te_target": te_target,
        "random_drop": random_drop,
        "avg_holdings": round(float((w.sum(axis=1) > 0).mean() * cfg.max_per_industry), 2),
    })
    return m


def main():
    with MARKET_CACHE.open("rb") as f:
        data = pickle.load(f)
    with STRENGTH_CACHE.open("rb") as f:
        strength = pickle.load(f)
    print(f"缓存载入: {len(data['panels']['Close'])} 行 × {len(data['panels']['Close'].columns)} 列", flush=True)

    base = EventLayerConfig()
    results = {"params": {}, "grid": [], "robustness": [], "controls": []}

    # 1) 参数网格 k × min_hold × 三层（E1/E2/E3）
    for k in (20, 30, 40):
        for hold in (20, 30):
            cfg = EventLayerConfig(lookback=k, min_hold=hold, max_hold=min(40, hold + 20))
            ctx = make_features(data, strength, cfg)
            n_ev = int(ctx["event"].to_numpy().sum())
            key = f"k{k}_h{hold}"
            results["params"][key] = {"events": n_ev}
            for label, kw in (
                ("E1_纯事件", {}),
                ("E2_强度减法", {"use_risk": True}),
                ("E3_全约束", {"use_risk": True, "ind_neutral": True, "te_target": 0.075}),
            ):
                m = evaluate(ctx, f"{key}/{label}", cfg, **kw)
                results["grid"].append(m)
                print(f"  {m['name']}: 主动 {m['active_annual']*100:+.2f}% "
                      f"TE {m['te_annual']*100:.2f}% IR {m['ir_annual']} "
                      f"换手 {m['turnover_annual']:.2f}x 事件 {n_ev}", flush=True)

    # 2) 固定基准参数 k30/h20 的子区间、行业上限与随机过滤对照
    cfg = EventLayerConfig(lookback=30, min_hold=20, max_hold=40)
    ctx = make_features(data, strength, cfg)
    dates = ctx["dates"]
    periods = [
        ("2021-2022", (dates >= "2021-01-01") & (dates <= "2022-12-31")),
        ("2023-2024", (dates >= "2023-01-01") & (dates <= "2024-12-31")),
        ("2025-2026", (dates >= "2025-01-01") & (dates <= "2026-12-31")),
    ]
    for label, mask in periods:
        idx = np.flatnonzero(mask)
        sl = slice(int(idx[0]), int(idx[-1]) + 1)
        for variant, kw in (("E2_强度减法", {"use_risk": True}),
                            ("E3_全约束", {"use_risk": True, "ind_neutral": True, "te_target": 0.075})):
            m = evaluate(ctx, f"{label}/{variant}", cfg, date_slice=sl, **kw)
            results["robustness"].append(m)
            print(f"  {m['name']}: 主动 {m['active_annual']*100:+.2f}% TE {m['te_annual']*100:.2f}% "
                  f"IR {m['ir_annual']}", flush=True)

    for per_ind in (1, 2, 4):
        c2 = EventLayerConfig(lookback=30, min_hold=20, max_hold=40, max_per_industry=per_ind)
        m = evaluate(ctx, f"行业上限{per_ind}", c2, use_risk=True, ind_neutral=True, te_target=0.075)
        results["robustness"].append(m)

    for drop in (0.0, 0.20, 0.40):
        m = evaluate(ctx, f"随机剔除{int(drop*100)}%", cfg,
                     use_risk=True, ind_neutral=True, te_target=0.075, random_drop=drop)
        results["controls"].append(m)
        print(f"  对照 {m['name']}: 主动 {m['active_annual']*100:+.2f}% IR {m['ir_annual']}", flush=True)

    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果写入 {OUT}", flush=True)


if __name__ == "__main__":
    main()
