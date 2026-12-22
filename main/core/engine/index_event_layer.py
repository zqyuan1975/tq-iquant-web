# -*- coding: utf-8 -*-
"""指数增强五特征事件层（纯计算，不依赖 TQ / 数据库 / 看板 rating_core）。

设计契约（与用户定义的理想趋势公式一一对应）：
1. 横截面相对：行业内 k 日相对收益分位（k ∈ [20, 40]），行业样本 <3 时回退全池分位；
   不用绝对均线多空，避免对整个市场同向押 β。
2. 事件化：只在「刚转折 + 回调后确认」条件成立当日发一次事件，持有固定窗口，
   不是连续打分；已长期强势的标的不再产生新事件。
3. 买回调后的确认，不买突破瞬间：近端相对强度先出现回撤且不深破 MA20，
   随后出现相对转强确认日才触发。
4. 滞回控制换手：进入分位严（p_enter）、退出分位松（p_exit）、最短持有 20 日、
   最长持有 40 日；叠加行业中性、单票上限与事前 TE 缩放。
5. 强度只当反向风险刻度：外部强度评分 risk_score 仅用于禁买（≥75）与提前退出（≥85），
   绝不参与候选排序或加分。

所有信号在 t 日收盘生成，持仓于 t+1 日开盘执行（w_exec = shift(w_active, 1)），无前视。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252
BUY_COST = 0.0005    # 佣金 + 冲击 5bp
SELL_COST = 0.0015   # 印花税 10bp + 佣金 + 冲击 5bp
TE_LOOKBACK = 60     # 事前 TE 缩放只用过去 60 日已实现主动收益


@dataclass(frozen=True)
class EventLayerConfig:
    """五特征事件层参数；默认窗口 30 日、最短持有 20 日、最长 40 日。"""
    lookback: int = 30               # 行业内相对强度窗口（20–40）
    pullback_window: int = 5         # 回撤观察窗口
    swing_window: int = 10           # 相对强度近期高点窗口
    confirm_lag: int = 3             # 回调后几日内允许确认
    p_enter: float = 0.70            # 进入分位（严）
    p_confirm: float = 0.65          # 确认日分位
    p_exit: float = 0.45             # 退出分位（松，滞回带）
    fresh_lookback: int = 5          # 「刚转折」回溯窗口
    min_pullback: float = 0.01       # 相对强度回撤幅度下限（对数差）
    ma_window: int = 20
    ma_tolerance: float = 0.95       # 回调期间不深破 MA20
    min_amount: float = 1000.0       # TQ Amount 单位万元，>=1000 万流动性下限
    min_hold: int = 20               # 最短持有交易日
    max_hold: int = 40               # 最长持有交易日
    max_per_industry: int = 2        # 行业中性：每行业最多持仓数
    max_weight: float = 0.02         # 单票权重上限
    strength_block_buy: float = 75.0
    strength_exit: float = 85.0


def compute_relative_percentile(
    close: pd.DataFrame,
    ind_close: pd.DataFrame,
    industry_map: dict[str, str],
    mask: np.ndarray,
    lookback: int = 30,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """行业内 k 日相对收益分位（PIT 成分内横截面 rank）。

    - 相对收益 = (log 个股 Close_t − log Close_{t-k}) − (log 行业 Close_t − log Close_{t-k})
    - 行业有效样本 >=3 只时按行业内 rank；否则回退全池 rank。
    - PIT mask 之外的标的置 NaN，不参与排名。
    返回 (pct, rs_k)，均为与 close 同形状的 DataFrame。
    """
    log_c = np.log(close.astype(float).where(close > 0))
    log_i = np.log(ind_close.astype(float).where(ind_close > 0))
    ind_by_code = {
        c: log_i.get(industry_map.get(c))
        for c in close.columns
    }
    ind_mat = pd.DataFrame(ind_by_code, index=close.index).astype(float)
    rs_k = (log_c - log_c.shift(lookback)) - (ind_mat - ind_mat.shift(lookback))
    valid = rs_k.where(np.asarray(mask, dtype=bool) & np.isfinite(rs_k))

    pct = pd.DataFrame(np.nan, index=close.index, columns=close.columns, dtype=float)
    for ic in ind_close.columns:
        group = [c for c in close.columns if industry_map.get(c) == ic]
        if len(group) < 3:
            continue
        sub = valid[group]
        cnt = sub.notna().sum(axis=1)
        rk = sub.rank(axis=1, pct=True, method="average")
        pct.loc[cnt >= 3, group] = rk.loc[cnt >= 3]
    full_rank = valid.rank(axis=1, pct=True, method="average")
    pct = pct.fillna(full_rank)
    return pct, rs_k


def build_event_matrix(feats: dict, cfg: EventLayerConfig) -> dict:
    """基于已算好的相对强度与回撤特征，生成「回调确认事件」矩阵。

    要求 feats 提供同形状 DataFrame：pct, rs_5, rs_1, rs_swing, close, ma20, amount，
    以及 (T, N) bool mask。返回 dict 含 event / fresh_turn / pullback 等诊断矩阵。
    """
    pct: pd.DataFrame = feats["pct"]
    rs_5: pd.DataFrame = feats["rs_5"]
    rs_1: pd.DataFrame = feats["rs_1"]
    rs_swing: pd.DataFrame = feats["rs_swing"]
    close: pd.DataFrame = feats["close"]
    ma20: pd.DataFrame = feats["ma20"]
    amount: pd.DataFrame = feats["amount"]
    mask = np.asarray(feats["mask"], dtype=bool)

    # 「刚转折」：当前达到入场分位，且 fresh_lookback 日前尚未达到 → 排除「已经涨很久」
    fresh_turn = (pct >= cfg.p_enter) & (pct.shift(cfg.fresh_lookback) < cfg.p_enter)
    # 回调：近端相对收益转负且相对近期高点有明显回撤；确认日不深破 MA20
    pullback_day = ((rs_5 < 0)
                    & ((rs_swing - rs_5) > cfg.min_pullback)
                    & (close >= ma20 * cfg.ma_tolerance))
    pullback_recent = (pullback_day
                       .rolling(cfg.confirm_lag, min_periods=1)
                       .max().fillna(0).astype(bool))
    confirm = (rs_1 > 0) & (pct >= cfg.p_confirm)
    liquid = amount.reindex(index=pct.index, columns=pct.columns).fillna(0) >= cfg.min_amount
    event = (fresh_turn & pullback_recent & confirm & liquid
             & np.isfinite(pct) & mask)
    return dict(event=event, fresh_turn=fresh_turn, pullback=pullback_recent,
                confirm=confirm, liquid=liquid)


def build_target_weights(
    event: np.ndarray,
    pct: np.ndarray,
    mask: np.ndarray,
    cfg: EventLayerConfig,
    risk_score: np.ndarray | None = None,
    industry_ids: np.ndarray | None = None,
) -> tuple[np.ndarray, dict]:
    """滞回状态机：事件触发 → 持有 [min_hold, max_hold] 交易日 → 目标权重 (T, N)。

    - 退出条件（t 日收盘判定，t+1 开盘执行）：调出 PIT 成分 / 强度拥挤度 ≥85 /
      持有 ≥min_hold 且分位 ≤p_exit / 持有 ≥max_hold。
    - 入场条件：event[t] 为真且不在持仓中；risk_score ≥75 禁买；行业上限生效；
      按横截面相对分位 pct[t] 降序择优（外部强度评分绝不参与排序）。
    - 行业中性时行业等权，否则持仓等权；单票上限 max_weight，总权重不超过 1。
    """
    event = np.asarray(event, dtype=bool)
    pct = np.asarray(pct, dtype=float)
    mask = np.asarray(mask, dtype=bool)
    T, N = event.shape
    entry = np.full(N, -1, dtype=int)
    w = np.zeros((T, N), dtype=float)
    entries = 0
    exits = 0
    blocked_by_risk = 0
    hold_lengths: list[int] = []

    for t in range(T):
        # 1) 退出（滞回 + 固定窗口 + 拥挤度减法 + PIT）
        for j in range(N):
            if entry[j] < 0:
                continue
            held = t - entry[j]
            crowded = (risk_score is not None
                       and np.isfinite(risk_score[t, j])
                       and risk_score[t, j] >= cfg.strength_exit)
            weak = (held >= cfg.min_hold) and np.isfinite(pct[t, j]) and (pct[t, j] <= cfg.p_exit)
            if crowded or (not mask[t, j]) or weak or (held >= cfg.max_hold):
                hold_lengths.append(held)
                entry[j] = -1
                exits += 1

        # 2) 入场（t 日收盘事件，t+1 开盘执行由 simulate_portfolio 统一移位）
        if t + 1 < T:
            slots = cfg.max_per_industry * (len(set(industry_ids)) if industry_ids is not None else N)
            cand = np.flatnonzero(event[t] & mask[t] & (entry < 0))
            if risk_score is not None:
                crowded_buy = np.isfinite(risk_score[t, cand]) & (risk_score[t, cand] >= cfg.strength_block_buy)
                blocked_by_risk += int(crowded_buy.sum())
                cand = cand[~crowded_buy]
            cand = cand[np.isfinite(pct[t, cand])]
            cand = cand[np.argsort(-pct[t, cand])]
            picked = 0
            for j in cand:
                if picked >= slots:
                    break
                if industry_ids is not None and industry_ids[j]:
                    same = int(sum(1 for q in range(N) if entry[q] >= 0 and industry_ids[q] == industry_ids[j]))
                    if same >= cfg.max_per_industry:
                        continue
                entry[j] = t
                entries += 1
                picked += 1

        # 3) 目标权重
        held_idx = np.flatnonzero(entry >= 0)
        if len(held_idx) > 0:
            if industry_ids is not None:
                inds = industry_ids[held_idx]
                uniq = sorted({x for x in inds if x})
                if uniq:
                    ind_w = 1.0 / len(uniq)
                    for ic in uniq:
                        members = held_idx[inds == ic]
                        if len(members):
                            w[t, members] = ind_w / len(members)
            else:
                w[t, held_idx] = 1.0 / len(held_idx)
            w[t] = np.minimum(w[t], cfg.max_weight)
            s = w[t].sum()
            if s > 1.0:
                w[t] /= s

    return w, {
        "entries": entries,
        "exits": exits,
        "blocked_by_risk": blocked_by_risk,
        "avg_holding_days": round(float(np.mean(hold_lengths)), 2) if hold_lengths else 0.0,
    }


def simulate_portfolio(
    w_active: np.ndarray,
    open_: np.ndarray,
    bench_o: np.ndarray,
    cfg: EventLayerConfig,
    te_target: float | None = None,
) -> dict:
    """t 日收盘目标权重 → t+1 开盘成交，计算日收益、成本、单边换手与事前 TE 缩放。"""
    w_active = np.asarray(w_active, dtype=float)
    open_ = np.asarray(open_, dtype=float)
    bench_o = np.asarray(bench_o, dtype=float)
    T, N = w_active.shape

    w_exec = np.vstack([np.zeros((1, N)), w_active[:-1]])
    prev_w = np.vstack([np.zeros((1, N)), w_exec[:-1]])
    delta = w_exec - prev_w
    turnover = np.abs(delta).sum(axis=1) / 2.0
    cost = (np.abs(delta) * np.where(delta > 0, BUY_COST, SELL_COST)).sum(axis=1)

    ret_stock = np.zeros((T, N), dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ret_stock[:-1] = open_[1:] / np.where(open_[:-1] > 0, open_[:-1], np.nan) - 1.0
    ret_stock = np.nan_to_num(ret_stock, nan=0.0, posinf=0.0, neginf=0.0)
    bench_ret = np.zeros(T, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        bench_ret[:-1] = bench_o[1:] / np.where(bench_o[:-1] > 0, bench_o[:-1], np.nan) - 1.0
    bench_ret = np.nan_to_num(bench_ret, nan=0.0)

    scale = np.ones(T, dtype=float)
    if te_target is not None:
        active_raw = (w_exec * ret_stock).sum(axis=1) - bench_ret
        for t in range(T):
            if t < TE_LOOKBACK:
                scale[t] = 0.0
                continue
            te_est = float(np.std(active_raw[max(0, t - TE_LOOKBACK):t], ddof=1)) * np.sqrt(TRADING_DAYS_PER_YEAR)
            scale[t] = min(1.0, te_target / te_est) if te_est > 1e-9 else 1.0
    w_total = w_exec * scale[:, None]
    bench_w = 1.0 - w_total.sum(axis=1)
    port_ret = (w_total * ret_stock).sum(axis=1) + bench_w * bench_ret - cost
    return {
        "port_ret": port_ret,
        "bench_ret": bench_ret,
        "active_ret": port_ret - bench_ret,
        "turnover_daily": turnover,
        "cost": cost,
        "w_exec": w_exec,
        "scale": scale,
    }


def metrics_from_series(name: str, res: dict) -> dict:
    """从日收益序列计算相对收益核心指标（年化按 252 交易日复利，TE/IR 年化）。"""
    pr = np.asarray(res["port_ret"], dtype=float)
    br = np.asarray(res["bench_ret"], dtype=float)
    act = pr - br
    years = len(pr) / TRADING_DAYS_PER_YEAR
    port_cum = float(np.prod(1.0 + pr))
    bench_cum = float(np.prod(1.0 + br))
    ann_port = port_cum ** (1.0 / years) - 1.0 if years > 0 and port_cum > 0 else 0.0
    ann_bench = bench_cum ** (1.0 / years) - 1.0 if years > 0 and bench_cum > 0 else 0.0
    sd_act = float(np.std(act, ddof=1)) if len(act) > 1 else 0.0
    te = sd_act * np.sqrt(TRADING_DAYS_PER_YEAR)
    mean_act = float(np.mean(act)) if len(act) else 0.0
    ir = mean_act / sd_act * np.sqrt(TRADING_DAYS_PER_YEAR) if sd_act > 0 else None
    nav_act = np.cumprod(1.0 + act)
    peak = np.maximum.accumulate(np.r_[1.0, nav_act])
    mdd_act = float(np.min(nav_act / peak[1:] - 1.0)) if len(nav_act) else 0.0
    turnover = float(np.sum(res["turnover_daily"])) / years if years > 0 else 0.0
    return {
        "name": name,
        "bars": len(pr),
        "years": round(years, 4),
        "total_return": round(port_cum - 1.0, 6),
        "benchmark_return": round(bench_cum - 1.0, 6),
        "annual_return": round(ann_port, 6),
        "benchmark_annual_return": round(ann_bench, 6),
        "active_annual": round(ann_port - ann_bench, 6),
        "active_cumulative": round(port_cum - bench_cum, 6),
        "te_annual": round(te, 6),
        "ir_annual": round(ir, 6) if ir is not None else None,
        "max_active_drawdown": round(mdd_act, 6),
        "active_win_rate": round(float(np.mean(act > 0)), 6) if len(act) else None,
        "turnover_annual": round(turnover, 4),
        "cost_drag_annual": round(float(np.sum(res["cost"])) / years, 6) if years > 0 else 0.0,
    }
