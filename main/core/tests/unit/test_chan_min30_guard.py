"""30 分钟数据防呆与显式补数（2026-12-02）。

覆盖五件事：
1. 占位行识别：当日 8 根 (open, high, low, close, volume) 五元组全同 → 未就绪；
   **真一字板**（8 根 OHLC 相同但 volume 各不相同）不得误杀；
2. 与日线偏离：当日末根 close 与同日**已落定**日线 close 偏离 > 0.005 → 未就绪；
   盘中快照（settled=False）不参与比对，否则 14:30 会全池误标 stale；
3. 写入侧拒写占位行，且 refresh 把整批失败/伪行/占位汇总显性化（min30_ok 等）；
4. 断点隔离：主链 ``minute30_progress.json`` 与池内兜底 ``minute30_pool_progress.json``；
5. 调度器把 30 分钟整批失败记录进 ``state``（不只记 ok/message）。
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

SECS = ("100000", "103000", "110000", "113000",
        "133000", "140000", "143000", "150000")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离配置根 + 隔离缓存目录（不碰真实 vendored 缓存）。"""
    from core import config as core_config
    from core.chan import chan_data_service as data
    from core.chan import chan_universe_service as uni

    cache = tmp_path / "state" / "data_cache"
    cache.mkdir(parents=True)
    monkeypatch.setattr(core_config, "app_root", lambda: tmp_path)
    monkeypatch.setattr(uni, "_cache_dir", lambda: cache)
    monkeypatch.setattr(data, "_cache_dir", lambda: cache)
    return tmp_path, cache, uni, data


def _write_day(cache, code, day, close, settled=True, history_close=None):
    rows = [{"date": "2026-11-28", "open": close, "high": close, "low": close,
             "close": history_close if history_close is not None else close,
             "volume": 100.0}]
    rows.append({"date": day, "open": close, "high": close, "low": close,
                 "close": close, "volume": 1000.0})
    payload = {"code": code, "period": "day", "market": "A",
               "saved_at": f"{day}T15:30:00", "settled": settled, "rows": rows}
    (cache / f"A_{code}_day.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _hist_rows(n=40):
    return [{"date": f"2026-11-{(i % 28) + 1:02d}", "second": SECS[i % 8],
             "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0,
             "volume": 100.0} for i in range(n)]


def _write_min30(cache, code, day, closes=None, volumes=None, day_secs=None,
                 history=None):
    rows = list(_hist_rows() if history is None else history)
    if closes is not None:
        secs = day_secs or SECS
        for i, c in enumerate(closes):
            rows.append({"date": day, "second": secs[i],
                         "open": c, "high": c, "low": c, "close": c,
                         "volume": (volumes or [100.0] * len(closes))[i]})
    rows.sort(key=lambda r: (r["date"], str(r["second"])))
    (cache / f"A_{code}_min30.json").write_text(
        json.dumps({"code": code, "period": "min30", "market": "A",
                    "rows": rows}, ensure_ascii=False), encoding="utf-8")


# ---------------- 1) 占位行识别（真一字板不误判） ----------------

def test_minute_state_flags_placeholder_but_not_true_limit_board(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    _write_day(cache, "600001", day, 10.0)
    _write_min30(cache, "600001", day, closes=[10.0] * 8, volumes=[0.0] * 8)

    st = uni.minute_state("600001", day)
    assert st["placeholder"] is True
    assert st["reason"] == "placeholder" and st["ready"] is False

    # 真一字板：8 根 OHLC 相同但 volume 各不相同 → 不得判成占位
    _write_day(cache, "600002", day, 10.0)
    _write_min30(cache, "600002", day, closes=[10.0] * 8,
                 volumes=[100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0])
    st2 = uni.minute_state("600002", day)
    assert st2["placeholder"] is False
    assert st2["ready"] is True and st2["reason"] == ""


# ---------------- 2) 与日线偏离 ----------------

def test_minute_state_flags_day_close_mismatch_and_ignores_intraday_snapshot(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    vols = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0]
    _write_day(cache, "600003", day, 10.5)
    _write_min30(cache, "600003", day, closes=[10.0] * 8, volumes=vols)

    st = uni.minute_state("600003", day)
    assert st["close_diff"] == pytest.approx(0.5)
    assert st["reason"] == "day_close_mismatch" and st["ready"] is False

    # 盘中快照（settled=False）不参与比对：否则 14:30 会把全池误标 stale
    _write_day(cache, "600004", day, 10.5, settled=False)
    _write_min30(cache, "600004", day, closes=[10.0] * 8, volumes=vols)
    st2 = uni.minute_state("600004", day)
    assert st2["close_diff"] is None
    assert st2["ready"] is True


def test_minute_state_flags_short_day(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    _write_day(cache, "600005", day, 10.0)
    _write_min30(cache, "600005", day, closes=[10.0] * 5,
                 volumes=[100.0, 200.0, 300.0, 400.0, 500.0])

    st = uni.minute_state("600005", day)
    assert st["day_bars"] == 5 and st["reason"] == "day_bars_lt_8"
    assert st["ready"] is False


# ---------------- 3) 写入侧拒写 + refresh 显性化 ----------------

def _stub_min30(rows_map):
    """构造 TQ 桩：1d 返回 80 根递增日线，30m 按 rows_map 返回。"""
    idx_day = pd.to_datetime(pd.bdate_range(end="2026-12-01", periods=80))

    class StubTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            if periods == ["1d"]:
                fields = {"Open": [10.0] * 80, "High": [10.2] * 80,
                          "Low": [9.9] * 80, "Close": [10.1] * 80,
                          "Volume": [1_000_000.0] * 80,
                          "Amount": [10_000.0] * 80}
                return {"1d": {k: pd.DataFrame({s: v for s in stocks},
                                               index=idx_day)
                               for k, v in fields.items()}}
            return {periods[0]: rows_map(stocks)}

    return StubTQ


def test_refresh_exposes_min30_batch_failure(env, monkeypatch):
    _tmp, cache, _uni, data = env
    _write_day(cache, "600010", "2026-12-01", 10.0)
    idx_day = pd.to_datetime(pd.bdate_range(end="2026-12-01", periods=80))

    class Boom:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            if periods == ["30m"]:
                raise RuntimeError("30m 通道断开")
            fields = {"Open": [10.0] * 80, "High": [10.2] * 80,
                      "Low": [9.9] * 80, "Close": [10.1] * 80,
                      "Volume": [1_000_000.0] * 80, "Amount": [10_000.0] * 80}
            return {"1d": {k: pd.DataFrame({s: v for s in stocks}, index=idx_day)
                           for k, v in fields.items()}}

    monkeypatch.setattr(data, "TQData", Boom)
    monkeypatch.setattr(data, "_merge_min30_from_minutes",
                        lambda code, market, today: {"ok": False, "reason": "桩"})
    out = data.refresh(codes=["600010"], minute=True)

    assert out["min30_ok"] is False
    assert "30m 通道断开" in (out["min30_error"] or "")
    assert out["min30_written"] == 0
    assert out["min30_src"] == {"None": 1}
    assert "30分钟K" in out["message"]


def test_refresh_refuses_placeholder_min30_rows(env, monkeypatch):
    _tmp, cache, _uni, data = env
    _write_min30(cache, "600011", "2026-11-28", closes=[10.0] * 8,
                 volumes=[100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0])

    def _rows(stocks):
        # 8 根完全相同的五元组 = fill_data 占位行
        idx = pd.to_datetime(["2026-12-01 10:00", "2026-12-01 10:30",
                              "2026-12-01 11:00", "2026-12-01 11:30",
                              "2026-12-01 13:30", "2026-12-01 14:00",
                              "2026-12-01 14:30", "2026-12-01 15:00"])
        vals = {"Open": [10.0] * 8, "High": [10.0] * 8, "Low": [10.0] * 8,
                "Close": [10.0] * 8, "Volume": [120_000.0] * 8,
                "Amount": [1_200.0] * 8}
        return {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                for k, v in vals.items()}

    monkeypatch.setattr(data, "TQData", _stub_min30(_rows))
    monkeypatch.setattr(data, "_merge_min30_from_minutes",
                        lambda code, market, today: {"ok": False, "reason": "桩"})
    out = data.refresh(codes=["600011"], minute=True)

    row = out["results"][0]
    assert row["min30_placeholder_dropped"] == 1, row
    assert out["min30_placeholder_dropped"] == 1
    payload = json.loads((cache / "A_600011_min30.json").read_text(encoding="utf-8"))
    assert not [r for r in payload["rows"] if r["date"] == "2026-12-01"], \
        "占位行绝不能写成已覆盖"


# ---------------- 4) 断点隔离 ----------------

def test_pool_progress_separated_from_main(env):
    tmp_path, cache, uni, _data = env
    day = "2026-12-01"
    for code in ("600020", "600021"):
        _write_day(cache, code, day, 10.0)
        _write_min30(cache, code, "2026-11-28", closes=[10.0] * 8,
                     volumes=[100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0])

    calls = []

    def fake_refresh(batch):
        calls.append(list(batch))
        for code in batch:
            _write_min30(cache, code, day, closes=[10.0] * 8,
                         volumes=[100.0, 200.0, 300.0, 400.0,
                                  500.0, 600.0, 700.0, 800.0])
        return {"ok": True}

    uni.fill_minute(["600020"], day, refresher=fake_refresh)
    uni.fill_minute(["600021"], day, refresher=fake_refresh, progress="pool")

    main = tmp_path / "data" / "chan" / "minute30_progress.json"
    pool = tmp_path / "data" / "chan" / "minute30_pool_progress.json"
    assert main.exists() and pool.exists()
    assert "600021" not in json.loads(main.read_text(encoding="utf-8"))["done"]
    assert "600021" in json.loads(pool.read_text(encoding="utf-8"))["done"]


def test_fill_minute_degrades_to_per_stock_on_batch_failure(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    for code in ("600030", "600031"):
        _write_day(cache, code, day, 10.0)

    calls = []

    def refresher(batch):
        calls.append(list(batch))
        if len(batch) > 1:
            raise RuntimeError("批量取数炸了")
        _write_min30(cache, batch[0], day, closes=[10.0] * 8,
                     volumes=[100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0])
        return {"ok": True}

    out = uni.fill_minute(["600030", "600031"], day, refresher=refresher)

    assert out["failed_count"] == 0, out
    assert out["batches"][0]["degraded"] == 2
    assert calls[0] == ["600030", "600031"]
    assert ["600030"] in calls and ["600031"] in calls


# ---------------- 5) 调度器：30 分钟整批失败显性化 ----------------

def test_scheduler_records_min30_batch_failure(monkeypatch):
    from datetime import datetime

    from core.chan import chan_scheduler as sched

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr(
        "core.chan.chan_data_service.refresh",
        lambda codes=None, count=15, full=False, **kw: {
            "ok": False, "reason_code": "gate_blocked", "message": "实盘优先",
            "min30_ok": False, "min30_error": "30m 通道断开",
            "min30_src": {"None": 411}})
    sched.state["errors"] = []
    out = sched.run_boundary(datetime(2026, 11, 30, 10, 0, 0),
                             session_factory=lambda: None)

    assert out["refresh"]["min30_ok"] is False
    assert out["refresh"]["min30_error"] == "30m 通道断开"
    assert any(e.get("reason_code") == "min30_unavailable"
               for e in sched.state["errors"])
