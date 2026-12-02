"""30 分钟显式补数入口（``POST /api/chan/data/min30/backfill``，2026-12-02）。

覆盖：
1. 只补未就绪的票，按原因分档返回完整名单（无当日根 / 少于 8 根 / 占位 /
   与日线不符 / TQ 未就绪），不笼统说「失败」；
2. 已就绪时幂等不取数；
3. 路由已注册；
4. 盘后 15:20 / 20:30 幂等重试时点（同一时点每天只跑一次，只在未就绪时取数）。
"""
from __future__ import annotations

import json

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


def _write_day(cache, code, day, close, settled=True):
    rows = [{"date": "2026-11-28", "open": close, "high": close, "low": close,
             "close": close, "volume": 100.0}]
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


def _write_min30(cache, code, day, closes=None, volumes=None, history=None):
    rows = list(_hist_rows() if history is None else history)
    if closes is not None:
        for i, c in enumerate(closes):
            rows.append({"date": day, "second": SECS[i],
                         "open": c, "high": c, "low": c, "close": c,
                         "volume": (volumes or [100.0] * len(closes))[i]})
    rows.sort(key=lambda r: (r["date"], str(r["second"])))
    (cache / f"A_{code}_min30.json").write_text(
        json.dumps({"code": code, "period": "min30", "market": "A",
                    "rows": rows}, ensure_ascii=False), encoding="utf-8")


def _seed_backfill_cases(cache, day):
    vols = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0]
    # 600040：有日线、无 30 分钟缓存 → 无当日根
    _write_day(cache, "600040", day, 10.0)
    # 600041：当日只有 5 根 → 少于 8 根
    _write_day(cache, "600041", day, 10.0)
    _write_min30(cache, "600041", day, closes=[10.0] * 5, volumes=vols[:5])
    # 600042：当日 8 根五元组全同 → 占位
    _write_day(cache, "600042", day, 10.0)
    _write_min30(cache, "600042", day, closes=[10.0] * 8, volumes=[0.0] * 8)
    # 600043：当日末根 close 与日线不符
    _write_day(cache, "600043", day, 10.5)
    _write_min30(cache, "600043", day, closes=[10.0] * 8, volumes=vols)
    # 600044：无缓存且取数失败 → TQ 未就绪
    _write_day(cache, "600044", day, 10.0)


def test_backfill_groups_failures_by_reason(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    _seed_backfill_cases(cache, day)
    codes = ["600040", "600041", "600042", "600043", "600044"]

    def refresher(batch):
        if "600044" in batch:
            raise RuntimeError("TQ 503")
        return {"ok": True}

    out = uni.backfill_minutes(day=day, codes=codes, retries=0,
                               batch_size=10, refresher=refresher)

    assert out["ok"] is False and out["requested"] == 5
    assert out["failed_count"] == 5
    assert out["by_reason"]["no_day_bar"] == ["600040"]
    assert out["by_reason"]["day_bars_lt_8"] == ["600041"]
    assert out["by_reason"]["placeholder"] == ["600042"]
    assert out["by_reason"]["day_close_mismatch"] == ["600043"]
    assert out["by_reason"]["tq_not_ready"] == ["600044"]
    assert out["by_reason_count"]["placeholder"] == 1
    assert out["by_reason_text"]["placeholder"] == "占位行（当日 8 根 OHLCV 全同）"
    assert [x["code"] for x in out["failed"]] == codes      # 完整名单，不截断
    assert out["attempts"][0]["pending"] == 5
    # 每次尝试要带批次/耗时/原因，供调度状态直接读「取了几次、为什么没成」
    att = out["attempts"][0]
    assert att["batch_size"] == 10
    assert att["elapsed_s"] >= 0.0
    assert att["by_reason_count"] == {"no_day_bar": 1, "day_bars_lt_8": 1,
                                      "placeholder": 1, "day_close_mismatch": 1,
                                      "tq_not_ready": 1}


def test_minute30_coverage_invariants(env, monkeypatch):
    """覆盖口径不变量：分档与 not_ready 同源，任意构造都不得各算各的。

    - ``sum(by_reason[*].count) == not_ready`` 恒成立；
    - ``ready + not_ready == pool_total``；
    - ``not_ready == 0`` → ``by_reason`` 必须为空、文案必须是「全部就绪」；
    - 有未就绪时每档 ``count == len(codes)``，各档名单互不重叠且都属于票池。
    """
    _tmp, _cache, uni, _data = env
    day = "2026-12-01"
    pool = ["600001", "600002", "600003", "600004",
            "600005", "600006", "600007"]
    cases = [
        {},                                                   # 全就绪
        {"600002": "placeholder"},                            # 单档单只
        {"600002": "placeholder", "600003": "no_day_bar",
         "600004": "day_close_mismatch", "600005": "tq_not_ready",
         "600006": "day_bars_lt_8", "600007": "bars_lt_30"},  # 五档 + 历史不足
        {"600002": "placeholder", "600003": "placeholder"},   # 同档多只
    ]
    for reasons in cases:
        def fake_state(code, d=None, _r=reasons):
            c = str(code).zfill(6)
            return ({"ready": False, "reason": _r[c]} if c in _r
                    else {"ready": True})

        monkeypatch.setattr(uni, "minute_state", fake_state)
        cov = uni.minute30_coverage(pool, day)
        assert cov["pool_total"] == len(pool)
        assert cov["ready"] + cov["not_ready"] == cov["pool_total"]
        assert sum(v["count"] for v in cov["by_reason"].values()) == cov["not_ready"]
        assert all(v["count"] == len(v["codes"]) for v in cov["by_reason"].values())
        assert all(len(set(v["codes"])) == len(v["codes"])
                   for v in cov["by_reason"].values())
        flat = [c for v in cov["by_reason"].values() for c in v["codes"]]
        assert len(flat) == len(set(flat)) == cov["not_ready"]
        assert set(flat) <= set(pool)
        if cov["not_ready"] == 0:
            assert cov["by_reason"] == {} and cov["by_reason_labels"] == {}
            assert cov["text"] == f"当日 30 分钟覆盖：池 {len(pool)} 只全部就绪"
        else:
            assert cov["text"] == (f"当日 30 分钟覆盖：池 {len(pool)} 只中"
                                   f"未就绪 {cov['not_ready']} 只")
            for key in cov["by_reason"]:
                assert cov["by_reason_labels"][key]

    # 取数失败原因优先于结构判定（同一只票不能同时计进两档）
    monkeypatch.setattr(uni, "minute_state",
                        lambda c, d=None: ({"ready": False, "reason": "placeholder"}
                                           if str(c).zfill(6) == "600002"
                                           else {"ready": True}))
    cov = uni.minute30_coverage(pool, day, {"600002": "tq_not_ready"})
    assert cov["not_ready"] == 1
    assert cov["by_reason"] == {"tq_not_ready": {"count": 1, "codes": ["600002"]}}


def test_backfill_is_idempotent_when_ready(env):
    _tmp, cache, uni, _data = env
    day = "2026-12-01"
    vols = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0]
    _write_day(cache, "600050", day, 10.0)
    _write_min30(cache, "600050", day, closes=[10.0] * 8, volumes=vols)

    calls = []
    out = uni.backfill_minutes(day=day, codes=["600050"],
                               refresher=lambda batch: calls.append(batch) or {"ok": True})

    assert out["ok"] is True and out["already_ready"] == 1
    assert out["attempts"] == [] and calls == []


def test_backfill_route_registered():
    from core.api.chan import router
    paths = {r.path for r in router.routes}
    assert "/api/chan/data/min30/backfill" in paths


def test_scheduler_min30_retry_is_idempotent(monkeypatch):
    from datetime import datetime

    from core.chan import chan_scheduler as sched

    calls = []

    def fake_backfill(day=None, retries=1):
        calls.append((day, retries))
        return {"ok": False, "day": day, "failed_count": 2,
                "failed": [{"code": "600415"}, {"code": "600438"}],
                "by_reason_count": {"placeholder": 2},
                # 调度状态要能直接读「取了几次、每次批次/耗时/结果/原因」
                "attempts": [{"attempt": 1, "batch_size": 411, "pending": 2,
                              "ok": False, "done": 0, "failed_count": 2,
                              "by_reason_count": {"placeholder": 2},
                              "elapsed_s": 3.06, "stopped_reason": None}]}

    sched.state["errors"] = []
    sched.state["min30_retry"] = []
    sched._min30_retry_done.clear()

    first = sched.run_min30_retry(datetime(2026, 12, 1, 15, 20, 30),
                                  backfiller=fake_backfill)
    second = sched.run_min30_retry(datetime(2026, 12, 1, 15, 20, 50),
                                   backfiller=fake_backfill)
    assert first["slot"] == "15:20" and first["ok"] is False
    assert second is None                       # 同一时点每天只跑一次
    assert calls == [("2026-12-01", 1)]
    assert first["attempts"][0]["batch_size"] == 411
    assert first["attempts"][0]["elapsed_s"] == 3.06
    assert first["attempts"][0]["by_reason_count"] == {"placeholder": 2}
    assert first["attempts"][0]["ok"] is False
    assert any(e.get("reason_code") == "min30_unready"
               for e in sched.state["errors"])
    assert sched.run_min30_retry(datetime(2026, 12, 1, 15, 21, 0),
                                 backfiller=fake_backfill) is None

    # 20:30 是第二个幂等时点
    third = sched.run_min30_retry(datetime(2026, 12, 1, 20, 30, 10),
                                  backfiller=fake_backfill)
    assert third["slot"] == "20:30"
    assert calls[-1] == ("2026-12-01", 1)
