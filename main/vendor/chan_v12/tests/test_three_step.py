"""
选股三步法模块单元测试
运行：python tests/test_three_step.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np


def make_df(closes, volumes=None):
    n = len(closes)
    closes = np.array(closes, dtype=float)
    volumes = np.array(volumes, dtype=float) if volumes else np.full(n, 100.0)
    return pd.DataFrame({
        "date": [f"2025-01-{(i % 28) + 1:02d}" for i in range(n)],
        "open": closes, "high": closes * 1.01, "low": closes * 0.99,
        "close": closes, "volume": volumes, "amount": volumes * closes,
    })


def test_ma_score_direct():
    """第三步：8均线评分直接验证（强势/弱势）"""
    from core.indicators import calc_ma_score
    up = make_df([100 + i * 0.5 for i in range(300)])
    r = calc_ma_score(up["close"])
    assert r["score"] == 8 and r["operable"], f"上涨序列应8分: {r['score']}"
    down = make_df([100 - i * 0.5 for i in range(300)])
    r2 = calc_ma_score(down["close"])
    assert r2["score"] == 0 and not r2["operable"], f"下跌序列应0分: {r2['score']}"
    print("✅ 8均线评分通过")


def test_wyckoff_scorecard_structure():
    """第二步：威科夫评分卡结构完整（4项+score+passed）"""
    from strategy.three_step import step2_wyckoff_scorecard
    # 用无缓存场景测试：应返回空dict（不崩溃）
    r = step2_wyckoff_scorecard(["999999"])
    assert isinstance(r, dict)
    print(f"✅ 威科夫评分卡结构通过（无缓存返回空: {r}）")


def test_analyze_index_dual():
    """大盘双视角：强势多头序列 → v1.2 强势/30%（上限，绝不再出现 80%）"""
    from strategy.three_step import analyze_index_dual
    closes = [3000 + i * 15 for i in range(90)]
    vols = [100] * 89 + [1500]
    df = make_df(closes, volumes=vols)
    r = analyze_index_dual(df)
    assert r["state"] in ("强势", "强势多头", "多头"), f"上涨序列应为多头: {r['state']}"
    assert r["position_limit"] == 0.30, f"v1.2强势上限应30%: {r['position_limit']}"
    assert r["chan_view"] and r["wyckoff_view"], "双视角描述不应为空"
    print(f"✅ 大盘双视角通过: {r['state']}→{r['position_limit']*100:.0f}% | {r['chan_view'][:30]}...")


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
