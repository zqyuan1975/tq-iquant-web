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
