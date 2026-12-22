# -*- coding: utf-8 -*-
"""指数增强五特征事件层单元测试（纯计算，不依赖 TQ / 数据库）。

五特征契约：
1. 横截面相对：行业内相对强度分位，不是绝对均线多空；
2. 事件化：条件成立当天发事件，而非连续打分；
3. 买回调后确认，不买突破瞬间（要求先回撤、再确认、且是「刚转折」）；
4. 滞回控制换手：进入严、退出松、最短持有 20 日、最长 40 日；
5. 强度只做减法：外部风险刻度只用于禁买/提前退出，绝不参与加分或排序。
"""
from __future__ import annotations

import numpy as np
import pytest

from core.engine.index_event_layer import (
    EventLayerConfig,
    build_event_matrix,
    build_target_weights,
    compute_relative_percentile,
    simulate_portfolio,
)


def test_industry_percentile_uses_industry_rank_and_full_pool_fallback():
    import pandas as pd
    # 3 只 A 行业 + 1 只 B 行业；t0 为基期，t1 个股/行业涨幅差分别为 0.10, 0.05, 0.00, 0.20
    cols = ["A1", "A2", "A3", "B1"]
    close = pd.DataFrame([[10.0] * 4,
                          [10.0 * np.exp(0.10), 10.0 * np.exp(0.05), 10.0,
                           10.0 * np.exp(0.20)]], columns=cols)
    ind_close = pd.DataFrame([[100.0, 100.0], [100.0, 100.0]], columns=["881001", "881002"])
    ind_map = {"A1": "881001", "A2": "881001", "A3": "881001", "B1": "881002"}
    mask = np.ones((2, 4), dtype=bool)

    pct, out_rs = compute_relative_percentile(close, ind_close, ind_map, mask, lookback=1)
    assert np.isclose(out_rs.iloc[1]["A1"], 0.10)
    # A 行业内 rank：A1=1.0, A2=2/3, A3=1/3
    assert np.isclose(pct.iloc[1]["A1"], 1.0)
    assert np.isclose(pct.iloc[1]["A2"], 2.0 / 3)
    assert np.isclose(pct.iloc[1]["A3"], 1.0 / 3)
    # B 行业仅 1 只，回退全池 rank：0.20 为全池最高 = 1.0
    assert np.isclose(pct.iloc[1]["B1"], 1.0)


def test_pit_mask_excludes_stocks_outside_benchmark():
    import pandas as pd
    cols = ["A", "B", "C"]
    close = pd.DataFrame([[10.0] * 3,
                          [10.0 * np.exp(0.30), 10.0 * np.exp(0.10), 10.0 * np.exp(0.20)]],
                         columns=cols)
    ind_close = pd.DataFrame([[100.0], [100.0]], columns=["881001"])
    ind_map = {c: "881001" for c in cols}
    mask = np.array([[False, True, True], [False, True, True]])  # A 不在 PIT 成分内
    pct, _ = compute_relative_percentile(close, ind_close, ind_map, mask, lookback=1)
    assert np.isnan(pct.iloc[1]["A"])
    assert np.isclose(pct.iloc[1]["C"], 1.0)
    assert np.isclose(pct.iloc[1]["B"], 0.5)


def test_event_requires_fresh_turn_not_long_uptrend():
    """持续强势（已涨很久）不发事件；刚从弱势转入强势 + 回调确认才发事件。"""
    import pandas as pd
    T = 40
    idx = pd.date_range("2025-01-01", periods=T, freq="B")
    # 股 1：pct 一直 0.9（强了 40 天）→ 不应发事件
    # 股 2：前 20 天 pct 0.3，第 21 天回撤、第 22 天确认转强到 0.8 → 应发事件
    p1 = np.full(T, 0.90)
    p2 = np.full(T, 0.30)
    p2[20] = 0.62   # 回调日：相对 5 日转弱
    p2[21] = 0.72   # 回调后确认转强（且 5 日前仍 0.30 = 刚转折）
    pct = pd.DataFrame({"LONG_UP": p1, "FRESH_TURN": p2}, index=idx)
    rs_k = pd.DataFrame({"LONG_UP": np.zeros(T), "FRESH_TURN": np.zeros(T)}, index=idx)
    rs_5 = pd.DataFrame({"LONG_UP": np.zeros(T), "FRESH_TURN": np.zeros(T)}, index=idx)
    rs_5.iloc[20, 1] = -0.02
    rs_5.iloc[21, 1] = -0.01
    rs_1 = pd.DataFrame({"LONG_UP": np.zeros(T), "FRESH_TURN": np.zeros(T)}, index=idx)
    rs_1.iloc[21, 1] = 0.01
    swing = pd.DataFrame({"LONG_UP": np.ones(T) * 0.05, "FRESH_TURN": np.ones(T) * 0.05}, index=idx)
    close = pd.DataFrame({"LONG_UP": np.ones(T) * 10.0, "FRESH_TURN": np.ones(T) * 10.0}, index=idx)
    ma20 = close.copy()
    amount = pd.DataFrame({"LONG_UP": np.ones(T) * 5000.0, "FRESH_TURN": np.ones(T) * 5000.0}, index=idx)
    mask = np.ones((T, 2), dtype=bool)
    cfg = EventLayerConfig(min_hold=20, max_hold=40, p_enter=0.70, p_confirm=0.65,
                           lookback=30, min_pullback=0.0)
    feats = dict(dates=idx, codes=list(pct.columns), mask=mask, pct=pct,
                 rs_k=rs_k, rs_5=rs_5, rs_1=rs_1, rs_swing=swing,
                 close=close, ma20=ma20, amount=amount)
    ev = build_event_matrix(feats, cfg)
    assert ev["event"].to_numpy()[:, 0].sum() == 0
    assert ev["fresh_turn"].to_numpy()[21, 1]


def test_hysteresis_min_hold_loose_exit_and_max_hold():
    """进入 0.70 / 退出 0.45 / 最短 20 / 最长 40：弱分位不提前赶人，超时强制退出。"""
    T = 50
    pct = np.full(T, 0.80)
    pct[1:20] = 0.20        # 入场后立即转弱，但最短持有 20 日
    pct[20] = 0.60          # 介于退出 0.45 与进入 0.70 之间（滞回带内）→ 继续持有
    pct[21:40] = 0.80       # 保持强势至最大持有
    pct[40:] = 0.90
    ev = np.zeros((T, 1), dtype=bool)
    ev[0, 0] = True
    cfg = EventLayerConfig(p_enter=0.70, p_exit=0.45, min_hold=20, max_hold=40)
    w, stats = build_target_weights(ev, pct.reshape(T, 1), np.ones((T, 1), dtype=bool), cfg)
    held = (w.sum(axis=1) > 0)
    assert held[:21].all(), "20 日内不得因分位低退出"
    assert held[21:40].all(), "滞回带内与最大持有前应继续持有"
    assert not held[40:].any(), "达到 max_hold 强制退出"
    assert stats["entries"] == 1


def test_strength_is_subtraction_only():
    """高拥挤度禁买/提前退出；低强度不加分、不增加买入。"""
    T = 30
    pct = np.full((T, 2), 0.80)
    ev = np.zeros((T, 2), dtype=bool)
    ev[0, :] = True
    mask = np.ones((T, 2), dtype=bool)
    cfg = EventLayerConfig(p_enter=0.70, p_exit=0.45, min_hold=5, max_hold=40,
                           max_weight=1.0,
                           strength_block_buy=75, strength_exit=85)
    w_none, _ = build_target_weights(ev, pct, mask, cfg)
    risk = np.full((T, 2), 30.0)      # 低强度：与无 risk_score 完全等价
    w_low, _ = build_target_weights(ev, pct, mask, cfg, risk_score=risk)
    assert np.allclose(w_none, w_low)
    assert np.isclose(w_low[1, 0], 0.5) and np.isclose(w_low[1, 1], 0.5)

    risk[0, 1] = 80.0                 # 股 1 拥挤禁买
    w_block, s_block = build_target_weights(ev, pct, mask, cfg, risk_score=risk)
    assert w_block[1, 0] == 1.0 and w_block[1, 1] == 0.0
    assert s_block["blocked_by_risk"] == 1

    risk2 = np.full((T, 2), 30.0)
    risk2[1, 0] = 90.0                # 股 0 入场后拥挤提前退出
    w_exit, _ = build_target_weights(ev, pct, mask, cfg, risk_score=risk2)
    assert w_exit[1, 0] == 0.0 and np.isclose(w_exit[1, 1], 1.0)


def test_execution_is_next_bar_open_no_lookahead():
    """t 日收盘事件只影响 t+1 日开盘持仓；修改 t 日之后事件不改变 t 日执行权重。"""
    T = 8
    pct = np.full((T, 1), 0.80)
    ev = np.zeros((T, 1), dtype=bool)
    ev[2, 0] = True
    cfg = EventLayerConfig(p_enter=0.70, p_exit=0.45, min_hold=3, max_hold=10)
    w, _ = build_target_weights(ev, pct, np.ones((T, 1), dtype=bool), cfg)
    open_ = np.full((T, 1), 10.0)
    bench_o = np.ones(T) * 100.0
    res1 = simulate_portfolio(w, open_, bench_o, cfg, te_target=None)
    ev2 = ev.copy()
    ev2[5, 0] = True
    w2, _ = build_target_weights(ev2, pct, np.ones((T, 1), dtype=bool), cfg)
    res2 = simulate_portfolio(w2, open_, bench_o, cfg, te_target=None)
    assert res1["w_exec"][:3].sum() == 0.0
    assert res1["w_exec"][3, 0] > 0.0
    assert np.allclose(res1["w_exec"][:3], res2["w_exec"][:3])


def test_te_scaling_uses_trailing_60d_only():
    T = 90
    w = np.zeros((T, 1))
    w[60:] = 0.2
    open_ = np.ones((T, 1)) * 10.0
    open_[65:, 0] = np.arange(65, T) * 0.01 + 10.0   # 未来价格变动
    bench_o = np.ones(T) * 100.0
    cfg = EventLayerConfig()
    r1 = simulate_portfolio(w, open_, bench_o, cfg, te_target=0.075)
    w2 = w.copy()
    w2[80:] = 0.9   # 只改未来目标权重
    r2 = simulate_portfolio(w2, open_, bench_o, cfg, te_target=0.075)
    assert np.allclose(r1["scale"][:60], r2["scale"][:60])
    assert np.allclose(r1["port_ret"][:60], r2["port_ret"][:60])
