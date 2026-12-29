# -*- coding: utf-8 -*-
"""指数增强（ETF 核心 + hybrid 卫星）纯计算内核单测。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from core.engine.index_enhancement import (
    REBALANCE_MODES,
    compose_core_satellite,
    derive_relative_metrics,
    normalize_config,
    normalize_satellite_params,
)


def _dates(n: int, start: date = date(2026, 1, 5)) -> list[date]:
    # 跳过周末，生成连续交易日序列（无需交易日历，纯合成）
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _series(dates, fn):
    return {d: fn(i) for i, d in enumerate(dates)}


def test_normalize_config_defaults_and_validation():
    patch, err = normalize_config({"name": "默认", "portfolio_strategy_id": 1})
    assert err is None
    assert patch["etf_code"] == "512500.SH"
    assert patch["core_weight"] == pytest.approx(0.8)
    assert patch["rebalance_mode"] == "threshold"
    assert patch["satellite_exit_mode"] == "hybrid"
    assert patch["satellite_time_stop_bars"] == 20

    for bad in (
        {"core_weight": 1.2},
        {"core_weight": -0.1},
        {"rebalance_mode": "monthly"},
        {"satellite_exit_mode": "bogus"},
        {"satellite_time_stop_bars": 0},
        # signal/hybrid 必填天数（2026-12-22）：显式清空也要拒绝
        {"satellite_exit_mode": "signal", "satellite_time_stop_bars": None},
        {"rebalance_threshold": -0.01},
        {"etf_commission_rate": -1},
    ):
        _, e = normalize_config({"name": "x", "portfolio_strategy_id": 1, **bad})
        assert e is not None, bad


def test_buy_hold_trades_only_on_first_day_and_weight_drifts():
    ds = _dates(6)
    etf_open = _series(ds, lambda i: 10.0)
    # ETF 连续上涨，权重自然上升
    etf_close = _series(ds, lambda i: 10.0 + i * 0.5)
    sat = _series(ds, lambda i: 10_000_000.0)  # 卫星净值不变
    bench = _series(ds, lambda i: 1000.0 * (1 + 0.02 * i))

    rows, metrics = compose_core_satellite(
        ds, sat, etf_open, etf_close, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        rebalance_mode="buy_hold",
    )
    assert len(rows) == 6
    assert rows[0]["trade_shares"] > 0
    assert all(r["trade_shares"] == 0 for r in rows[1:])
    # 首日目标 800 万，100 份整手 + 滑点/费用 → 成交约 799.98 万
    assert 7_980_000 < rows[0]["trade_amount"] < 8_010_000
    assert rows[-1]["core_weight_actual"] > 0.8
    assert metrics["core_trade_days"] == 1


def test_threshold_rebalance_triggers_next_open_only_when_deviating():
    ds = _dates(30)
    etf_open = _series(ds, lambda i: 10.0)
    etf_close = _series(ds, lambda i: 10.0)
    sat = _series(ds, lambda i: 2_000_000.0)
    bench = _series(ds, lambda i: 1000.0)

    rows, metrics = compose_core_satellite(
        ds, sat, etf_open, etf_close, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        rebalance_mode="threshold", rebalance_threshold=0.02,
    )
    # 恒定价格下不会触发再平衡；首日建仓后仅 1 个交易日有成交
    assert metrics["core_trade_days"] == 1
    assert all(r["core_weight_actual"] == pytest.approx(0.8, abs=0.002) for r in rows)

    # ETF 单独大涨使核心权重偏离 >2% → 次日开盘减仓
    etf_close2 = dict(etf_close)
    for d in ds[1:]:
        etf_close2[d] = 12.0  # 核心市值 20% 上涨 → 权重 ~83%
    rows2, metrics2 = compose_core_satellite(
        ds, sat, etf_open, etf_close2, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        rebalance_mode="threshold", rebalance_threshold=0.02,
    )
    assert metrics2["core_trade_days"] >= 2
    assert rows2[2]["trade_shares"] < 0  # 次日开盘减核心
    assert rows2[-1]["core_weight_actual"] == pytest.approx(0.8, abs=0.01)


def test_daily_rebalance_keeps_weight_and_zero_tracking_error_when_identical():
    ds = _dates(10)
    px = _series(ds, lambda i: 10.0 + 0.1 * i)
    bench = {d: v * 100.0 for d, v in px.items()}
    sat = _series(ds, lambda i: 2_000_000.0 * (1 + 0.01 * i))

    rows, metrics = compose_core_satellite(
        ds, sat, px, px, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        rebalance_mode="daily",
    )
    assert all(r["core_weight_actual"] == pytest.approx(0.8, abs=0.005) for r in rows)
    assert metrics["te_annual"] is not None
    assert metrics["ir_annual"] is not None
    assert metrics["total_closed_days"] == len(ds)
    assert metrics["version"] == "idx_enh_v1"


def test_total_return_index_cutoff_and_metrics_keys():
    ds = _dates(8)
    px = _series(ds, lambda i: 10.0)
    bench = _series(ds, lambda i: 1000.0)
    tr = {d: 1000.0 * (1 + 0.001 * i) for i, d in enumerate(ds[:5])}
    rows, metrics = compose_core_satellite(
        ds, _series(ds, lambda i: 2_000_000.0), px, px, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        total_return_close=tr,
    )
    assert len(rows) == 8
    assert metrics["total_return_benchmark"]["bars"] == 5
    assert -1.0 < metrics["total_return_benchmark"]["active_annual"] < 1.0


def test_rebalance_moves_money_once_and_loses_only_fee():
    """资金守恒（2026-12-22 修复双重计价）：买入/卖出核心腿只缩放卫星规模，
    不得同时改动接收方现金；单笔调仓前后总资产变化仅等于该笔费用。

    覆盖两个方向：卫星大涨 → 核心权重低于目标 → 次日开盘买核心；
    卫星大跌 → 核心权重高于目标 → 次日开盘卖核心。价格恒定（开盘=前收=收盘），
    因此调仓日除费用外不应有任何总资产变化。
    """
    ds = _dates(6)
    px = 10.0
    etf_open = {d: px for d in ds}
    etf_close = {d: px for d in ds}
    bench = {d: 1000.0 for d in ds}

    for jump, expect_sign in ((1.30, 1), (0.70, -1)):
        sat = {ds[0]: 1_000_000.0, ds[1]: 1_000_000.0 * jump}
        for d in ds[2:]:
            sat[d] = sat[ds[1]]
        rows, _ = compose_core_satellite(
            ds, sat, etf_open, etf_close, bench,
            initial_capital=10_000_000.0, core_weight=0.8,
            rebalance_mode="threshold", rebalance_threshold=0.02,
        )
        # 第 2 个交易日（idx=1）收盘决定调仓，第 3 个交易日（idx=2）开盘执行
        trade = rows[2]
        assert trade["trade_shares"] * expect_sign > 0, jump
        # 滑点成本 = |成交股数×收盘价 − 实际成交额|（价格恒定，只有滑点价差）
        slip = abs(abs(trade["trade_shares"]) * etf_close[ds[2]] - trade["trade_amount"])
        delta = trade["total_value"] - rows[1]["total_value"]
        assert delta == pytest.approx(-(trade["fee"] + slip), abs=0.01), jump
        # 不得出现「卫星缩水 + 核心现金同步减少（或反向）」的双重计价
        assert abs(delta) < abs(trade["trade_amount"]) * 0.5, jump


def test_relative_risk_metrics_and_yearly_breakdown():
    """相对收益口径指标与分年度拆分：跨两年时逐年可勾稽、Beta/波动/跟踪偏离有效。"""
    ds = _dates(260, date(2025, 12, 20))
    px = _series(ds, lambda i: 10.0 * (1 + 0.001 * i))
    bench = _series(ds, lambda i: 1000.0 * (1 + 0.0008 * i))
    sat = _series(ds, lambda i: 2_000_000.0 * (1 + 0.0012 * i))
    rows, metrics = compose_core_satellite(
        ds, sat, px, px, bench,
        initial_capital=10_000_000.0, core_weight=0.8,
        rebalance_mode="daily",
    )
    assert metrics["active_cumulative"] == pytest.approx(
        metrics["total_return"] - metrics["benchmark_return"], abs=1e-5)
    assert 0.0 <= metrics["active_win_rate"] <= 1.0
    assert metrics["mean_abs_active_daily"] >= 0.0
    assert metrics["vol_annual"] is not None and metrics["benchmark_vol_annual"] is not None
    # 再平衡双重计价修复后（2026-12-22），组合日收益 ≈ 0.8×ETF + 0.2×卫星，
    # beta 由资金流独立复算应一致；旧实现每笔调仓凭空加减一个成交额 → beta 被压低。
    def _nav(d):
        return 0.8 * px[d] / px[ds[0]] + 0.2 * sat[d] / sat[ds[0]]
    pr = [_nav(ds[i]) / _nav(ds[i - 1]) - 1 for i in range(1, len(ds))]
    br = [bench[ds[i]] / bench[ds[i - 1]] - 1 for i in range(1, len(ds))]
    mp = sum(pr) / len(pr)
    mb = sum(br) / len(br)
    cov = sum((a - mp) * (b - mb) for a, b in zip(pr, br)) / (len(pr) - 1)
    var_b = sum((b - mb) ** 2 for b in br) / (len(br) - 1)
    assert metrics["beta"] == pytest.approx(cov / var_b, abs=0.02)
    assert 0.5 < metrics["beta"] < 2.0
    assert metrics["benchmark_max_drawdown"] <= 0.0
    assert {y["year"] for y in metrics["yearly"]} == {"2025", "2026"}
    assert sum(y["bars"] for y in metrics["yearly"]) == len(rows)
    for y in metrics["yearly"]:
        assert y["active_return"] == pytest.approx(
            y["total_return"] - y["benchmark_return"], abs=1e-5)
        assert y["te_annual"] is not None and y["ir_annual"] is not None
    # 老 run 回看现算与新算同源（给定 initial_capital 时逐字段一致）
    derived = derive_relative_metrics(rows, initial_capital=10_000_000.0)
    for key, val in derived.items():
        assert metrics[key] == val


def test_satellite_params_whitelist_and_drift_guard():
    """卫星覆盖参数白名单校验：默认不漂移、非法/越界字段一律 400。"""
    assert normalize_satellite_params(None) == ({}, None)
    assert normalize_satellite_params({}) == ({}, None)
    ok, err = normalize_satellite_params({
        "fee_reserve_enabled": True,
        "capacity_model": "sqrt",
        "capacity_impact_k": 0.1,
        "limit_fill_enabled": True,
        "oos_gate_min_ratio": 0.3,
    })
    assert err is None and ok["capacity_model"] == "sqrt"
    # 未知字段、指增专属字段、资金池实验字段均不得透传
    for bad in ({"bogus": 1}, {"pool_pit_enabled": False}, {"exit_mode": "signal"},
                {"time_stop_bars": 10}, {"loan_model_plan": {}}, {"pairing_plan_id": 3}):
        cleaned, err = normalize_satellite_params(bad)
        assert err is not None and err[0] == 400, bad
    # 枚举与类型校验
    for bad in ({"capacity_model": "bogus"}, {"oos_gate_min_ratio": "abc"},
                {"industry_settings": [1, 2]}):
        cleaned, err = normalize_satellite_params(bad)
        assert err is not None and err[0] == 400, bad
    # normalize_config 落库列名与快照冻结
    patch, err = normalize_config({
        "name": "指增", "portfolio_strategy_id": 1,
        "satellite_params": {"fee_reserve_enabled": True},
    })
    assert err is None
    assert "\"fee_reserve_enabled\": true" in patch["satellite_params_json"]
    patch2, err2 = normalize_config({"name": "指增", "portfolio_strategy_id": 1})
    assert err2 is None and "satellite_params_json" not in patch2
