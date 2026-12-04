"""14:30 建单边界的 30 分钟「时效」修复（2026-12-05）。

体检发现的缺口（模拟复现）：

- 14:15 预热把 1m 拉到 14:15 后落盘，当日 7 根，最后一根标 ``143000``，但
  ``close`` 是 14:15 的价（14:01–14:15 的部分桶）；
- 14:30 边界按「根数」判据 expected=7 / got=7 → 认为已齐，**不再重聚**；
- 14:30–14:50 的重试同理不重聚 → 14:30 确认用的是 14:1x 的价。

修法：14:30 边界先 ``pull_minutes`` 补拉 1m，再 ``refresh(force_min30=True)``
无视根数判据强制重聚。本文件锁住三件事：
1. ``force`` 能压过根数判据；
2. 补拉后重聚，``143000`` 的 close 确实是 14:30 的价；
3. ``run_boundary`` 在 14:30 先补拉、再带 ``force_min30=True``；其他边界不补拉。
"""
from __future__ import annotations

import datetime as dt

import pytest


def _minute_bars(day: str, until: str, start_price: float = 10.0):
    """构造当日 1m 行：09:30 到 ``until``（含），每分钟 +0.01。"""
    y, m, d = (int(x) for x in day.split("-"))
    hh, mm = (int(x) for x in until.split(":"))
    t = dt.datetime(y, m, d, 9, 30)
    end = dt.datetime(y, m, d, hh, mm)
    bars, price = [], start_price
    while t <= end:
        if not (t.hour == 12
                or (t.hour == 11 and t.minute > 30)
                or (t.hour == 13 and t.minute < 1)):
            price = round(price + 0.01, 3)
            bars.append({"bar_time": t.strftime("%Y-%m-%d %H:%M"), "open": price,
                         "high": round(price + 0.02, 3), "low": round(price - 0.02, 3),
                         "close": price, "volume": 100, "amount": 1000})
        t += dt.timedelta(minutes=1)
    return bars


class _Store:
    def __init__(self, bars):
        self._bars = bars

    def bars_between(self, code, period, start, end):
        return self._bars


def _history(days: int = 40):
    """够 30 根门槛的历史 30 分钟根；逐根不同，避免被判成占位行。"""
    rows, d0, k = [], dt.date(2026, 9, 1), 0
    while len({r["date"] for r in rows}) < days:
        if d0.weekday() < 5:
            for sec in ("100000", "103000", "110000", "113000",
                        "133000", "140000", "143000", "150000"):
                k += 1
                p = round(9.0 + k * 0.001, 3)
                rows.append({"date": d0.isoformat(), "second": sec, "open": p,
                             "high": round(p + 0.05, 3), "low": round(p - 0.05, 3),
                             "close": p, "volume": 1000 + k, "amount": (1000 + k) * p})
        d0 += dt.timedelta(days=1)
    return rows


def test_should_merge_min30_force_overrides_count(monkeypatch):
    """7 根（含 14:1x 的部分桶）在 14:30 判据下算「齐」，只有 force 才会重聚。"""
    from core.chan import chan_data_service as dsv

    day = "2026-12-07"
    rows = _history() + [
        {"date": day, "second": s, "open": 10.0, "high": 10.0, "low": 10.0,
         "close": 10.0, "volume": 1}
        for s in ("100000", "103000", "110000", "113000",
                  "133000", "140000", "143000")]

    now_1430 = dt.datetime(2026, 12, 7, 14, 30)
    assert dsv._closed_m30_expected(now_1430) == 7
    # 根数判据：看着「齐了」→ 不重聚（这正是缺口本身）
    assert dsv._should_merge_min30(rows, day, now=now_1430) is False
    # force 压过判据
    assert dsv._should_merge_min30(rows, day, force=True, now=now_1430) is True


def test_force_remerge_replaces_partial_bar_with_true_close(monkeypatch):
    """14:15 写的 143000（14:1x 价）→ 补拉后重聚必须是 14:30 的价。"""
    from core.chan import chan_data_service as dsv

    day = "2026-12-07"
    hist = _history()
    monkeypatch.setattr(dsv, "_load_rows", lambda code, market, period=None: list(hist))
    saved = {}
    monkeypatch.setattr(dsv, "_write_cache_json",
                        lambda path, payload: saved.update(rows=payload["rows"]))

    # ① 14:15 预热：1m 只到 14:14
    res1 = dsv._merge_min30_from_minutes("600000", "A", day,
                                         store=_Store(_minute_bars(day, "14:14")))
    assert res1.get("ok") is True
    rows1 = saved["rows"]
    day1 = [r for r in rows1 if r["date"] == day]
    assert len(day1) == 7                      # 6 根整桶 + 1 根部分桶
    close_1414 = day1[-1]["close"]
    assert day1[-1]["second"] == "143000"

    # ② 14:30 边界：补拉到 14:30 → 强制重聚
    monkeypatch.setattr(dsv, "_load_rows", lambda code, market, period=None: list(rows1))
    res2 = dsv._merge_min30_from_minutes("600000", "A", day,
                                        store=_Store(_minute_bars(day, "14:30")))
    assert res2.get("ok") is True
    day2 = [r for r in saved["rows"] if r["date"] == day]
    assert len(day2) == 7
    assert day2[-1]["second"] == "143000"
    close_1430 = day2[-1]["close"]
    assert close_1430 > close_1414             # 14:15–14:30 的 15 分钟价差进来了
    # 部分桶 15 根 + 后 15 根 = 30 根 1m，close 必须是 14:30 那根
    assert close_1430 == pytest.approx(_minute_bars(day, "14:30")[-1]["close"])


def test_boundary_1430_pulls_then_forces_remerge(monkeypatch):
    """14:30：先补拉 1m，再 refresh(force_min30=True)；10:00 不补拉也不 force。"""
    from core.chan import chan_scheduler as sched

    events = []

    def _pull(now, min_interval=60.0):
        events.append(("pull", now.strftime("%H:%M")))
        return {"ok": True, "day": now.date().isoformat(), "requested": 1}

    def _fake_refresh(codes=None, count=15, full=False, minute=True,
                      force_min30=False):
        events.append(("refresh", force_min30))
        return {"ok": False, "reason_code": "test_stub", "message": "stub"}

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr(sched, "_maybe_pull_pool_minutes", _pull)
    monkeypatch.setattr("core.chan.chan_data_service.refresh", _fake_refresh)
    sched.state["errors"] = []

    sched.run_boundary(dt.datetime(2026, 12, 7, 14, 30, 5))
    assert events == [("pull", "14:30"), ("refresh", True)]

    events.clear()
    sched.run_boundary(dt.datetime(2026, 12, 7, 10, 0, 0))
    assert events == [("refresh", False)]


def test_pull_throttled_within_wait(monkeypatch):
    """同一分钟内重试不重复拉数（442 只 1m 不能每 10 秒重拉一遍）。"""
    from core.chan import chan_scheduler as sched

    calls = []
    monkeypatch.setattr(sched, "_pull_pool_minutes",
                        lambda now: calls.append(now) or {"ok": True})
    sched._min30_pull_at = None

    t0 = dt.datetime(2026, 12, 7, 14, 30, 5)
    assert sched._maybe_pull_pool_minutes(t0).get("ok") is True
    res = sched._maybe_pull_pool_minutes(t0 + dt.timedelta(seconds=10))
    assert res.get("reason") == "throttled"
    assert len(calls) == 1
    # 超过 60 秒后允许再拉
    assert sched._maybe_pull_pool_minutes(t0 + dt.timedelta(seconds=70)).get("ok") is True
    assert len(calls) == 2
    sched._min30_pull_at = None
