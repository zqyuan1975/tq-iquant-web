"""全市场链路（``chan.caliber_mode``）与 30 分钟补齐/覆盖体检测试。

覆盖：
1. 口径默认 legacy、非法值回落 legacy（不因笔误把主线切走）；
2. ``market_first`` 六段全跑：阶段/耗时/筛掉数/失败票逐只留原因，结果落盘；
3. 缺 30 分钟根 → 记 stale + 候选 ``minute30_ready=False``，不当「无信号」；
4. ``candidates_of`` 只对当日走 market_first，历史日期回落 legacy 并说明原因；
5. 日K/30分钟补齐分批 + 断点续跑（跨批次不重复取数）；
6. 调度器与复盘共用同一候选函数；
7. 回测侧 30 分钟覆盖体检（缺 .lc1 / 区间未覆盖都要显式列出）。
"""
from __future__ import annotations

import json
import struct
from datetime import datetime

import pytest

from core.chan import chan_backtest_service as backtest
from core.chan import chan_caliber_service as caliber
from core.chan import chan_review_service as review
from core.chan import chan_universe_service as universe


def _seed_daily(cache, code: str, n: int = 60, end=None) -> None:
    """写合法 OHLCV 日线，**末根 = ``end``（默认今天）**。

    末根必须是目标日：``market_first`` 会把「末根早于目标日」的票记 ``day_stale``
    并剔除（当日日K没补上就不能判买点）。用固定历史日期造样例会让所有样例票
    都被判成未更新。
    """
    from datetime import date, timedelta

    end_d = end or datetime.now().date()
    if not isinstance(end_d, date):
        end_d = datetime.strptime(str(end_d)[:10], "%Y-%m-%d").date()
    dates = [(end_d - timedelta(days=i)).isoformat() for i in range(max(0, n - 1), -1, -1)]
    rows = [{"date": d, "second": 0, "open": 10.0, "high": 10.1, "low": 9.9,
             "close": 10.0, "volume": 100.0, "amount": 100000.0,
             "pct_change": 0.0} for d in dates]
    (cache / f"A_{code}_day.json").write_text(
        json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """隔离配置根 + 隔离 vendored 缓存目录（不碰真实数据）。"""
    from core import config as core_config
    from core.chan import chan_data_service as data

    monkeypatch.setattr(core_config, "app_root", lambda: tmp_path)
    cache = tmp_path / "state" / "data_cache"
    cache.mkdir(parents=True)
    monkeypatch.setattr(universe, "_cache_dir", lambda: cache)
    monkeypatch.setattr(data, "_cache_dir", lambda: cache)
    review._CAND_CACHE.clear()
    yield tmp_path, cache
    review._CAND_CACHE.clear()


def test_mode_defaults_market_first_and_rejects_bogus(monkeypatch):
    """2026-12-01 主线定为 market_first：缺省/非法值都按主线处理（fail-closed）。"""
    from core import config as core_config

    monkeypatch.setattr(core_config, "load_config", lambda *a, **k: {"chan": {}})
    assert caliber.mode() == "market_first"

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: {"chan": {"caliber_mode": "legacy"}})
    assert caliber.mode() == "legacy"

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: {"chan": {"caliber_mode": "bogus"}})
    assert caliber.mode() == "market_first"


def test_fail_closed_never_falls_back_to_legacy(monkeypatch, iso):
    """当日链路失败且无留档：不出池，且绝不调用 legacy 的买点/闸。"""
    from core import config as core_config

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: {"chan": {"caliber_mode": "market_first"}})
    monkeypatch.setattr(caliber, "market_first",
                        lambda day=None, **kw: {"ok": False, "error": "TQ 通道闸拒绝"})
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    monkeypatch.setattr(caliber, "last_success", lambda day=None: None)
    called = {"legacy": 0}

    def _boom(*a, **k):
        called["legacy"] += 1
        raise AssertionError("fail-closed 不得回落 legacy")

    monkeypatch.setattr(review, "run_signals", _boom)
    monkeypatch.setattr(review, "get_codes", _boom)

    today = datetime.now().strftime("%Y-%m-%d")
    out = review.candidates_of(today)
    assert out["chain"] == "market_first"
    assert out["candidates"] == [] and out["pool_size"] == 0
    assert "无可用历史留档" in (out["error"] or "")
    assert "不回落" in (out["error"] or "")
    assert called["legacy"] == 0


def test_fail_closed_uses_last_artifact_with_date(monkeypatch, iso):
    """当日失败 → 沿用上一份成功留档并标注日期，仍标 market_first。"""
    from core import config as core_config

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: {"chan": {"caliber_mode": "market_first"}})
    monkeypatch.setattr(caliber, "market_first",
                        lambda day=None, **kw: {"ok": False, "error": "快照为空"})
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    monkeypatch.setattr(caliber, "last_success", lambda day=None: {
        "day": "2026-11-28", "ok": True,
        "candidates": [{"code": "600111", "name": "北方稀土"}],
        "pool_size": 5584, "after_liquidity": 260, "after_risk": 200,
        "available_codes": 200, "buy_count": 3, "gate_failed": [], "blocked": [],
    })
    out = review.candidates_of(datetime.now().strftime("%Y-%m-%d"))
    assert out["chain"] == "market_first"
    assert out["fallback"] is True and out["chain_date"] == "2026-11-28"
    assert [c["code"] for c in out["candidates"]] == ["600111"]
    assert "沿用 2026-11-28" in (out["chain_note"] or "")


def test_historical_uses_artifact_or_marks_legacy(monkeypatch, iso):
    """历史日期：有该日留档走留档；无留档才走 legacy 且明确标注口径。"""
    from core import config as core_config

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: {"chan": {"caliber_mode": "market_first"}})
    monkeypatch.setattr(review, "get_codes", lambda: ["600000"])
    monkeypatch.setattr(review, "run_signals", lambda codes, day: {"rows": []})
    monkeypatch.setattr(review, "wyckoff_window_scores", lambda codes, day: {})
    monkeypatch.setattr(review, "three_step_gate", lambda c, d: {"ok": True})

    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    old = review.candidates_of("2026-11-27")
    assert old["chain"] == "legacy"
    assert "非当日全市场筛选" in (old["chain_note"] or "")

    review._CAND_CACHE.clear()
    monkeypatch.setattr(caliber, "last_run", lambda day=None: {
        "day": "2026-11-27", "ok": True, "candidates": [],
        "pool_size": 5584, "after_liquidity": 214, "after_risk": 198,
        "available_codes": 198, "buy_count": 0, "gate_failed": [], "blocked": [],
    })
    out = review.candidates_of("2026-11-27")
    assert out["chain"] == "market_first"
    assert "留档" in (out["chain_note"] or "")


def test_market_first_runs_six_stages_with_observability(iso):
    tmp, cache = iso
    day = datetime.now().strftime("%Y-%m-%d")
    _seed_daily(cache, "600000")

    out = caliber.market_first(
        day,
        market_fetcher=lambda d: (["600000", "300750"],
                                  [{"sec_code": "600000", "sec_name": "浦发银行"},
                                   {"sec_code": "300750", "sec_name": "宁德时代"}],
                                  {"turnover_missing": 1}),
        screen_runner=lambda rows, q: {"pool_size": 2, "after_liquidity": 2,
                                       "after_risk": 2, "codes": ["600000", "300750"]},
        kline_filler=lambda codes, d: {"ok": True, "requested": len(codes),
                                       "done": len(codes), "failed_count": 0},
        minute_filler=lambda codes, d: {"ok": True, "requested": len(codes), "done": 1,
                                        "failed_count": 1,
                                        "failed": [{"code": "300750", "bars": 0,
                                                    "last": None, "reason": "无30分钟缓存"}],
                                        "stale": ["300750"]},
        signal_runner=lambda codes, d: {"rows": [
            {"code": "600000", "name": "浦发银行", "buy_action": "买入", "ma_score": 6}]},
        gate=lambda code, d: {"ok": True, "wyckoff_score": 3, "ma_score": 6},
    )

    assert out["ok"] is True
    assert [s["stage"] for s in out["stages"]] == [
        "market_snapshot", "liquidity+risk", "kline", "minute30", "signals", "three_step"]
    assert all("elapsed_s" in s for s in out["stages"])
    assert out["pool_size"] == 2 and out["after_risk"] == 2
    assert out["available_codes"] == 1           # 300750 无日K缓存 → 不进判定
    assert out["candidates"][0]["code"] == "600000"
    assert out["candidates"][0]["minute30_ready"] is True
    # 失败票逐只留原因（日K缺失 + 30分钟缺根），且不静默
    assert any(f["code"] == "300750" and f["stage"] == "kline" for f in out["failures"])
    assert out["minute30"]["failed_count"] == 1
    # 旧的两条 note（「30分钟K缺根 N 只」「池内仍有 N 只」）不再生成，
    # 统一改由 minute30.coverage 一条口径承载
    assert not any("30分钟K缺根" in n for n in out["notes"])
    assert not any("池内仍有" in n for n in out["notes"])
    assert "coverage" in out["minute30"]
    saved = json.loads((tmp / "data" / "chan" / f"market_first_{day}.json")
                       .read_text(encoding="utf-8"))
    assert saved["chain"] == "market_first" and saved["timings"]


def test_market_first_excludes_short_daily_history(iso):
    """次新股日线不足 60 根：不进买点判定，逐只留原因，不虚增 available。"""
    tmp, cache = iso
    day = datetime.now().strftime("%Y-%m-%d")
    for code, n in (("600000", 60), ("301660", 10)):
        _seed_daily(cache, code, n)

    seen = {}

    def _signals(codes, d):
        seen["codes"] = list(codes)
        return {"rows": []}

    out = caliber.market_first(
        day,
        market_fetcher=lambda d: (["600000", "301660"],
                                  [{"sec_code": "600000", "sec_name": "浦发银行"},
                                   {"sec_code": "301660", "sec_name": "N新材"}], {}),
        screen_runner=lambda rows, q: {"pool_size": 2, "after_liquidity": 2,
                                       "after_risk": 2,
                                       "codes": ["600000", "301660"]},
        kline_filler=lambda codes, d: {"ok": True, "done": len(codes),
                                       "failed_count": 0},
        minute_filler=lambda codes, d: {"ok": True, "done": len(codes),
                                        "failed_count": 0},
        signal_runner=_signals,
        gate=lambda c, d: {"ok": False},
    )
    assert out["ok"] is True
    assert out["available_codes"] == 1 and seen["codes"] == ["600000"]
    short = out["daily_insufficient"]
    assert len(short) == 1
    assert short[0]["code"] == "301660" and short[0]["bars"] == 10
    assert short[0]["reason_key"] == "day_bars_lt_60"
    assert "日线数据不足" in short[0]["reason"]
    assert any(f.get("code") == "301660" and f.get("stage") == "kline"
               for f in out["failures"])


def test_market_first_excludes_stale_daily_history(iso):
    """日线末根早于目标日（当日没补上）→ 不进买点判定，逐只留原因。

    回归：旧实现只查「有没有缓存文件」+「够不够 60 根」，补数中断/TQ 通道被占
    导致当日日K没到位的票照样进判定，用几天前的旧K线算出来的买点会直接进池。
    """
    from datetime import date, timedelta

    tmp, cache = iso
    today = datetime.now().date()
    day = today.isoformat()
    _seed_daily(cache, "600000")                      # 末根=今天
    _seed_daily(cache, "600002", end=today - timedelta(days=3))  # 末根=3天前

    seen = {}

    def _signals(codes, d):
        seen["codes"] = list(codes)
        return {"rows": [{"code": c, "buy_action": "买入"} for c in codes]}

    out = caliber.market_first(
        day,
        market_fetcher=lambda d: (["600000", "600002"],
                                  [{"sec_code": "600000", "sec_name": "浦发银行"},
                                   {"sec_code": "600002", "sec_name": "齐鲁石化"}], {}),
        screen_runner=lambda rows, q: {"pool_size": 2, "after_liquidity": 2,
                                       "after_risk": 2,
                                       "codes": ["600000", "600002"]},
        kline_filler=lambda codes, d: {"ok": True, "done": len(codes),
                                       "failed_count": 0},
        minute_filler=lambda codes, d: {"ok": True, "done": len(codes),
                                        "failed_count": 0},
        signal_runner=_signals,
        gate=lambda c, d: {"ok": True, "wyckoff_score": 3, "ma_score": 6},
    )
    assert seen["codes"] == ["600000"], "末根过期的票不得进信号计算"
    assert out["available_codes"] == 1
    stale = out["daily_stale"]
    assert len(stale) == 1 and stale[0]["code"] == "600002"
    assert stale[0]["reason_key"] == "day_stale"
    assert stale[0]["last_bar"] == (today - timedelta(days=3)).isoformat()
    assert "日线未更新到目标日" in stale[0]["reason"]
    assert [c["code"] for c in out["candidates"]] == ["600000"]
    assert any(f.get("code") == "600002" and f.get("stage") == "kline"
               for f in out["failures"])


def test_candidates_error_not_cached_so_next_call_retries(monkeypatch, iso):
    """失败/隔日回退结果不得进当日缓存：早盘一次失败不能把一整天锁成"无候选"。

    回归（2026-12-10 审计）：``_CAND_CACHE`` 没有任何失效机制，失败也照存，
    于是复盘页与 14:30 建单链当天全部拿到同一条错误直到进程重启。
    """
    calls = {"n": 0}

    def _mf(day=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "error": "快照换手率不可用 999/1000"}
        return {"ok": True, "pool_size": 10, "after_liquidity": 2, "after_risk": 1,
                "available_codes": 1, "buy_count": 1, "gate_failed": [],
                "blocked": [], "failures": [],
                "candidates": [{"code": "600000", "name": "浦发银行",
                                "wyckoff_score": 3, "ma_score": 6}]}

    monkeypatch.setattr(caliber, "mode", lambda: "market_first")
    monkeypatch.setattr(caliber, "market_first", _mf)
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    monkeypatch.setattr(caliber, "last_success", lambda day=None: None)
    today = datetime.now().strftime("%Y-%m-%d")

    first = review.candidates_of(today)
    assert first["candidates"] == [] and first["error"]
    second = review.candidates_of(today)
    assert calls["n"] == 2, "失败结果被缓存了，第二次没有重算"
    assert [c["code"] for c in second["candidates"]] == ["600000"]
    assert not second["error"]


def test_legacy_applies_same_daily_minimum_before_signals(monkeypatch):
    """legacy 只改变票池来源，不允许次新股绕过 60 根日线下限。"""
    seen = {}
    monkeypatch.setattr(review, "get_codes", lambda: ["600000", "301660"])
    monkeypatch.setattr(caliber, "daily_coverage_asof", lambda code, day: {
        "600000": {"bars": 60, "first": "2026-09-01", "last": day},
        "301660": {"bars": 10, "first": "2026-11-14", "last": day},
    }[code])

    def _signals(codes, day):
        seen["codes"] = list(codes)
        return {"rows": []}

    out = review._candidates_legacy("2026-11-27", runner=_signals)
    assert seen["codes"] == ["600000"]
    assert out["pool_stages"] == {"cache_pool": 2, "after_daily_gate": 1}
    assert [x["code"] for x in out["daily_insufficient"]] == ["301660"]
    assert out["daily_insufficient"][0]["bars"] == 10


def test_market_first_failure_preserves_data_diagnostics(monkeypatch, iso):
    """无历史留档的失败结果也要带出已算出的筛选池与日线失败明细。"""
    stale = [{"code": "600002", "stage": "kline", "reason_key": "day_stale",
              "last_bar": "2026-12-09", "bars": 80}]
    monkeypatch.setattr(caliber, "mode", lambda: "market_first")
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    monkeypatch.setattr(caliber, "last_success", lambda day=None: None)
    monkeypatch.setattr(caliber, "market_first", lambda day=None, **kw: {
        "ok": False, "error": "达标票日线均未更新", "available_codes": 0,
        "screened_pool": ["600002"], "daily_insufficient": [],
        "daily_stale": stale, "failures": stale, "gate_failed": [],
    })
    out = review.candidates_of(datetime.now().strftime("%Y-%m-%d"))
    assert out["error"] and out["candidates"] == []
    assert out["screened_pool"] == ["600002"]
    assert out["daily_stale"] == stale and out["failures"] == stale


def test_running_candidate_result_is_not_cached(monkeypatch, iso):
    """链路运行中复用的旧快照不能锁死进程内缓存，下次必须重新取结果。"""
    calls = {"n": 0}

    def _mf(day=None, **kw):
        calls["n"] += 1
        return {"ok": True, "running": calls["n"] == 1,
                "available_codes": 1, "gate_failed": [],
                "candidates": [{"code": f"60000{calls['n']}"}]}

    monkeypatch.setattr(caliber, "mode", lambda: "market_first")
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    monkeypatch.setattr(caliber, "market_first", _mf)
    today = datetime.now().strftime("%Y-%m-%d")
    first = review.candidates_of(today)
    second = review.candidates_of(today)
    assert first["running"] is True
    assert calls["n"] == 2
    assert [x["code"] for x in second["candidates"]] == ["600002"]


def test_fill_daily_batches_and_resumes(iso):
    tmp, cache = iso
    day = "2026-11-27"
    (cache / "A_600000_day.json").write_text(
        json.dumps({"rows": [{"date": day}]}), encoding="utf-8")
    calls = []

    def _refresh(batch):
        calls.append(list(batch))
        return {"ok": True, "results": [{"code": c, "ok": True} for c in batch]}

    out = universe.fill_daily(["600000", "000001", "000002", "000003"], day,
                              batch_size=2, refresher=_refresh)
    assert out["already_fresh"] == 1
    assert calls == [["000001", "000002"], ["000003"]]
    assert out["done"] == 4 and out["failed_count"] == 0

    calls.clear()
    out2 = universe.fill_daily(["000001", "000002", "000003", "000004"], day,
                               batch_size=2, refresher=_refresh)
    assert calls == [["000004"]]              # 断点续跑：已完成的票不再取数
    assert out2["resume"] is True

    # 单票失败要能指名道姓
    out3 = universe.fill_daily(["000009"], day,
                               refresher=lambda batch: {"ok": True, "results": [
                                   {"code": "000009", "ok": False, "msg": "TQ 返回空"}]})
    assert out3["failed"] == [{"code": "000009", "reason": "TQ 返回空"}]


def test_fill_minute_marks_stale_instead_of_silent(iso):
    tmp, cache = iso
    day = "2026-11-27"
    stale_rows = [{"date": "2026-11-26", "second": "143000"} for _ in range(40)]
    (cache / "A_600000_min30.json").write_text(
        json.dumps({"rows": stale_rows}), encoding="utf-8")
    ready_rows = [{"date": day, "second": "143000"} for _ in range(40)]
    (cache / "A_300750_min30.json").write_text(
        json.dumps({"rows": ready_rows}), encoding="utf-8")

    out = universe.fill_minute(["600000", "300750"], day,
                               refresher=lambda batch: {"ok": True})
    assert out["already_ready"] == 1          # 300750 已就绪，不重复取数
    assert out["failed_count"] == 1
    item = out["failed"][0]
    assert item["code"] == "600000" and item["bars"] == 40
    assert "最后根" in item["reason"]
    assert out["stale"] == ["600000"]


def test_scheduler_shares_candidate_function(monkeypatch):
    from core.chan import chan_scheduler as sched

    sched.state["candidates"] = []
    sched.state["blocked_candidates"] = []
    seen = {}

    def _cand(day, signal_runner=None):
        seen["day"] = day
        return {"chain": "legacy", "candidates": [
            {"code": "000333", "name": "美的集团", "wyckoff_score": 3, "ma_score": 6}],
            "blocked_buy": ["600011"], "pool_stages": {"cache_pool": 219}}

    monkeypatch.setattr(review, "candidates_of", _cand)
    out = sched.compute_candidates(datetime(2026, 11, 30, 10, 0, 0))
    assert [c["code"] for c in out] == ["000333"]
    assert seen["day"] == "2026-11-30"
    assert sched.state["candidates_chain"] == "legacy"
    assert "600011" in sched.state["blocked_candidates"]


def test_scheduler_blocks_fallback_candidates_from_auto_trading(monkeypatch):
    """历史留档只供复盘展示，调度器不得把它送入建单/自动执行链。"""
    from core.chan import chan_scheduler as sched

    sched.state["candidates"] = []
    monkeypatch.setattr(review, "candidates_of", lambda day, signal_runner=None: {
        "chain": "market_first", "chain_date": "2026-12-10", "fallback": True,
        "candidates": [{"code": "600111", "name": "北方稀土"}],
    })
    out = sched.compute_candidates(datetime(2026, 12, 11, 14, 30))
    assert out == [] and sched.state["candidates"] == []
    assert "已阻止自动建单与执行" in sched.state["candidates_error"]
    assert sched.state["candidates_chain_date"] == "2026-12-10"


def test_minute_coverage_lists_missing_and_uncovered(tmp_path, monkeypatch):
    root = tmp_path / "vipdoc"
    (root / "sh" / "minline").mkdir(parents=True)

    def _raw(y, m, d):
        return (y - 2004) * 2048 + m * 100 + d

    def _rec(day_raw):
        return struct.pack("<HHfffffII", day_raw, 900, 1, 1, 1, 1, 100, 100, 0)

    (root / "sh" / "minline" / "sh600000.lc1").write_bytes(
        _rec(_raw(2026, 11, 3)) + _rec(_raw(2026, 11, 27)))
    (root / "sh" / "minline" / "sh600519.lc1").write_bytes(
        _rec(_raw(2020, 1, 2)) + _rec(_raw(2020, 1, 3)))
    monkeypatch.setattr(backtest, "_engine_config", lambda: {"minute_root": str(root)})

    out = backtest.minute_coverage(["600000", "600519", "300750"],
                                   "2026-11-01", "2026-11-30")
    assert out["checked"] == 3 and out["covered"] == 1
    reasons = {x["code"]: x["reason"] for x in out["missing"]}
    assert "缺 .lc1" in reasons["300750"]
    assert "区间未覆盖" in reasons["600519"]


def test_minute30_pool_sweep_fills_only_stale_and_retries(monkeypatch, iso):
    """池内 30 分钟「只差一天」兜底：只补 stale 票、缺一天的重试一次即补齐。

    2026-12-01 实测：44 只缓存票的 30 分钟停在 11-30（20:27 取数时 TQ 对个别
    symbol 尚未落当日 30 分钟），而 minute30 阶段只覆盖当日达标票，没人再补。
    """
    from core.chan import chan_universe_service as uni

    tmp, cache = iso
    day = datetime.now().strftime("%Y-%m-%d")
    _seed_daily(cache, "600000")

    ready = {"600000": False, "600011": False}
    attempts = {}
    calls = []

    def fake_fill(codes, d=None, **kw):
        calls.append(list(codes))
        for c in codes:
            attempts[c] = attempts.get(c, 0) + 1
            # 600011 第一次补完仍只到上一交易日（TQ 落库滞后），重试后到位
            ready[c] = attempts[c] >= 2 if c == "600011" else True
        return {"ok": True, "requested": len(codes), "done": len(codes),
                "failed_count": 0, "failed": [], "stale": []}

    monkeypatch.setattr(uni, "cache_codes", lambda: ["600000", "600011"])
    monkeypatch.setattr(uni, "minute_state",
                        lambda c, d=None: {"ready": ready.get(str(c).zfill(6), True)})
    monkeypatch.setattr(uni, "fill_minute", fake_fill)
    monkeypatch.setattr(review, "get_codes",
                        lambda: ["600000", "600011", "999999"])  # 999999 无日K

    out = caliber.market_first(
        day,
        market_fetcher=lambda d: (["600000"], [{"sec_code": "600000", "sec_name": "浦发银行"}], {}),
        screen_runner=lambda rows, q: {"pool_size": 1, "after_liquidity": 1,
                                       "after_risk": 1, "codes": ["600000"]},
        kline_filler=lambda codes, d: {"ok": True, "requested": len(codes),
                                       "done": len(codes), "failed_count": 0},
        signal_runner=lambda codes, d: {"rows": []},
        gate=lambda c, d: {"ok": False},
    )

    stages = [s["stage"] for s in out["stages"]]
    assert "minute30_pool" in stages, "兜底阶段必须可见"
    sweep = out["minute30_sweep"]
    assert sweep["stale"] == 1 and sweep["filled"] == 1, "只补未覆盖当日的票"
    assert sweep["retried"] is True and sweep["retry_done"] == 1
    assert sweep["still_stale_count"] == 0
    assert calls[0] == ["600000"] and calls[1] == ["600011"] and calls[2] == ["600011"]
    # 旧的「兜底补齐」note 不再生成；统一 coverage 显示全就绪
    assert not any("兜底补齐" in n for n in out["notes"])
    cov = out["minute30"]["coverage"]
    assert cov["pool_total"] == 3 and cov["not_ready"] == 0
    assert cov["by_reason"] == {}
    assert cov["text"] == "当日 30 分钟覆盖：池 3 只全部就绪"
    saved_ok = json.loads((tmp / "data" / "chan" / f"market_first_{day}.json")
                          .read_text(encoding="utf-8"))
    assert saved_ok["minute30"]["coverage"]["text"] == "当日 30 分钟覆盖：池 3 只全部就绪"


def test_minute30_coverage_partial_written_into_archive(monkeypatch, iso):
    """统一 30 分钟覆盖口径：留档 minute30.coverage 结构正确（部分未就绪）。

    旧的「缺根 N 只（达标票口径）」与「池内仍有 N 只（缓存池口径）」两条 note
    不再生成；分档 count 与 codes 名单必须一致，chain_status 也要透出。
    """
    from core.chan import chan_universe_service as uni

    tmp, cache = iso
    day = datetime.now().strftime("%Y-%m-%d")
    _seed_daily(cache, "600001")

    states = {
        "600001": {"ready": True},
        "600002": {"ready": False, "reason": "placeholder", "bars": 40, "day_bars": 8},
        "600003": {"ready": False, "reason": "no_day_bar", "bars": 0, "day_bars": 0},
        "600004": {"ready": False, "reason": "day_bars_lt_8", "bars": 40, "day_bars": 5},
    }
    monkeypatch.setattr(review, "get_codes", lambda: list(states))
    monkeypatch.setattr(uni, "minute_state", lambda c, d=None: states[str(c).zfill(6)])
    monkeypatch.setattr(uni, "cache_codes", lambda: ["600001"])

    out = caliber.market_first(
        day,
        market_fetcher=lambda d: (["600001"], [{"sec_code": "600001",
                                                "sec_name": "浦发银行"}], {}),
        screen_runner=lambda rows, q: {"pool_size": 1, "after_liquidity": 1,
                                       "after_risk": 1, "codes": ["600001"]},
        kline_filler=lambda codes, d: {"ok": True, "requested": len(codes),
                                       "done": len(codes), "failed_count": 0},
        minute_filler=lambda codes, d: {"ok": True, "requested": len(codes),
                                        "done": len(codes), "failed_count": 0,
                                        "failed": [], "stale": []},
        signal_runner=lambda codes, d: {"rows": []},
        gate=lambda c, d: {"ok": False},
    )

    cov = out["minute30"]["coverage"]
    assert cov["pool_total"] == 4 and cov["ready"] == 1 and cov["not_ready"] == 3
    assert cov["by_reason"]["placeholder"] == {"count": 1, "codes": ["600002"]}
    assert cov["by_reason"]["no_day_bar"] == {"count": 1, "codes": ["600003"]}
    assert cov["by_reason"]["day_bars_lt_8"] == {"count": 1, "codes": ["600004"]}
    assert cov["by_reason_labels"]["placeholder"] == "占位行（当日 8 根 OHLCV 全同）"
    assert sum(v["count"] for v in cov["by_reason"].values()) == cov["not_ready"]
    assert all(v["count"] == len(v["codes"]) for v in cov["by_reason"].values())
    assert cov["text"] == "当日 30 分钟覆盖：池 4 只中未就绪 3 只"
    assert not any("30分钟K缺根" in n or "池内仍有" in n for n in out["notes"])

    saved = json.loads((tmp / "data" / "chan" / f"market_first_{day}.json")
                       .read_text(encoding="utf-8"))
    assert saved["minute30"]["coverage"]["not_ready"] == 3
    assert caliber.chain_status(day)["market_first"]["minute30_coverage"]["not_ready"] == 3


def test_turnover_zero_falls_back_to_amount_ratio():
    """fHSL=0（非交易时段/回放）→ 回退「上一交易日成交额/流通市值」，不按 0 筛。"""
    from core.chan import chan_universe_service as uni

    val, src = uni._turnover_of(
        {"fHSL": "0", "HqDate": "20261201", "CJJEPre1": "207784.29", "Ltsz": "2371.37"},
        "2026-12-01")
    assert src == "金额口径" and 0.8 < val < 0.95, (val, src)
    assert uni._turnover_of({"fHSL": "0.59", "HqDate": "20261201"}, "2026-12-01") == (0.59, "fHSL")
    # 快照不是目标日 → 不可用（不得用别的日子的数据顶）
    val2, src2 = uni._turnover_of(
        {"fHSL": "0", "HqDate": "20261202", "CJJEPre1": "207784.29", "Ltsz": "2371.37"},
        "2026-12-01")
    assert val2 is None and src2 == "不可用"


def test_market_first_fails_closed_when_turnover_unavailable(monkeypatch):
    """换手率大面积不可用（>30%）→ 拒绝出漏斗，且不进流动性筛选。"""
    called = {"screen": 0}

    def _screen(rows, q):
        called["screen"] += 1
        return {"codes": []}

    rows = [{"sec_code": f"{i:06d}", "sec_name": "x", "换手率不可用": True} for i in range(10)]
    out = caliber.market_first(
        "2026-12-01",
        market_fetcher=lambda d: ([r["sec_code"] for r in rows], rows,
                                  {"turnover_unavailable": 10, "hq_date": "20261201"}),
        screen_runner=_screen,
    )
    assert called["screen"] == 0
    assert "换手率不可用" in (out["error"] or "")
    assert "不出池" in (out["error"] or "")
    assert out["pool_size"] == 0 and out["candidates"] == []


def test_market_first_rejects_snapshot_of_other_day(monkeypatch):
    """快照交易日 ≠ 目标日且无合格留档 → fail-closed（不许用今日快照倒推历史）。"""
    monkeypatch.setattr(caliber, "last_run", lambda day=None: None)
    called = {"screen": 0}

    def _screen(rows, q):
        called["screen"] += 1
        return {"codes": []}

    out = caliber.market_first(
        "2026-11-28",
        market_fetcher=lambda d: (["600000"], [{"sec_code": "600000", "sec_name": "浦发银行",
                                                "换手率": 1.0}], {"hq_date": "20261201"}),
        screen_runner=_screen,
    )
    assert called["screen"] == 0
    assert "快照交易日" in (out["error"] or "")
    assert out["candidates"] == []
