# -*- coding: utf-8 -*-
"""回测单笔金额上限：参数一致性校验与带数字告警（2026-11-24）。

只验证诊断文案与成因判定，不触发回测、不改任何参数。
"""
from types import SimpleNamespace

from core.services.backtest_service import (
    build_amount_cap_precheck, build_amount_cap_warning,
)


def _s(moa=500000, ratio=0.05, capital=1.0, name="s1"):
    return SimpleNamespace(max_order_amount=moa, single_open_ratio=ratio,
                           capital_ratio=capital, name=name)


def test_compounding_crossing_reports_threshold_date_and_advice():
    snaps = [
        {"snap_date": "2017-07-27", "total_value": 9_500_000},
        {"snap_date": "2017-07-28", "total_value": 10_128_075.9},
    ]
    text = build_amount_cap_warning(
        [_s()], {"buy_orders": 4268, "amount_cap_hits": 3389}, snaps)

    assert text is not None
    assert "3389/4268" in text and "79.4%" in text
    # 阈值权益 = 500000 / 5%（capital_ratio=1）
    assert "10,000,000 元" in text
    assert "2017-07-28" in text and "10,128,076" in text
    assert "复利增长" in text
    assert "equity_cap 设为 ≤ 10,000,000 元" in text
    # 按区间最高权益反推的单仓比例：500000 / 10128075.9 ≈ 4.94%
    assert "4.94%" in text


def test_abnormal_order_amount_when_equity_never_crosses():
    snaps = [{"snap_date": "2025-01-02", "total_value": 800_000}]
    text = build_amount_cap_warning(
        [_s()], {"buy_orders": 1500, "amount_cap_hits": 130}, snaps)

    assert text is not None
    assert "订单金额本身异常" in text
    assert "800,000" in text and "未越过阈值" in text
    assert "max_order_amount" in text
    # 不是容量错配，不应建议调 equity_cap
    assert "equity_cap" not in text


def test_fixed_sizing_reports_parameter_overrun():
    text = build_amount_cap_warning(
        [_s(moa=30000, ratio=0.05)],
        {"buy_orders": 100, "amount_cap_hits": 10},
        [{"snap_date": "2026-01-02", "total_value": 2_000_000}],
        position_sizing="fixed", initial_capital=1_000_000)

    assert text is not None
    assert "fixed 口径" in text
    assert "50,000" in text and "30,000" in text
    assert "3.00%" in text  # 30000 / 1000000


def test_cap_inconsistency_warns_even_without_actual_hits():
    text = build_amount_cap_warning(
        [_s()], {"buy_orders": 100, "amount_cap_hits": 0},
        [{"snap_date": "2026-01-02", "total_value": 1_000_000}],
        equity_cap=12_000_000)

    assert text is not None
    assert "未实际触发缩量" in text
    assert "参数不一致" in text
    assert "600,000" in text  # 1200 万 × 5%


def test_no_warning_when_cap_rarely_hit_and_equity_below_threshold():
    snaps = [{"snap_date": "2026-01-02", "total_value": 1_000_000}]
    assert build_amount_cap_warning(
        [_s()], {"buy_orders": 1000, "amount_cap_hits": 10}, snaps) is None
    # 无上限配置 / 无买入 → 静默
    assert build_amount_cap_warning([], {"buy_orders": 100,
                                         "amount_cap_hits": 90}) is None


def test_precheck_catches_equity_cap_and_starting_equity():
    text = build_amount_cap_precheck([_s()], "dynamic", 12_000_000, 1_000_000)
    assert text is not None
    assert "600,000" in text and "10,000,000" in text
    assert "建议" in text

    start_over = build_amount_cap_precheck(
        [_s()], "dynamic", None, 12_000_000)
    assert start_over is not None and "起始权益" in start_over

    assert build_amount_cap_precheck(
        [_s()], "dynamic", 5_000_000, 1_000_000) is None


def _eqw_s(cap=800000, pct=0.10):
    return SimpleNamespace(
        max_order_amount=cap, max_order_pct_equity=None, capital_ratio=1.0,
        single_open_ratio=0.02, single_position_cap_pct=pct, name="eqw",
        unlimited_equal_weight_enabled=True)


def test_eqw_warning_uses_mode_specific_text_without_slot_formula():
    """等权模式：独立文案，不出现 single_open_ratio / 阈值权益 / 0.66% 等口径。"""
    decisions = [
        {"gate": "order_amount_cap", "action": "shrink",
         "bar_time": "2021-01-04", "strategy_id": 1, "stock_code": "600000.SH",
         "actual_value": 300000, "requested_qty": 500, "final_qty": 300,
         "message": "等权批次单笔上限削量：…"},
        {"gate": "order_amount_cap", "action": "shrink",
         "bar_time": "2021-01-04", "strategy_id": 1, "stock_code": "600000.SH",
         "actual_value": 200000, "requested_qty": 400, "final_qty": 300,
         "message": "等权批次单笔上限削量：…"},
        # 执行端二道防线同一 gate：按 requested/final × 价 折算削量
        {"gate": "order_amount_cap", "action": "shrink",
         "bar_time": "2021-01-05", "strategy_id": 1, "stock_code": "600001.SH",
         "actual_value": 6000, "requested_qty": 800, "final_qty": 600,
         "message": "单笔最大金额缩量：…"},
    ]
    trades = [
        SimpleNamespace(trade_type="BUY", amount=800000),
        SimpleNamespace(trade_type="BUY", amount=700000),
    ]
    snaps = [
        {"snap_date": "2021-01-04", "total_value": 12_000_000},
        {"snap_date": "2026-12-18", "total_value": 120_000_000},
    ]

    text = build_amount_cap_warning(
        [_eqw_s()], {"buy_orders": 100, "amount_cap_hits": 2542}, snaps,
        initial_capital=12_000_000, decisions=decisions, trades=trades)

    assert text is not None
    assert "等权模式" in text
    # 削量笔数按订单去重（同一 bar/策略/代码只算 1 笔）+ 1 笔执行端 = 2 笔
    assert "削量 2/100 笔买入（2.0%）" in text
    # 削量金额 = 30 万 + 20 万 + (800-600)×10 = 50.2 万
    assert "累计削掉 502,000 元" in text
    assert "削量后平均单笔金额 750,000 元" in text
    # 80 万 / 1200 万 = 6.67%；80 万 / 1.2 亿 = 0.67%
    assert "首日 6.67%" in text and "期末 0.67%" in text
    assert "单仓上限 10.00%" in text
    # 不得复用固定名额模式的口径与建议
    assert "single_open_ratio" not in text
    assert "阈值权益" not in text
    assert "0.66" not in text
    assert "40,000,000" not in text


def test_eqw_warning_silent_without_cap_hits():
    assert build_amount_cap_warning(
        [_eqw_s()], {"buy_orders": 100, "amount_cap_hits": 0},
        [{"snap_date": "2021-01-04", "total_value": 12_000_000}],
        initial_capital=12_000_000, decisions=[], trades=[]) is None
