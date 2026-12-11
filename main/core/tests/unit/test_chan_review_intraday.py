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


def test_bar_sequence_1430_uses_single_bar_result_not_any_bar_aggregate(monkeypatch):
    """any_bar 的聚合 entry_ok 不能画在 14:30 那一格：优先用落盘的 bar_entry_ok。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "load_judge_boundary", lambda day, bar: {})

    def fake(codes, **kw):
        return {"rows": [{"code": c, "status": "ok", "entry_ok": False,
                          "macd_golden_cross": False, "bottom_fractal": False,
                          "bar_entry_ok": False, "detail": "单根未成立"}
                         for c in codes]}

    monkeypatch.setattr(rv, "run_intraday", fake)
    seed = {"000001": {"status": "ok", "entry_ok": True, "bar_entry_ok": False,
                       "bar_detail": "单根未成立",
                       "detail": "any_bar 聚合命中 10:00"}}
    seq = rv._bar_sequence("2026-11-28", ["000001"], seed)
    bar = next(x for x in seq["000001"] if x["bar"] == "14:30")
    assert bar["entry_ok"] is False
    assert "聚合" not in str(bar.get("detail"))


def _stub_pipeline(monkeypatch, rv, intraday_rows, calls=None):
    monkeypatch.setattr(rv, "get_codes", lambda: ["000001"])
    monkeypatch.setattr(rv, "run_signals", lambda codes, day: {"rows": [
        {"code": "000001", "name": "平安银行", "buy_action": "买入",
         "buy_signal": "B2", "entry_price": 10.0, "stop_loss": 9.5},
    ]})
    monkeypatch.setattr(rv, "wyckoff_window_scores", lambda codes, day: {})
    monkeypatch.setattr(rv, "three_step_gate", lambda code, day: {
        "ok": True, "wyckoff_score": 3, "ma_score": 6})

    def _run(codes, include_forming=False, expected_bar=None, as_of="", bar="",
             confirm_mode=None):
        if calls is not None:
            calls.append({"codes": list(codes), "as_of": as_of,
                          "bar": bar or expected_bar,
                          "confirm_mode": confirm_mode})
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
    # 数据下限显式化：不足 60 根的票逐条列出（本例缓存只有 3 根）
    lim = out["data_limit"]
    assert lim["daily_min_bars"] == 60 and lim["min30_min_bars"] == 30
    assert lim["excluded_count"] == 1
    assert lim["excluded"][0]["code"] == "000001"
    # 截至复盘日 2026-11-27 只有 1 根（11-27 当天），远低于 60
    assert lim["excluded"][0]["bars"] == 1 and lim["excluded"][0]["required"] == 60
    assert lim["excluded"][0]["first_bar"] == "2026-11-27"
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


def test_data_limit_only_lists_codes_touched_by_that_day(dirs, monkeypatch):
    """缓存里其他次新股不得冒充「当日因日线不足被排除」。"""
    rv = dirs["review"]
    dates = ["2026-11-27", "2026-11-28"]
    _seed_day(dirs["cache"], "000001", dates)
    _seed_day(dirs["cache"], "000002", dates)  # 同属次新，但当日链路未触及
    monkeypatch.setattr(rv, "candidates_of", lambda day: {
        "candidates": [], "gate_failed": [], "buy_codes": [],
        "screened_pool": ["000001"], "daily_insufficient": [],
        "failures": [], "error": None,
    })

    out = rv.intraday_review("20261127")
    lim = out["data_limit"]
    assert lim["excluded_count"] == 1
    assert [x["code"] for x in lim["excluded"]] == ["000001"]
    assert lim["excluded"][0]["bars"] == 1 and lim["excluded"][0]["first_bar"] == dates[0]


def test_intraday_review_surfaces_daily_stale_separately(dirs, monkeypatch):
    """日线末根过期的票要与「根数不足」分开报（不是次新数据不足，是没补上）。"""
    rv = dirs["review"]
    # 真的有 80 根缓存，只是末根停在 11-25（当日没补上）
    from datetime import date, timedelta
    end = date(2026, 11, 25)
    _seed_day(dirs["cache"], "000009",
              [(end - timedelta(days=i)).isoformat() for i in range(79, -1, -1)])
    stale = [{"code": "000009", "stage": "kline", "reason_key": "day_stale",
              "reason": "日线未更新到目标日（末根 2026-11-25 < 2026-11-27），不判买点",
              "last_bar": "2026-11-25", "target": "2026-11-27", "bars": 80}]
    monkeypatch.setattr(rv, "candidates_of", lambda day: {
        "candidates": [], "gate_failed": [], "buy_codes": [], "screened_pool": [],
        "daily_insufficient": [], "daily_stale": stale,
        "failures": list(stale), "error": None,
    })

    out = rv.intraday_review("20261127")
    assert [x["code"] for x in out["daily_stale"]] == ["000009"]
    # 根数足够（80 根）→ 不进"根数不足"清单
    assert out["data_limit"]["excluded_count"] == 0


def test_pool_views_three_calibers_side_by_side(dirs, monkeypatch):
    """三套口径并列：报告核心池/补充池（_v1.2）与实盘出池，数字与来源标注正确。"""
    rv = dirs["review"]

    def _fake_cand(day):
        return {
            "candidates": [   # 实盘出池（逐票过闸，无上限）
                {"code": "000001", "name": "A", "wyckoff_score": 4, "ma_score": 7},
                {"code": "000002", "name": "B", "wyckoff_score": 3, "ma_score": 6},
                {"code": "000003", "name": "C", "wyckoff_score": 2, "ma_score": 5},
                {"code": "000004", "name": "D", "wyckoff_score": 2, "ma_score": 5},
            ],
            "gate_failed": [
                {"code": "000005", "name": "E", "wyckoff_score": 1, "ma_score": 6},  # 半达标
                {"code": "000006", "name": "F", "wyckoff_score": 0, "ma_score": 0},  # 都不达标
            ],
            "error": None,
        }

    monkeypatch.setattr(rv, "candidates_of", _fake_cand)
    monkeypatch.setattr(rv, "live_cap", lambda: 0)   # 本用例验三池口径，容量下限单独测
    out = rv.pool_views("20261127")
    assert out["live_pool"]["count"] == 4 and out["live_pool"]["trades"] is True
    assert out["report_core"]["count"] == 3 and out["report_core"]["trades"] is False
    assert out["report_core"]["codes"] == ["000001", "000002", "000003"]
    # passed=4 > 3 → 补充池=达标溢出 passed[3:]，不是半达标补位
    assert out["report_backup"]["kind"] == "达标溢出"
    assert out["report_backup"]["codes"] == ["000004"]
    assert out["report_backup"]["trades"] is False
    assert "v12" not in out          # 内部实现细节不再随接口下发/上页面

    # 核心池不足 3 只 → 半达标补位（仅 wy>=2 或 ma>=5），不达标者两池都不进
    def _few(day):
        return {"candidates": [{"code": "000001", "wyckoff_score": 2, "ma_score": 5}],
                "gate_failed": [
                    {"code": "000005", "wyckoff_score": 1, "ma_score": 6},
                    {"code": "000006", "wyckoff_score": 0, "ma_score": 0}],
                "error": None}

    monkeypatch.setattr(rv, "candidates_of", _few)
    out2 = rv.pool_views("20261127")
    assert out2["report_core"]["count"] == 1
    assert out2["report_backup"]["kind"] == "半达标补位"
    assert out2["report_backup"]["codes"] == ["000005"]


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


def _pool_cand(codes_scores):
    return {"candidates": [{"code": c, "name": c, "wyckoff_score": wy, "ma_score": ma}
                           for c, wy, ma in codes_scores],
            "gate_failed": [], "error": None}


def test_live_pool_capacity_default3_truncates_and_report_unaffected(monkeypatch):
    """默认上限 3：实盘出池截到 3 只并披露被截代码；报告两池按原包 top_n=3 不受影响。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "candidates_of", lambda day: _pool_cand([
        ("000001", 4, 7), ("000002", 3, 6), ("000003", 2, 5), ("000004", 2, 5)]))
    monkeypatch.setattr(rv, "live_cap", lambda: 3)
    out = rv.pool_views("20261127")

    assert out["max_live_codes"] == 3
    assert out["truncated"] is True and out["dropped_count"] == 1
    assert out["dropped_codes"] == ["000004"]
    assert out["live_pool"]["codes"] == ["000001", "000002", "000003"]
    assert out["live_pool"]["dropped_codes"] == ["000004"]
    # 报告口径独立：核心池仍 top_n=3，补充池仍是达标溢出（含被实盘截掉的 000004）
    assert out["report_core"]["codes"] == ["000001", "000002", "000003"]
    assert out["report_backup"]["codes"] == ["000004"]


def test_live_pool_capacity_zero_means_unlimited(monkeypatch):
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "candidates_of", lambda day: _pool_cand([
        ("000001", 4, 7), ("000002", 3, 6), ("000003", 2, 5), ("000004", 2, 5)]))
    monkeypatch.setattr(rv, "live_cap", lambda: 0)
    out = rv.pool_views("20261127")

    assert out["max_live_codes"] == 0
    assert out["truncated"] is False and out["dropped_count"] == 0
    assert out["live_pool"]["count"] == 4


def test_live_pool_tie_breaks_by_wyckoff(monkeypatch):
    """总分相同看威科夫：A15 > C11(wy4) > B11(wy3) > D9，截 3 只丢 D。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "candidates_of", lambda day: _pool_cand([
        ("000003", 2, 5), ("000002", 3, 5), ("000004", 4, 3), ("000001", 4, 7)]))
    monkeypatch.setattr(rv, "live_cap", lambda: 3)
    out = rv.pool_views("20261127")
    assert out["live_pool"]["codes"] == ["000001", "000004", "000002"]
    assert out["dropped_codes"] == ["000003"]


def test_truncate_live_is_shared_by_scheduler(monkeypatch):
    """调度器候选池与三池卡用同一截断函数（默认 3）。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "live_cap", lambda: 2)
    live = rv.truncate_live([{"code": "000001", "wyckoff_score": 2, "ma_score": 5},
                             {"code": "000002", "wyckoff_score": 4, "ma_score": 5},
                             {"code": "000003", "wyckoff_score": 3, "ma_score": 5}])
    assert [x["code"] for x in live["items"]] == ["000002", "000003"]
    assert live["dropped_codes"] == ["000001"] and live["max_live_codes"] == 2


def test_auto_build_sheets_cannot_bypass_live_cap(monkeypatch):
    """建单链最后一道闸：传入 5 只也只建上限内的单。"""
    import types
    from datetime import datetime

    from core.chan import chan_execution_service as ex
    from core.chan import chan_review_service as rv
    from core.chan import chan_scheduler as sched

    monkeypatch.setattr(rv, "live_cap", lambda: 3)
    monkeypatch.setattr(sched, "_has_open_sheet_today", lambda db, code, day: False)
    monkeypatch.setattr(sched, "_tradability", lambda code, day, name=None: {"known": False})
    created = []

    def _create(db, payload):
        created.append(payload["code"])
        return {"id": len(created), "ok": True, "signal_name": payload["signal_name"],
                "signal_type": payload["signal_type"], "status": "draft",
                "snapshot": {"quantity": 100}}

    monkeypatch.setattr(ex, "create_sheet", _create)
    sched.state["errors"] = []
    triggered = [{"code": f"00000{i}", "wyckoff_score": 6 - i, "ma_score": 5,
                  "entry_price": 10.0, "stop_loss": 9.0, "buy_signal": "一买"}
                 for i in range(1, 6)]
    out = sched.auto_build_sheets(types.SimpleNamespace(commit=lambda: None),
                                  triggered, datetime(2026, 12, 1, 14, 31))
    assert len(created) == 3 and len(out) == 3
    assert created == ["000001", "000002", "000003"]


# ---------------------------------------------------------------------------
# 2026-12-10 审计：逐根重算失败必须留痕；候选池来源必须可溯源；日期口径走上海时区
# ---------------------------------------------------------------------------

def test_bar_sequence_collects_errors_instead_of_silent_pass(monkeypatch):
    """单根重算异常不得被 ``except: pass`` 吞成「无数据」。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "load_judge_boundary", lambda day, bar: {})

    def boom(codes, **kw):
        raise RuntimeError("子进程崩溃")

    monkeypatch.setattr(rv, "run_intraday", boom)
    errors = []
    seq = rv._bar_sequence("2026-11-28", ["000001"], errors_out=errors)

    assert len(errors) == len(rv.BAR_CLOSES)   # 8 根全部失败，逐根留痕
    assert errors[0]["bar"] == "10:00" and errors[0]["day"] == "2026-11-28"
    assert errors[0]["count"] == 1 and errors[0]["codes"] == ["000001"]
    assert "子进程崩溃" in errors[0]["error"]
    # 结果仍是「无数据」（该根确实没算出来），但调用方现在能区分失败与不成立
    assert all(x["source"] == "无数据" for x in seq["000001"])


def test_bar_sequence_errors_out_optional_keeps_signature_compatible(monkeypatch):
    """不传 errors_out 时行为不变（drill 单票钻取等旧调用点零改动）。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "load_judge_boundary", lambda day, bar: {})
    monkeypatch.setattr(rv, "run_intraday",
                        lambda codes, **kw: (_ for _ in ()).throw(RuntimeError("x")))
    seq = rv._bar_sequence("2026-11-28", ["000001"])   # 不传 errors_out 也不抛
    assert len(seq["000001"]) == len(rv.BAR_CLOSES)


def test_intraday_review_exposes_candidate_source(dirs, monkeypatch):
    """候选池来自哪条链路/哪一天/是否沿用留档，必须透出到前端。"""
    rv = dirs["review"]
    _seed_day(dirs["cache"], "000001", ["2026-11-27", "2026-11-28"])
    monkeypatch.setattr(rv, "candidates_of", lambda day: {
        "candidates": [], "gate_failed": [], "error": None,
        "chain": "market_first", "chain_date": "2026-11-26",
        "fallback": True, "running": True, "built_at": "2026-11-26T15:05:00",
        "chain_note": "当日筛选失败，沿用 2026-11-26 留档",
    })

    out = rv.intraday_review("20261127")
    assert out["chain"] == "market_first"
    assert out["chain_date"] == "2026-11-26"       # 不是回填成本次请求日
    assert out["fallback"] is True and out["running"] is True
    assert out["built_at"] == "2026-11-26T15:05:00"
    assert "2026-11-26" in out["chain_note"]


def test_intraday_review_reports_sequence_errors(dirs, monkeypatch):
    """次日逐根重算失败要出现在响应里，而不是只显示「无数据」。"""
    rv = dirs["review"]
    _seed_day(dirs["cache"], "000001", ["2026-11-27", "2026-11-28"])
    _stub_pipeline(monkeypatch, rv, [{
        "code": "000001", "status": "ok", "entry_ok": False,
        "macd_golden_cross": False, "bottom_fractal": False, "detail": "未成立",
    }])
    calls = {"n": 0}

    def flaky(codes, include_forming=False, expected_bar=None, as_of="", bar="",
              confirm_mode=None):
        calls["n"] += 1
        if bar == "11:00":
            raise RuntimeError("缓存缺根")
        return {"rows": [{"code": c, "status": "ok", "entry_ok": False,
                          "macd_golden_cross": False, "bottom_fractal": False}
                         for c in codes]}

    monkeypatch.setattr(rv, "run_intraday", flaky)
    out = rv.intraday_review("20261127")
    assert out["sequence_error_bars"] == ["11:00"]
    assert len(out["sequence_errors"]) == 1
    assert out["sequence_errors"][0]["bar"] == "11:00"


def test_sh_today_follows_shanghai_clock_not_host_clock(monkeypatch):
    """主机时区非 +8 时仍按上海日期判定（决定「是否当日」= 是否重跑全市场）。"""
    from datetime import datetime as real_dt

    from core.chan import chan_review_service as rv
    from core.chan import chan_caliber_service as cal
    import core.engine.live.timing as timing

    # 上海已是 12-11 凌晨，主机（UTC）还停在 12-10
    monkeypatch.setattr(timing, "now_shanghai", lambda: real_dt(2026, 12, 11, 1, 30))
    assert rv.sh_today() == "2026-12-11"
    assert cal.sh_today() == "2026-12-11"


def test_sh_today_falls_back_when_clock_unavailable(monkeypatch):
    """时钟模块异常不能让复盘接口整体失败（退回本机日期）。"""
    from core.chan import chan_review_service as rv
    import core.engine.live.timing as timing

    def boom():
        raise RuntimeError("clock down")

    monkeypatch.setattr(timing, "now_shanghai", boom)
    value = rv.sh_today()
    assert len(value) == 10 and value[4] == "-" and value[7] == "-"
