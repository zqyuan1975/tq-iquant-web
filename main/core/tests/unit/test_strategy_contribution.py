"""策略级收益贡献归因单测（2026-12-26）。

口径：组合级风险收益统计不变；策略级主口径改为「对组合日 P&L 的贡献」，
Σ贡献 = 组合 P&L、Σ累计贡献率 = 组合总收益率。分账现金账仅作辅助视图，
允许为负并显式标注（负现金 = 跨策略无息融资，不是独立资金隔离）。
"""
from datetime import date
from types import SimpleNamespace

from core.services import backtest_service as svc


def _row(d, total, cash=None, market=None, sid=None, target_type="portfolio"):
    return SimpleNamespace(
        snap_date=d,
        total_value=total,
        cash=total if cash is None else cash,
        market_value=0.0 if market is None else market,
        target_id=sid if sid is not None else 1,
        target_type=target_type,
    )


def test_contribution_sums_to_portfolio_pnl_exactly():
    """两策略分账净值因跨策略借现金出现 -600 万透支，贡献归因仍逐日精确勾稽。"""
    d1, d2, d3 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    initial = 1_000_000.0
    # 组合：100万 → 110万 → 105万（首日 +10万，次日 -5万）
    p_snaps = [_row(d1, 1_100_000), _row(d2, 1_100_000), _row(d3, 1_050_000)]
    # 策略 1、2 期初各 50 万；策略 1 借了策略 2 的现金（-20 万）
    s_snaps = [
        _row(d1, 550_000, cash=-200_000, market=750_000, sid=1),
        _row(d1, 550_000, cash=550_000, market=0, sid=2),
        _row(d2, 590_000, cash=-180_000, market=770_000, sid=1),
        _row(d2, 510_000, cash=510_000, market=0, sid=2),
        _row(d3, 520_000, cash=-230_000, market=750_000, sid=1),
        _row(d3, 530_000, cash=530_000, market=0, sid=2),
    ]
    contribs, summary = svc.build_strategy_contributions(
        p_snaps, s_snaps, initial_capital=initial,
        strategy_params=[{"strategy_id": 1, "capital_ratio": 0.5},
                         {"strategy_id": 2, "capital_ratio": 0.5}],
    )
    by_id = {c["strategy_id"]: c for c in contribs}
    # 首日组合 P&L +10 万 = 策略1 +5万 + 策略2 +5万
    assert abs(by_id[1]["curve"][0]["contribution_amount"] - 50_000) < 1e-6
    assert abs(by_id[2]["curve"][0]["contribution_amount"] - 50_000) < 1e-6
    # 次日组合 P&L 0 = 策略1 +4万 + 策略2 -4万 → 累计 9万 / 1万
    assert abs(by_id[1]["curve"][1]["contribution_amount"] - 90_000) < 1e-6
    assert abs(by_id[2]["curve"][1]["contribution_amount"] - 10_000) < 1e-6
    # 累计贡献率之和 = 组合总收益率 5%
    assert abs(sum(c["contribution_rate"] for c in contribs) - 0.05) < 1e-9
    assert abs(summary["contribution_sum_rate"] - 0.05) < 1e-9
    assert abs(summary["max_daily_reconciliation_error"]) < 1e-6
    # 负现金辅助字段
    assert by_id[1]["overdrawn"] is True
    assert by_id[1]["min_ledger_cash"] == -230_000
    assert by_id[2]["overdrawn"] is False
    assert summary["has_overdrawn"] is True


def test_external_cashflow_normalized_to_portfolio_pnl():
    """组合出金等外部流导致 Σ分账变化 ≠ 组合 P&L 时，按分账变化比例归一到组合 P&L。"""
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    initial = 1_000_000.0
    p_snaps = [_row(d1, 900_000), _row(d2, 900_000)]
    # 出金 20 万被按比例分摊：两策略各 -10 万（账户现金减少，并非亏损）
    s_snaps = [
        _row(d1, 400_000, cash=400_000, sid=1),
        _row(d1, 400_000, cash=400_000, sid=2),
        _row(d2, 400_000, cash=400_000, sid=1),
        _row(d2, 400_000, cash=400_000, sid=2),
    ]
    contribs, summary = svc.build_strategy_contributions(
        p_snaps, s_snaps, initial_capital=initial,
        strategy_params=[{"strategy_id": 1, "capital_ratio": 0.5},
                         {"strategy_id": 2, "capital_ratio": 0.5}],
    )
    assert abs(sum(c["contribution_amount"] for c in contribs) - (-100_000)) < 1e-6
    assert abs(sum(c["contribution_rate"] for c in contribs) - (-0.1)) < 1e-9
    assert summary["normalized_days"] >= 1
    assert abs(summary["max_daily_reconciliation_error"]) < 1e-6


def test_stateless_strategy_has_zero_contribution():
    """0 成交且无持仓的策略不产生贡献，其余策略贡献和仍等于组合 P&L。"""
    d1 = date(2026, 1, 1)
    initial = 1_000_000.0
    p_snaps = [_row(d1, 1_020_000)]
    s_snaps = [
        _row(d1, 520_000, cash=20_000, market=500_000, sid=1),
        _row(d1, 500_000, cash=500_000, market=0, sid=2),
    ]
    contribs, _ = svc.build_strategy_contributions(
        p_snaps, s_snaps, initial_capital=initial,
        strategy_params=[{"strategy_id": 1, "capital_ratio": 0.5},
                         {"strategy_id": 2, "capital_ratio": 0.5}],
        stateless_sids={2},
    )
    by_id = {c["strategy_id"]: c for c in contribs}
    assert by_id[1]["contribution_amount"] == 20_000
    assert by_id[2]["contribution_amount"] == 0
    assert by_id[2]["no_equity_curve"] is True


def test_single_strategy_contribution_equals_portfolio_total_return():
    """单策略场景贡献率 = 组合总收益率（与组合卡逐位一致）。"""
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    p_snaps = [_row(d1, 1_030_000), _row(d2, 1_010_000)]
    s_snaps = [
        _row(d1, 1_030_000, cash=30_000, market=1_000_000, sid=7),
        _row(d2, 1_010_000, cash=10_000, market=1_000_000, sid=7),
    ]
    contribs, _ = svc.build_strategy_contributions(
        p_snaps, s_snaps, initial_capital=1_000_000.0,
        strategy_params=[{"strategy_id": 7, "capital_ratio": 1.0}],
    )
    assert abs(contribs[0]["contribution_rate"] - 0.01) < 1e-12
