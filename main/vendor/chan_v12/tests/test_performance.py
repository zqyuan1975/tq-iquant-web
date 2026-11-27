"""
绩效统计模块单元测试
运行：python tests/test_performance.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strategy.performance import calc_stats, pair_trades, format_stats_text


def make_trade(code="600276", buy_price=10.0, sell_price=11.0, buy_type="二买+LPS",
               buy_date="2026-01-05", sell_date="2026-01-15", reason="止盈"):
    """构造一笔已平仓交易（pnl_pct 由价格推算）"""
    pnl = (sell_price / buy_price - 1) * 100
    return {
        "code": code, "buy_date": buy_date, "buy_price": buy_price,
        "buy_type": buy_type, "sell_date": sell_date, "sell_price": sell_price,
        "sell_reason": reason, "pnl_pct": round(pnl, 2),
        "hold_days": 10,
    }


def test_calc_stats():
    # 5笔：3盈2亏 → 胜率60%
    trades = [
        make_trade(buy_price=10.0, sell_price=12.0),   # +20%
        make_trade(buy_price=10.0, sell_price=11.0),   # +10%
        make_trade(buy_price=10.0, sell_price=10.5),   # +5%
        make_trade(buy_price=10.0, sell_price=9.0),    # -10%
        make_trade(buy_price=10.0, sell_price=9.5),    # -5%
    ]
    s = calc_stats(trades)
    assert s["n_trades"] == 5
    assert abs(s["win_rate"] - 0.6) < 1e-6, f"胜率应60%: {s['win_rate']}"
    # 盈亏比 = (20+10+5)/(10+5) = 35/15 = 2.333
    assert abs(s["profit_factor"] - 35/15) < 1e-3, f"盈亏比应2.33: {s['profit_factor']}"
    # 最大回撤：权益序列 1.2,1.3,1.35,1.25,1.20 → 峰值1.35，回撤(1.35-1.20)/1.35=11.11%
    assert 0.10 < s["max_drawdown"] < 0.12, f"回撤应~11.1%: {s['max_drawdown']}"
    # 分组统计
    assert s["by_type"]["二买+LPS"]["n"] == 5
    assert abs(s["by_type"]["二买+LPS"]["win_rate"] - 0.6) < 1e-6
    print(f"✅ 绩效统计通过: 胜率{s['win_rate']*100:.0f}% 盈亏比{s['profit_factor']:.2f} 回撤{s['max_drawdown']*100:.1f}%")


def test_calc_stats_empty():
    s = calc_stats([])
    assert s["n_trades"] == 0 and s["note"]
    s2 = calc_stats([make_trade(sell_date=None, reason="持仓中")])  # 未平仓不计
    assert s2["n_trades"] == 0
    print("✅ 空/未平仓统计通过")


def test_calc_stats_all_win():
    # 全胜 → 盈亏比∞（999）
    trades = [make_trade(buy_price=10.0, sell_price=12.0) for _ in range(3)]
    s = calc_stats(trades)
    assert s["win_rate"] == 1.0
    assert s["profit_factor"] == 999.0
    print("✅ 全胜盈亏比∞通过")


def test_pair_trades():
    # 买入2笔 + 卖出1笔 → 配对1笔，另一笔持仓中
    records = [
        {"action": "buy", "code": "600276", "name": "恒瑞", "price": 10.0, "type": "二买+LPS", "date": "2026-01-05"},
        {"action": "buy", "code": "600276", "name": "恒瑞", "price": 9.0, "type": "一买+Spring", "date": "2026-01-20"},
        {"action": "sell", "code": "600276", "price": 11.0, "reason": "止盈", "date": "2026-01-15"},
    ]
    closed = pair_trades(records)
    done = [t for t in closed if t["sell_date"]]
    holding = [t for t in closed if not t["sell_date"]]
    assert len(done) == 1, f"应配对1笔: {len(done)}"
    assert abs(done[0]["pnl_pct"] - 10.0) < 1e-6, f"盈亏应+10%: {done[0]['pnl_pct']}"
    assert done[0]["hold_days"] == 10
    assert len(holding) == 1 and holding[0]["sell_reason"] == "持仓中"
    print(f"✅ 交易配对通过: 平仓{done[0]['pnl_pct']}% 持仓{len(holding)}笔")


def test_format_stats():
    trades = [make_trade()]
    s = calc_stats(trades)
    text = format_stats_text(s, "测试统计")
    assert "测试统计" in text and "胜率" in text
    print("✅ 统计格式化通过")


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
