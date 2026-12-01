"""复盘「历史回读」日期口径 + 盘中 30 分钟信号复核的回归用例。

覆盖两条已定口径：
1. 日期下拉＝交易日历 × 日线缓存覆盖区间（覆盖内每个交易日都给，逐日带
   has_report / in_cache / rebuildable），不再用「缓存首末两天」的旧规则；
2. 盘中复核优先读判定记录、缺失时按同一 ``min30_entry_check`` 口径重算，
   并在结果里标 source（记录/重算），没出信号的给出「卡在哪一条」。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    cache = tmp_path / "state" / "data_cache"
    reports = tmp_path / "reports"
    judge = tmp_path / "state" / "intraday_judge"
    for d in (cache, reports, judge):
        d.mkdir(parents=True)

    from core.chan import chan_judge_archive as judge_mod
    from core.chan import chan_review_service as review

    monkeypatch.setattr(review, "_cache_dir", lambda: cache)
    monkeypatch.setattr(review, "_reports_dir", lambda: reports)
    monkeypatch.setattr(judge_mod, "_dir", lambda: judge)
    review._CAND_CACHE.clear()
    review._GATE_CACHE.clear()
    review._CAL_CACHE["key"] = None
    review._CAL_CACHE["dates"] = []
    return {"cache": cache, "reports": reports, "judge": judge,
            "review": review, "judge_mod": judge_mod}


def _seed_day(cache: Path, code: str, dates):
    rows = [{"date": d, "second": 0, "open": 10.0, "high": 10.1, "low": 9.9,
             "close": 10.0, "volume": 100.0, "amount": 100000.0,
             "pct_change": 0.0} for d in dates]
    (cache / f"A_{code}_day.json").write_text(json.dumps(
        {"code": code, "period": "day", "market": "A",
         "saved_at": "2026-12-01T15:00:00", "rows": rows}, ensure_ascii=False),
        encoding="utf-8")


def test_dates_cover_every_trading_day_not_only_boundaries(dirs):
    """覆盖内交易日全给（旧实现只给首末两天，428 天里只出 32 个）。"""
    rv = dirs["review"]
    _seed_day(dirs["cache"], "000001", ["2026-11-27", "2026-11-28", "2026-12-01"])
    (dirs["reports"] / "report_20261128.md").write_text("# 复盘", encoding="utf-8")

    dates = rv.list_dates()
    assert dates == ["2026-11-27", "2026-11-28", "2026-12-01"]   # 中间那天也在
    items = {x["date"]: x for x in rv.date_items()}
    assert items["2026-11-28"]["has_report"] is True
    assert items["2026-11-27"]["has_report"] is False
    assert items["2026-11-27"]["in_cache"] is True
    assert items["2026-11-27"]["rebuildable"] is True


def _stub_pipeline(monkeypatch, rv, intraday_rows, calls=None):
    monkeypatch.setattr(rv, "get_codes", lambda: ["000001"])
    monkeypatch.setattr(rv, "run_signals", lambda codes, day: {"rows": [
        {"code": "000001", "name": "平安银行", "buy_action": "买入",
         "buy_signal": "B2", "entry_price": 10.0, "stop_loss": 9.5},
    ]})
    monkeypatch.setattr(rv, "wyckoff_window_scores", lambda codes, day: {})
    monkeypatch.setattr(rv, "three_step_gate", lambda code, day: {
        "ok": True, "wyckoff_score": 3, "ma_score": 6})

    def _run(codes, include_forming=False, expected_bar=None, as_of="", bar=""):
        if calls is not None:
            calls.append({"codes": list(codes), "as_of": as_of,
                          "bar": bar or expected_bar})
        return {"rows": [dict(r) for r in intraday_rows]}

    monkeypatch.setattr(rv, "run_intraday", _run)
    monkeypatch.setattr(rv, "_sheets_of", lambda day, codes: {})


def test_intraday_review_recomputes_and_reports_blocking_reason(dirs, monkeypatch):
    rv = dirs["review"]
    _seed_day(dirs["cache"], "000001", ["2026-11-27", "2026-11-28", "2026-12-01"])
    calls = []
    _stub_pipeline(monkeypatch, rv, [{
        "code": "000001", "status": "ok", "entry_ok": False,
        "macd_golden_cross": True, "bottom_fractal": False,
        "volume_shadow": {"ratio": 0.8, "pass": False, "threshold": 1.0},
        "detail": "MACD金叉但无底分型",
    }], calls)

    out = rv.intraday_review("20261127")
    assert out["trade_date"] == "2026-11-28"        # 次日＝交易日历里下一天
    assert any(c["bar"] == "14:30" and c["as_of"] == "2026-11-28" for c in calls)
    row = out["rows"][0]
    assert row["source"] == "重算"
    assert row["macd_golden_cross"] is True and row["bottom_fractal"] is False
    assert row["volume_ratio"] == 0.8 and row["volume_pass"] is False
    assert row["blocked_at"] == "底分型未成立"
    assert row["ordered"] is False and row["filled"] is False
    # 逐 bar 序列：8 根全覆盖，15:00 只留档不可交易，未触发原因逐根给出
    seq = row["sequence"]
    assert [x["bar"] for x in seq] == list(rv.BAR_CLOSES)
    assert seq[-1]["bar"] == "15:00" and seq[-1]["tradable"] is False
    assert all(x["tradable"] for x in seq[:-1])
    assert seq[0]["reason"] == "底分型未成立"
    assert row["first_signal_bar"] is None


def test_intraday_review_prefers_recorded_judgment(dirs, monkeypatch):
    """已有 14:30 判定记录时直接用记录（source=记录），不再跑一次重算。"""
    rv, judge_mod = dirs["review"], dirs["judge_mod"]
    _seed_day(dirs["cache"], "000001", ["2026-11-27", "2026-11-28", "2026-12-01"])
    judge_mod.append("2026-11-28", "14:30", [{
        "code": "000001", "name": "平安银行", "status": "ok", "entry_ok": True,
        "macd_golden_cross": True, "bottom_fractal": True,
        "volume_shadow": {"ratio": 1.25, "pass": True, "threshold": 1.0},
        "detail": "底分型+金叉",
    }])
    calls = []
    _stub_pipeline(monkeypatch, rv, [], calls)

    out = rv.intraday_review("20261127")
    row = out["rows"][0]
    assert row["source"] == "记录"
    assert row["entry_ok"] is True and row["volume_pass"] is True
    # 14:30 走记录、不再重算；其余 bar 无记录，按同一判据补算
    assert not any(c["bar"] == "14:30" for c in calls)
    assert "未建单" in (row["blocked_at"] or "")
