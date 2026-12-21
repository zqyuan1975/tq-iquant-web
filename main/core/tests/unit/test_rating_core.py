# -*- coding: utf-8 -*-
"""rating_core 口径回归：最小根数、ENH 方向、空头偏离分、超卖对称性、形态分 v3、强度连续化 v4。"""
import numpy as np
import pandas as pd
import polars as pl
import pytest

from core.engine.market_gate import GATE_FORMULA_VERSION
from core.engine.rating_core import (
    MIN_BARS,
    RATING_FORMULA_VERSION,
    compute_rating_frame,
)


def _frame(closes) -> pl.DataFrame:
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    dates = pd.bdate_range("2020-01-01", periods=n)
    return pl.DataFrame({
        "datetime": [d.to_pydatetime() for d in dates],
        "Open": closes,
        "High": closes * 1.005,
        "Low": closes * 0.995,
        "Close": closes,
        "Volume": np.full(n, 1_000_000.0),
    })


def _random_closes(n: int, seed: int = 7, drift: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 100 * np.cumprod(1 + rng.normal(drift, 0.012, n))


def test_min_bars_blocks_direction():
    df = _frame(_random_closes(MIN_BARS - 1))
    assert compute_rating_frame(df).empty
    # 门控侧显式 min_bars=0 时仍逐日输出（保持 fail-open 行为）
    assert len(compute_rating_frame(df, min_bars=0)) == MIN_BARS - 1


def test_oversold_requires_negative_bias():
    out = compute_rating_frame(_frame(_random_closes(600)))
    assert len(out) == 600
    sold = out[out["oversold"]]
    assert not sold.empty
    # §13：对称 z 阈值，超卖样本的乖离率必须为负（旧 ABS 定义会误伤正乖离）
    assert (sold["bias"] < 0).all()
    bought = out[out["overbought"]]
    assert (bought["bias"] > 0).all()


def test_bear_strength_includes_deviation_score():
    # 单调下跌：价格 20 + 角度 20 + 偏离分_空 10 + 量能 5 = 55
    # （平滑下行时 AO<BO，均线条件 0；若缺偏离分_空 则为 45）
    closes = np.linspace(100, 10, 420)
    out = compute_rating_frame(_frame(closes))
    last = out.iloc[-1]
    assert last["direction"] == -1
    assert last["bias"] < -3
    assert last["dn_str"] >= 55
    assert last["bull_dur"] == 0
    assert last["bear_dur"] > 0


def test_bull_duration_matches_trailing_streak():
    out = compute_rating_frame(_frame(_random_closes(500)))
    flags = out["up_enh"].tolist()
    trailing = 0
    for flag in reversed(flags):
        if not flag:
            break
        trailing += 1
    assert int(out.iloc[-1]["bull_dur"]) == trailing


def test_formula_version_bumped_to_v4():
    assert RATING_FORMULA_VERSION == "tqgate_py_v4"
    assert GATE_FORMULA_VERSION == "tqgate_py_v4"


def test_pattern_score_is_continuous_and_bounded():
    out = compute_rating_frame(_frame(_random_closes(700, seed=11)))
    assert len(out) == 700
    for col in ("up_pattern", "dn_pattern"):
        vals = out[col]
        assert vals.min() >= 0.0
        assert vals.max() <= 10.0
        assert vals.notna().all()
    allv = pd.concat([out["up_pattern"], out["dn_pattern"]])
    # 连续评分：有中间值且取值丰富，不再是旧的 0/10 二值
    assert ((allv > 0) & (allv < 10)).sum() > 100
    assert allv.round(4).nunique() > 50


def test_pattern_rewards_directional_alignment():
    up = compute_rating_frame(_frame(np.linspace(100.0, 300.0, 420))).iloc[-1]
    dn = compute_rating_frame(_frame(np.linspace(300.0, 100.0, 420))).iloc[-1]
    assert up["direction"] == 1 and up["up_pattern"] > 5.0
    assert up["up_pattern"] > up["dn_pattern"]
    assert dn["direction"] == -1 and dn["dn_pattern"] > 5.0
    assert dn["dn_pattern"] > dn["up_pattern"]


def test_pattern_no_lookahead():
    closes = _random_closes(650, seed=3)
    full = compute_rating_frame(_frame(closes))
    cut = compute_rating_frame(_frame(closes[:520]))
    i = len(cut) - 1
    assert int(cut.iloc[-1]["direction"]) == int(full.iloc[i]["direction"])
    for col in ("up_pattern", "dn_pattern", "up_str", "dn_str", "cur_str"):
        assert cut.iloc[-1][col] == pytest.approx(full.iloc[i][col], abs=1e-9)


# ---- v4：强度值连续化细分版（只改强度，不改方向/形态分/z 超买超卖）----
def _trend_frame():
    """先跌后涨的 V 型行情：均线多/空排列都出现 + 角度变化 + 放量。"""
    rng = np.random.default_rng(41)
    n = 700
    t = np.arange(n)
    down = 100 * np.exp(np.linspace(0.0, -0.30, n // 2))
    up = down[-1] * np.exp(np.linspace(0.0, 0.55, n - n // 2))
    closes = np.concatenate([down, up]) + rng.normal(0, 0.6, n)
    vol = 1_000_000 * (1 + 0.5 * np.sin(t / 30))
    dates = pd.bdate_range("2021-01-01", periods=n)
    return pl.DataFrame({
        "datetime": [d.to_pydatetime() for d in dates],
        "Open": closes, "High": closes * 1.004, "Low": closes * 0.996,
        "Close": closes, "Volume": vol,
    })


def test_ma_score_is_continuous_not_binary():
    """v4 均线分：相邻均线正差按 1% 饱和连续计分，不再是 0/25 二值。"""
    out = compute_rating_frame(_trend_frame())
    # 下跌段 AO<BO<ZO<CO → 多头排列分；上涨段反之 → 空头排列分
    for col in ("up_ma", "dn_ma"):
        vals = out[col].dropna()
        assert (vals > 0).any() and (vals < 25).any(), f"{col} 应出现 (0,25) 中间值"
        assert vals.round(3).nunique() > 10, f"{col} 取值应丰富，而非仅 {{0,25}}"


def test_price_score_is_continuous_not_binary():
    """v4 价格分：收盘相对四均线正差按 1% 饱和，每项 5 分，连续。"""
    out = compute_rating_frame(_trend_frame())
    vals = out["up_price"].dropna()
    assert (vals > 0).any() and (vals < 20).any(), "价格分应出现 (0,20) 中间值"
    assert vals.round(3).nunique() > 10


def test_deviation_score_is_continuous_ramp():
    """v4 偏离分：0~1 给 0~5、1~3 给 5~10 连续斜坡，消除 bias=1 跳变。"""
    out = compute_rating_frame(_trend_frame())
    vals = out["up_bias"].dropna()
    assert (vals > 0).any()
    assert vals.round(3).nunique() > 10, "偏离分应连续，不再是 0/5/10 阶梯"


def test_angle_score_uses_unrounded_ma13():
    """v4 角度分用未取整 MA13（JD_RAW），与方向用的 ROUND JD 分离。"""
    out = compute_rating_frame(_trend_frame())
    vals = out["up_angle"].dropna()
    assert vals.round(3).nunique() > 10, "未取整角度分应连续，不再有 ROUND 台阶"
    assert (vals > 0).any()


def test_volume_score_is_continuous_in_direction():
    """v4 量能分：方向内基础 5 + 量比 1~1.5 连续加 5。"""
    out = compute_rating_frame(_trend_frame())
    vals = out["up_volume"].dropna()
    assert (vals > 5).any(), "放量上涨应在基础 5 之上加分"
    assert vals.round(3).nunique() > 3


def test_bear_ma_third_term_uses_zo_lt_co():
    """v4 空头均线第三项按 CO>ZO（即 ZO<CO）给连续分，与原公式 L87 一致。"""
    out = compute_rating_frame(_trend_frame())
    safe = lambda x: np.maximum(np.asarray(x, float), 1e-4)
    ao, bo, zo, co = (out[c].to_numpy() for c in ("ao", "bo", "zo", "co"))
    d1 = np.clip((ao - bo) / safe(bo) * 100, 0, 1)
    d2 = np.clip((bo - zo) / safe(zo) * 100, 0, 1)
    d3 = np.clip((co - zo) / safe(zo) * 100, 0, 1)  # ZO<CO 时为正
    expect = pd.Series((d1 + d2 + d3) / 3 * 25, index=out.index)
    got = out["dn_ma"]
    mask = got.notna() & expect.notna()
    assert np.allclose(got[mask], expect[mask], atol=1e-6), "空头均线第三项须用 CO-ZO"


def test_direction_unchanged_by_v4():
    """方向状态机与 v3 完全一致：ENH 方向不受强度连续化影响。"""
    out = compute_rating_frame(_trend_frame())
    # 二值性：方向只能取 -1/0/1/2
    assert set(out["direction"].unique()) <= {-1, 0, 1, 2}
    assert (out["direction"] == out["m_enh"]).all()
    assert (out["up_enh"] == out["direction"].isin([1, 2])).all()


def test_pattern_still_continuous_in_v4():
    """形态分保留 v3 连续评分，未被二值化。"""
    out = compute_rating_frame(_trend_frame())
    allv = pd.concat([out["up_pattern"], out["dn_pattern"]]).dropna()
    assert ((allv > 0) & (allv < 10)).sum() > 20
