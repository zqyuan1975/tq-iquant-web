"""
信号判定单元测试 — 用合成K线验证核心算法
运行：python tests/test_signals.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np


def make_df(closes, opens=None, highs=None, lows=None, volumes=None):
    """构造标准K线 DataFrame"""
    n = len(closes)
    closes = np.array(closes, dtype=float)
    opens = np.array(opens, dtype=float) if opens else closes.copy()
    highs = np.array(highs, dtype=float) if highs else np.maximum(opens, closes) * 1.01
    lows = np.array(lows, dtype=float) if lows else np.minimum(opens, closes) * 0.99
    volumes = np.array(volumes, dtype=float) if volumes else np.full(n, 100.0)
    return pd.DataFrame({
        "date": [f"2024-01-{i+1:02d}" for i in range(n)],
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": volumes, "amount": volumes * closes,
    })


def test_fractal():
    from core.indicators import find_fractals
    df = make_df([10, 11, 12, 13, 12, 11, 10, 11, 12])
    fd = find_fractals(df)
    types = fd["fractal_type"].tolist()
    # 索引3为顶（13最高），索引6为底（10最低）
    assert "top" in types, f"应检测到顶分型: {types}"
    assert "bottom" in types, f"应检测到底分型: {types}"
    print("✅ 分型检测通过")


def test_ma_macd():
    from core.indicators import ma, macd
    df = make_df(list(range(1, 31)))
    assert abs(ma(df["close"], 5).iloc[-1] - 28.0) < 1e-6, "MA5计算错误"
    m = macd(df["close"])
    assert len(m) == 30 and "dif" in m.columns and "macd_bar" in m.columns
    print("✅ MA/MACD 计算通过")


def test_volume_state():
    from core.indicators import volume_state, vol_ma
    # 当日量200，VOL5=(100*4+200)/5=120，比值1.67>1.5 → 重度放量
    vols = [100]*4 + [200]
    df = make_df([10]*5, volumes=vols)
    st = volume_state(df["volume"], vol_ma(df["volume"], 5), -1)
    assert st == "重度放量", f"应重度放量: {st}"
    # 当日量50，VOL5=(100*4+50)/5=90，比值0.56<0.6 → 重度缩量
    vols2 = [100]*4 + [50]
    df2 = make_df([10]*5, volumes=vols2)
    st2 = volume_state(df2["volume"], vol_ma(df2["volume"], 5), -1)
    assert st2 == "重度缩量", f"应重度缩量: {st2}"
    print("✅ 量能状态判定通过")


def test_bi_zhongshu():
    from core.chan import find_bi, find_zhongshu
    # 构造大级别V形震荡，确保分型间隔≥5根K线
    # 低10(0-4) → 高22(5-9) → 低13(10-14) → 高21(15-19) → 低16(20-24)
    closes = [10, 10.5, 10.2, 10.8, 10.6,   # 底1
              22, 21.5, 21.8, 21.2, 21.5,   # 顶1
              13, 13.5, 13.2, 13.8, 13.4,   # 底2
              21, 20.5, 20.8, 20.2, 20.6,   # 顶2
              16, 16.5, 16.2, 16.8, 16.4]   # 底3
    df = make_df(closes)
    bi = find_bi(df)
    assert len(bi) >= 2, f"应有至少2笔: {len(bi)}"
    zs = find_zhongshu(bi)
    for z in zs:
        assert z["zg"] > z["zd"], "中枢ZG应大于ZD"
    print(f"✅ 笔/中枢通过（笔数={len(bi)}，中枢数={len(zs)}）")


def test_spring_signal():
    from core.wyckoff import spring_signal
    # 构造：前24日低点10.0，当日最低9.9（破1%），收盘10.2收回，量能正常
    lows = [10.0]*24 + [9.9]
    highs = [11.5]*24 + [10.8]
    closes = [10.8]*24 + [10.2]
    vols = [100]*24 + [100]
    df = make_df(closes, highs=highs, lows=lows, volumes=vols)
    sig = spring_signal(df)
    assert sig["detected"], f"应检测Spring: {sig['detail']}"
    print("✅ Spring信号检测通过")


def test_ut_signal():
    from core.wyckoff import ut_signal
    # 构造：前24日高点11.0，当日最高11.05（破0.45%），收盘10.6跌回，放量
    highs = [11.0]*24 + [11.05]
    lows = [10.0]*24 + [10.4]
    closes = [10.5]*24 + [10.6]
    vols = [100]*24 + [200]
    df = make_df(closes, highs=highs, lows=lows, volumes=vols)
    sig = ut_signal(df)
    assert sig["detected"], f"应检测UT: {sig['detail']}"
    print("✅ UT信号检测通过")


def test_macd_divergence():
    from core.indicators import macd, macd_bottom_divergence
    # 构造底背离：价格创新低但MACD不创新低（近似）
    closes = [100 - i*0.5 for i in range(30)] + [100 - 29*0.5 + i*0.3 for i in range(5)]
    df = make_df(closes)
    m = macd(df["close"])
    r = macd_bottom_divergence(df["close"], m)
    # 该合成序列未必触发，仅验证函数可运行且返回布尔
    assert isinstance(r, bool)
    print("✅ MACD背离函数运行正常")


def test_accumulation_phase():
    from core.wyckoff import accumulation_phase
    # 缩量震荡序列
    closes = [20 + (i % 5) * 0.3 for i in range(50)]
    vols = [100]*30 + [40]*20  # 后半段缩量
    df = make_df(closes, volumes=vols)
    r = accumulation_phase(df)
    assert "detail" in r
    print(f"✅ 吸筹阶段识别运行正常: {r['detail']}")


def test_week_trend():
    from core.chan import week_trend
    # 构造温和上涨的周线
    closes = [100 + i*2 for i in range(20)]
    df = make_df(closes)
    r = week_trend(df)
    assert "trend_up" in r and "detail" in r
    print(f"✅ 周线趋势判断运行正常: {r['detail']}")


def test_holdings_signal():
    from strategy.holdings import check_take_profit, check_stop_loss, update_stop_line
    # v1.2 止盈：入场10 / 止损9.5 → R=0.5，1.5R=10.75；现价10.9 → 第一目标减半
    df = make_df([10, 10.4, 10.7, 10.9])
    item = {"code": "TEST", "entry_price": 10.0, "initial_stop": 9.5,
            "position_pct": 0.05, "stop_line": 0, "tp_stage": 0}
    tp = check_take_profit(item, df)
    assert tp["action"] == "partial" and tp["stage"] == 1, f"应触发1.5R减半: {tp['detail']}"
    # 无初始止损时不臆造 R，不做分批止盈
    tp0 = check_take_profit({"entry_price": 10.0}, df)
    assert tp0["action"] == "hold" and tp0["r_mult"] is None, f"无止损应不臆算R: {tp0}"
    # 止损：买入10，现价9（-10%）
    df2 = make_df([10, 9.5, 9.2, 9.0])
    sl = check_stop_loss(item, df2)
    assert sl["stop"], f"应触发止损: {sl}"
    print("✅ 止盈/止损判定通过（v1.2 R倍数）")


# ============================================================
# V1.0手册附加模块测试
# ============================================================

def test_ma_score():
    from core.indicators import calc_ma_score
    # 强势：收盘价高于所有8条均线（持续上涨序列）
    closes = [100 + i * 0.5 for i in range(300)]
    df = make_df(closes)
    r = calc_ma_score(df["close"])
    assert r["score"] == 8, f"上涨序列应8分全站上: {r['score']}"
    assert r["operable"], "8分应可操作"
    # 弱势：持续下跌序列
    closes2 = [100 - i * 0.5 for i in range(300)]
    df2 = make_df(closes2)
    r2 = calc_ma_score(df2["close"])
    assert r2["score"] == 0, f"下跌序列应0分: {r2['score']}"
    assert not r2["operable"], "0分不可操作"
    print("✅ 8均线评分通过")


def test_month_trend():
    from core.chan import month_trend
    # 月线上涨序列 → trend_up
    closes = [100 + i * 3 for i in range(20)]
    df = make_df(closes)
    r = month_trend(df)
    assert "trend_up" in r and "detail" in r
    # 下跌序列 → 非向上
    closes2 = [100 - i * 3 for i in range(20)]
    df2 = make_df(closes2)
    r2 = month_trend(df2)
    assert r2["trend_up"] is False, "下跌序列月线不应向上"
    print(f"✅ 月线趋势判断运行正常: {r['detail']}")


def test_min60_verify():
    from core.chan import min60_verify
    # 无数据降级
    r = min60_verify(None)
    assert r["degraded"] and r["detail"], "无60分数据应降级提示"
    # 有数据可运行
    closes = [50 + (i % 7) * 0.2 for i in range(60)]
    df = make_df(closes)
    r2 = min60_verify(df)
    assert "verify_ok" in r2 and "detail" in r2
    print(f"✅ 60分钟验证运行正常: {r2['detail']}")


def test_assess_market_v2():
    from strategy.risk import assess_market_v2
    # 强势多头：指数持续上涨（>20日线+多头排列）+ 末日极端放量（量比≥1.2）
    closes = [3000 + i * 10 for i in range(80)]
    vols = [100] * 79 + [1000]  # 末日放量10倍
    df = make_df(closes, volumes=vols)
    r = assess_market_v2(df)
    assert r["state"] == "强势多头" and r["position_limit"] == 0.30, f"v1.2应强势30%: {r}"
    # 强空头：指数持续下跌+末日放量
    closes2 = [4000 - i * 10 for i in range(80)]
    vols2 = [200] * 79 + [1500]
    df2 = make_df(closes2, volumes=vols2)
    r2 = assess_market_v2(df2)
    assert r2["position_limit"] <= 0.10, f"v1.2下跌应≤10%: {r2['detail']}"
    print("✅ 五档大盘评估通过")


def test_risk_caps():
    from strategy.risk import risk_caps_check
    # 敞口超标：单票20%仓位×8%止损=1.6%，3只=4.8%<6% OK
    pf_ok = [
        {"code": "A", "position_pct": 0.20, "stop_pct": 0.08},
        {"code": "B", "position_pct": 0.20, "stop_pct": 0.08},
        {"code": "C", "position_pct": 0.20, "stop_pct": 0.08},
    ]
    r = risk_caps_check(pf_ok)
    assert r["total_risk"] <= 6.0, f"总敞口应≤6%: {r}"
    # 超标：5只各20%×8%=8%>6%
    pf_bad = [{"code": f"S{i}", "position_pct": 0.20, "stop_pct": 0.08} for i in range(5)]
    r2 = risk_caps_check(pf_bad)
    assert r2["total_risk"] > 6.0, f"总敞口应>6%: {r2}"
    assert not r2["ok"], "超标应标记违规"
    print("✅ 资金纪律检查通过")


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
