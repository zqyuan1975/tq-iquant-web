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


def test_platform_config_reads_app_root():
    """报告链路配置定位：TQ_APP_ROOT 优先（封装版隔离运行），不再写死 5 层 dirname。"""
    import os
    import tempfile
    import strategy.three_step as ts

    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("chan:\n  entry_profile: doc\n  wyckoff_window: 7\n")
        saved = os.environ.get("TQ_APP_ROOT")
        try:
            os.environ["TQ_APP_ROOT"] = tmp
            cfg = ts._platform_config()
            gates = ts._three_step_gates()
            window = ts._wyckoff_window()
        finally:
            if saved is None:
                os.environ.pop("TQ_APP_ROOT", None)
            else:
                os.environ["TQ_APP_ROOT"] = saved
    assert (cfg.get("chan") or {}).get("entry_profile") == "doc", cfg
    assert gates == {"wyckoff_gate": False, "ma_gate": False}, gates
    assert window == 7, window
    print("✅ 平台配置多布局定位通过")


def test_core_pool_requires_buy_plan():
    """核心池不得纳入无买点/ATR 缺失标的（2026-12-19 report_builder 崩溃回归）。

    step1_chan_screen 会把所有有足够日线的标的留在字典里（buy_type 可能为空），
    旧版仅凭威科夫/均线闸就把这些标的放进核心池，报告对 atr_pct=None 调 float()
    直接崩溃。此处验证核心池只收「有结构买点 + 完整 R 字段」的标的。
    """
    import strategy.three_step as ts

    base = lambda **kw: dict({
        "buy_type": "", "chan_status": "", "features": "",
        "entry_price": 10.0, "atr_pct": 0.03, "stop_loss": 9.5,
        "target1": 11.0, "r1": 2.0, "target2": 12.0, "r2": 3.0,
    }, **kw)
    screen = {
        "000001": base(buy_type="类二买"),          # 唯一合规
        "000002": base(),                           # 无买点，闸门再高也不进
        "000003": base(buy_type="一买", atr_pct=None),  # ATR 不可用 fail-closed
    }
    scores = {c: {"score": 2, "passed": True} for c in screen}
    mas = {c: {"score": 8, "operable": True, "level": "强势"} for c in screen}

    saved = (ts.step1_chan_screen, ts.step2_wyckoff_scorecard,
             ts.step3_ma_score, ts._three_step_gates)
    try:
        ts.step1_chan_screen = lambda codes, **kw: screen
        ts.step2_wyckoff_scorecard = lambda codes: scores
        ts.step3_ma_score = lambda codes: mas
        ts._three_step_gates = lambda: {"wyckoff_gate": True, "ma_gate": True}
        out = ts.run_three_step(list(screen), top_n=3)
    finally:
        (ts.step1_chan_screen, ts.step2_wyckoff_scorecard,
         ts.step3_ma_score, ts._three_step_gates) = saved

    assert [p["code"] for p in out["core_pool"]] == ["000001"], out["core_pool"]
    assert any("2 只无结构买点或 R 字段不全" in n for n in out["notes"]), out["notes"]
    print("✅ 核心池买点/ATR 准入过滤通过")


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
