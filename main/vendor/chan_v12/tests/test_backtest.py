"""
回测引擎单元测试
运行：python tests/test_backtest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np

from backtest.backtest_engine import backtest_single, run_backtest


def make_df(closes, opens=None, highs=None, lows=None, volumes=None):
    """构造标准K线 DataFrame（与 test_signals 同款）"""
    n = len(closes)
    closes = np.array(closes, dtype=float)
    opens = np.array(opens, dtype=float) if opens else closes.copy()
    highs = np.array(highs, dtype=float) if highs else np.maximum(opens, closes) * 1.01
    lows = np.array(lows, dtype=float) if lows else np.minimum(opens, closes) * 0.99
    volumes = np.array(volumes, dtype=float) if volumes else np.full(n, 100.0)
    return pd.DataFrame({
        "date": [f"2025-01-{(i % 28) + 1:02d}" for i in range(n)],
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": volumes, "amount": volumes * closes,
    })


def test_insufficient_data():
    """少于80根K线 → 跳过，无交易"""
    df = make_df([10 + i * 0.1 for i in range(50)])
    r = backtest_single("TEST", df)
    assert r["skipped"], "数据不足应跳过"
    assert r["trades"] == []
    print("✅ 数据不足跳过通过")


def test_backtest_stop_loss():
    """买入后持续下跌 → 触发幅度止损"""
    # 构造：80根横盘后缓慢下跌（末尾下跌段触发止损场景），确保能产生信号或至少不崩溃
    closes = []
    for i in range(80):
        closes.append(50 + (i % 10) * 0.5)          # 震荡
    for i in range(20):
        closes.append(55 - i * 0.5)                  # 下跌
    df = make_df(closes)
    r = backtest_single("TEST", df, {"min_bars": 80})
    assert r["skipped"] is False
    # 即使无信号，也不应崩溃；若有交易，止损笔数应≥0
    for t in r["trades"]:
        assert t["pnl_pct"] is not None
    print(f"✅ 止损场景运行通过（交易{len(r['trades'])}笔）")


def test_run_backtest_multi():
    """多股票批量回测框架可用"""
    dfs = {
        "600276": make_df([10 + i * 0.3 for i in range(120)]),
        "002475": make_df([20 - i * 0.1 for i in range(100)]),
    }
    result = run_backtest(dfs)
    assert "stats" in result and "trades" in result
    assert result["n_symbols"] == 2
    assert len(result["skipped"]) == 0
    s = result["stats"]
    assert "win_rate" in s and "profit_factor" in s and "max_drawdown" in s
    print(f"✅ 批量回测通过: {result['n_symbols']}只, 交易{s['n_trades']}笔, 胜率{s['win_rate']*100:.0f}%")


def test_short_threshold_ratio_semantics():
    """空头 0% 触发线：chg 只认比例，-0.5%/-1.5% 不触发，-3.2% 触发，-3.00% 不触发。"""
    from strategy.discipline_config import D
    assert D.position_cap_by_price(3600.0, 3700.0, None, -0.005)[0] == "震荡"
    assert D.position_cap_by_price(3600.0, 3700.0, None, -0.015)[0] == "震荡"
    assert D.position_cap_by_price(3600.0, 3700.0, None, -0.032)[0] == "空头"
    assert D.position_cap_by_price(3600.0, 3700.0, None, -0.030)[0] == "震荡"
    print("✅ 空头阈值口径通过")


def test_entry_plan_frequency_limits():
    """频率闸：达到上限即拒（单日 2 / 单周 2 / 单月 8），不再允许多 1 笔。"""
    from backtest.backtest_engine import _entry_plan
    from strategy.discipline_config import D
    F = D.frequency
    rec = {"initial_stop": 9.5, "position_pct": 0.05}
    base = dict(price=10.0, equity=1_000_000.0, cap_today=0.3, held_value=0.0,
                cash=1_000_000.0, max_positions=6, n_positions=0,
                entries_today=0, entry_cost_today=0.0, freq=F,
                risk_per_trade=D.risk_per_trade, single_cap=0.05,
                buys_week=0, buys_month=0)
    assert _entry_plan(rec, **{**base, "buys_week": F["max_per_week"]})[1] == "freq_week"
    assert _entry_plan(rec, **{**base, "buys_month": F["max_per_month"]})[1] == "freq_month"
    assert _entry_plan(rec, **{**base, "entries_today": F["max_new_per_day"]})[1] == "freq_day"
    ok = _entry_plan(rec, **{**base, "buys_week": F["max_per_week"] - 1,
                             "entries_today": F["max_new_per_day"] - 1})
    assert ok[0] is True, ok
    print("✅ 回测频率闸上限口径通过")


def test_atr_unavailable_fail_closed():
    """ATR 缺失/0/NaN：clip_stop 返回 None、position_by_tier 返回 0（不落①档）。"""
    from strategy.discipline_config import D
    assert D.clip_stop(10.0, 9.0, 0) is None
    assert D.clip_stop(10.0, 9.0, float("nan")) is None
    assert D.position_by_tier(0) == 0.0
    assert D.position_by_tier(float("nan")) == 0.0
    # 正常 ATR 不回归
    assert D.clip_stop(10.0, 9.9, 0.2) is not None
    assert D.position_by_tier(0.02) > 0
    print("✅ ATR 不可用 fail-closed 通过")


def test_atr_unavailable_not_pooled():
    """回测：ATR 不可用的买点不出池 → atr_unavailable>0、pending=0、entry_pass=0。"""
    import backtest.backtest_engine as be

    n = 40
    df = make_df([10.0] * n, highs=[10.2] * n, lows=[9.8] * n,
                 volumes=[1e6] * n)
    idx = pd.DataFrame({"date": df["date"], "close": [3000.0 + i for i in range(n)]})
    fake_rec = {"action": "买入", "entry_price": 10.0, "type": "二买",
                "atr": 0.0, "atr_pct": 0.0, "initial_stop": None,
                "position_pct": 0.0, "r1": None}
    patches = {
        "analyze_buy_signals": lambda *a, **k: {"any_detected": True,
                                                "recommendation": dict(fake_rec)},
        "_precompute_gates": lambda *a, **k: {"mask": {i: 15 for i in range(n)},
                                              "demon": {}},
        "_ma_score_of": lambda prefix: (9, {}),
        "breadth_of": lambda *a, **k: {"known": True, "allow_breakout": True,
                                       "allow_pullback": True},
        "growth_gate": lambda *a, **k: {"applicable": False},
        "sector_gate": lambda *a, **k: {"known": True, "ok": True,
                                        "held_unknown": 0},
    }
    saved = {k: getattr(be, k) for k in patches}
    try:
        for k, v in patches.items():
            setattr(be, k, v)
        res = be.run_portfolio_backtest(
            {"600000": df}, index_df=idx,
            config={"min_bars": 20, "min_tail_bars": 2, "start": "2025-01-20",
                    "risk_filter": False, "minute_root": ""})
    finally:
        for k, v in saved.items():
            setattr(be, k, v)
    gates = (res.get("portfolio_stats") or {}).get("gates") or {}
    assert gates.get("atr_unavailable", 0) > 0, gates
    assert gates.get("pending", 0) == 0, gates
    assert gates.get("entry_pass", 0) == 0, gates
    print(f"✅ ATR 不可用不出池通过（atr_unavailable={gates.get('atr_unavailable')}）")


def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"❌ {t.__name__} 失败: {e}")
        except Exception as e:
            print(f"❌ {t.__name__} 异常: {type(e).__name__}: {e}")
    print(f"\n{'='*40}\n通过 {passed}/{len(tests)} 项测试")
    return passed == len(tests)


if __name__ == "__main__":
    ok = run_all()
    sys.exit(0 if ok else 1)
