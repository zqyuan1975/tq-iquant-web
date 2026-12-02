"""威科夫窗口口径：实盘命令单闸与回测 wyckoff_window 对齐（默认 5）。"""
from __future__ import annotations

import pytest

from core.chan import chan_review_service as review

DATES = ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30"]


def _row(code: str, day: str, detail: dict, ma: int = 6) -> dict:
    return {"code": code, "date": day, "ma_score": ma,
            "wyckoff_score": sum(1 for v in detail.values() if v),
            "wyckoff_detail": detail, "buy_action": "买入", "buy_signal": "二买+LPS",
            # 2026-12-02 入场补口：窗口口径测试只关注威科夫窗口，其余闸给足通过条件
            "week_trend_up": True, "amount": 1.2e8, "atr_pct": 0.03,
            "target1": 12.0, "target2": 13.0, "r1": 1.6, "r2": 2.6}


@pytest.fixture(autouse=True)
def _clean_caches():
    review._GATE_CACHE.clear()
    review._WY_WINDOW_CACHE.clear()
    review._DATES_CACHE.clear()
    yield
    review._GATE_CACHE.clear()
    review._WY_WINDOW_CACHE.clear()
    review._DATES_CACHE.clear()


def test_window5_passes_but_window1_rejects_same_bar(monkeypatch):
    """窗口=5：11-24 spring + 11-26 ST 并集=2 → 通过；窗口=1：末根无信号 → 拒绝。"""
    hits = {
        "2026-11-24": {"spring": True, "st": False, "effort": False, "sos": False},
        "2026-11-26": {"spring": False, "st": True, "effort": False, "sos": False},
    }
    empty = {"spring": False, "st": False, "effort": False, "sos": False}

    def fake_run(codes, asof):
        day = f"{asof[:4]}-{asof[4:6]}-{asof[6:]}"
        return {"rows": [_row("000333", day, hits.get(day, empty))]}

    monkeypatch.setattr(review, "run_signals", fake_run)
    monkeypatch.setattr(review, "_trading_dates_ending",
                        lambda td, n: DATES[-n:])

    monkeypatch.setattr(review, "wyckoff_window", lambda: 5)
    g5 = review.three_step_gate("000333", "2026-11-30")
    assert g5["ok"] is True
    assert g5["wyckoff_score"] == 2
    assert g5["wyckoff_window"] == 5
    assert g5["wyckoff_window_dates"] == DATES
    assert g5["wyckoff_detail"] == {"spring": True, "st": True,
                                    "effort": False, "sos": False}

    monkeypatch.setattr(review, "wyckoff_window", lambda: 1)
    g1 = review.three_step_gate("000333", "2026-11-30")
    assert g1["ok"] is False
    assert g1["wyckoff_score"] == 0
    assert g1["wyckoff_window"] == 1
    assert g1["wyckoff_window_dates"] == ["2026-11-30"]
    assert "窗口 1 个交易日" in (g1.get("error") or "")


def test_window_actual_marks_insufficient_history(monkeypatch):
    """历史不足窗口时如实标注 window_actual，不用补齐数据假装满足。"""
    empty = {"spring": False, "st": False, "effort": False, "sos": False}

    monkeypatch.setattr(review, "run_signals",
                        lambda codes, asof: {"rows": [_row("000333", "2026-11-30", empty)]})
    monkeypatch.setattr(review, "_trading_dates_ending",
                        lambda td, n: ["2026-11-27", "2026-11-30"])
    monkeypatch.setattr(review, "wyckoff_window", lambda: 5)
    out = review.wyckoff_window_scores(["000333"], "2026-11-30")
    assert out["000333"]["window"] == 5
    assert out["000333"]["window_actual"] == 2
