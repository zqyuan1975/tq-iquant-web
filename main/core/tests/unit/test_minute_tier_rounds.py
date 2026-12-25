# -*- coding: utf-8 -*-
"""分层取数第 2 步：t1/t2 降频派发 + 盘后补全（0025 方案 §2/§3）。

覆盖：
1. t0 每轮、t1 每 300 秒、t2 只在 ``[14:47,14:50)``；
2. 开关关闭时派发集合与接入前逐字一致（全池每轮）；
3. 当日首轮（backfill）全池，不被分档裁掉；
4. 盘后补全：分批、失败重试、两层 claim 互不干扰、缺口台账在补全之后才写；
5. 红线：1m/5m 策略覆盖的票与持仓票（t0）任何分档结果下都不降频；
6. ``_apply_adaptive`` 用全池代码数而非本轮派发子集。
"""
from __future__ import annotations

import threading
from datetime import date, datetime, time, timedelta

from core.services import kline_coverage_ledger as ledger
from core.services.minute_download import protocol
from core.services.minute_download.downloader import (
    SOURCE, DownloadConfig, MinuteDownloadService, expected_today_labels,
)
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.store import MinuteStore

DAY = date(2026, 12, 25)  # 周五，2026 休市表不含该日


# ---------------------------------------------------------------------------
# 工具：假主站（可指定某些代码前 N 次失败）/ 下载器装配 / 历史覆盖预置
# ---------------------------------------------------------------------------

def _record(day, hh, mm, close=10.0):
    return protocol.BarRecord(day=day, minute=time(hh, mm), open=close,
                              high=close, low=close, close=close,
                              amount=1000.0, volume=100)


def _day_records(day, start_hhmm, end_hhmm):
    out = []
    cursor = datetime.combine(day, start_hhmm)
    limit = datetime.combine(day, end_hhmm)
    while cursor <= limit:
        out.append(_record(day, cursor.hour, cursor.minute))
        cursor += timedelta(minutes=1)
    return out


class _Source:
    """按「最新在前」切片返回记录，并记录每次请求的 (code, start, count)。"""

    def __init__(self, records, fail=None):
        self.records = sorted(
            records, key=lambda r: (r.day, r.minute), reverse=True)
        self.calls = []
        self.fail = dict(fail or {})       # code -> 剩余失败次数
        self._lock = threading.Lock()

    def __call__(self, host, port, market, code, start, count):
        with self._lock:
            self.calls.append((code, start, count))
            left = int(self.fail.get(code) or 0)
            if left > 0:
                self.fail[code] = left - 1
                raise OSError("source down")
            return self.records[start:start + count]

    def take(self):
        with self._lock:
            calls = list(self.calls)
            self.calls.clear()
        return calls


def _cover_history(tmp_path, codes):
    """把回看窗口内的历史交易日记为已覆盖（复现「台账无缺日」）。"""
    days = ledger.trading_days(
        DAY - timedelta(days=30), DAY - timedelta(days=1))
    for code in codes:
        ledger.record_coverage(code, "1m", ledger.FIELD_ALL,
                               [(d, d) for d in days], source=SOURCE,
                               db_path=tmp_path / "ledger.sqlite3")


def _service(tmp_path, source, codes, tiers, clock, **cfg):
    cfg.setdefault("max_req_per_second", 0)
    cfg.setdefault("retry_times", 0)
    cfg.setdefault("retry_backoff_seconds", 0)
    cfg.setdefault("intraday_count", 3)
    return MinuteDownloadService(
        store=MinuteStore(tmp_path / "minute.sqlite3"),
        config=DownloadConfig(**cfg),
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: {"codes": list(codes), "tiers": dict(tiers)},
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=source,
        clock=clock,
    )


def _pool(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


def _full_day_source(fail=None):
    return _Source(_day_records(DAY, time(9, 31), time(15, 0)), fail=fail)


# ---------------------------------------------------------------------------
# 1. 分档派发（t0 每轮 / t1 每 300 秒 / t2 只在窗口内）
# ---------------------------------------------------------------------------

def test_tier_dispatch_off_matches_legacy_rounds(tmp_path):
    """开关关闭：每轮派发全池，与接入前逐字一致（对照实验）。"""
    codes = ["600000", "600001", "600002"]
    tiers = {"600000": "t0", "600001": "t1", "600002": "t2"}
    box = {"now": datetime(2026, 12, 25, 10, 0)}
    path = _pool(tmp_path, "off")
    _cover_history(path, codes)
    source = _full_day_source()
    svc = _service(path, source, codes, tiers, lambda: box["now"],
                   tiering_enabled=False)

    per_round = []
    for stamp in ((10, 0), (10, 1), (10, 5)):
        box["now"] = datetime(2026, 12, 25, stamp[0], stamp[1], 30)
        svc.run_once()
        per_round.append({code for code, _s, _c in source.take()})
    assert per_round == [set(codes)] * 3


def test_tier_dispatch_t0_every_round_t1_300s_t2_window_only(tmp_path):
    codes = ["600000", "600001", "600002"]
    tiers = {"600000": "t0", "600001": "t1", "600002": "t2"}
    box = {"now": datetime(2026, 12, 25, 10, 0)}
    path = _pool(tmp_path, "on")
    _cover_history(path, codes)
    source = _full_day_source()
    svc = _service(path, source, codes, tiers, lambda: box["now"],
                   tiering_enabled=True)

    # 首轮 backfill：全池都必须派发（分层不得裁掉当日早段）
    first = svc.run_once()
    assert first["mode"] == "backfill"
    assert {code for code, _s, _c in source.take()} == set(codes)

    # 下一轮（+60s）：只有 t0；t1 未到节拍、t2 不在窗口
    box["now"] = datetime(2026, 12, 25, 10, 1, 30)
    second = svc.run_once()
    assert second["mode"] == "intraday"
    assert [code for code, _s, _c in source.take()] == ["600000"]

    # +5.5 分钟：t1 到节拍（≥ 300 - interval/2），t2 仍不在窗口
    box["now"] = datetime(2026, 12, 25, 10, 5, 30)
    third = svc.run_once()
    assert sorted(code for code, _s, _c in source.take()) == \
        ["600000", "600001"]
    # t1 一次请求覆盖两次轮询之间的分钟（intraday_count=3 → 取 7 根）
    assert third["tiers"]["t1"] == 1


def test_t1_and_t2_request_more_bars_than_t0(tmp_path):
    codes = ["600000", "600001", "600002"]
    tiers = {"600000": "t0", "600001": "t1", "600002": "t2"}
    box = {"now": datetime(2026, 12, 25, 14, 46, 30)}
    path = _pool(tmp_path, "count")
    _cover_history(path, codes)
    source = _full_day_source()
    svc = _service(path, source, codes, tiers, lambda: box["now"],
                   tiering_enabled=True)
    svc.run_once()                 # 首轮 backfill：全池，同时确立 t1 节拍
    source.take()

    # 14:47 进入 t2 预拉窗口：t2 拉一根（覆盖到当前全部已闭合标签 + 余量）
    box["now"] = datetime(2026, 12, 25, 14, 47, 30)
    svc.run_once()
    calls = {code: count for code, _s, count in source.take()}
    expected = len(expected_today_labels(DAY, box["now"]))
    assert set(calls) == {"600000", "600002"}      # t1 未到节拍
    assert calls["600000"] == 3
    assert calls["600002"] == min(expected + 5, svc.config.page_size)
    assert calls["600002"] > calls["600000"]

    # 14:48 同一票当日只拉一次
    box["now"] = datetime(2026, 12, 25, 14, 48, 30)
    svc.run_once()
    assert "600002" not in {code for code, _s, _c in source.take()}


def test_red_line_t0_never_downgraded(tmp_path):
    """1m/5m 策略覆盖与持仓（t0）在每次轮询都必须派发。"""
    codes = ["600000", "600001", "600002", "600003"]
    tiers = {"600000": "t0",   # 1m 策略覆盖
             "600001": "t0",   # 会话持仓（build_tier_map 强制 t0）
             "600002": "t1",
             "600003": "t2"}
    box = {"now": datetime(2026, 12, 25, 10, 0)}
    path = _pool(tmp_path, "redline")
    _cover_history(path, codes)
    source = _full_day_source()
    svc = _service(path, source, codes, tiers, lambda: box["now"],
                   tiering_enabled=True)
    svc.run_once()                 # 首轮全池
    source.take()

    seen: set = set()
    for minute in range(1, 6):
        box["now"] = datetime(2026, 12, 25, 10, minute, 30)
        svc.run_once()
        dispatched = {code for code, _s, _c in source.take()}
        assert {"600000", "600001"} <= dispatched    # t0 每轮必派发
        # t2 从不在盘中派发
        assert "600003" not in dispatched
        seen |= dispatched
    # 600002（t1）只在 300 秒节拍上出现，不是每轮
    assert "600002" in seen


def test_adaptive_uses_full_pool_under_tiering(tmp_path):
    """t1 轮只派发 t0 子集时，档位仍按全池计算（回归 df03e72）。"""
    codes = ["6%05d" % i for i in range(200)]
    tiers = {code: "t1" for code in codes}
    tiers["600000"] = "t0"
    box = {"now": datetime(2026, 12, 25, 10, 1, 30)}
    path = _pool(tmp_path, "adaptive")
    source = _full_day_source()
    svc = _service(path, source, codes, tiers, lambda: box["now"],
                   tiering_enabled=True)
    svc._backfill_day = DAY
    svc._last_lowfreq_at = datetime(2026, 12, 25, 10, 0, 30)   # t1 未到节拍
    seen = []
    svc._apply_adaptive = lambda pool_size: seen.append(pool_size)

    svc.run_once()
    assert len(source.take()) == 1          # 只有 t0 派发
    assert seen == [len(codes)]             # 但档位按全池


# ---------------------------------------------------------------------------
# 2. 盘后补全（15:00–15:10 分批 + 失败重试 + 台账时点）
# ---------------------------------------------------------------------------

def _post_close_service(tmp_path, source, codes, **cfg):
    box = {"now": datetime(2026, 12, 25, 10, 0, 30)}
    path = _pool(tmp_path, "post")
    _cover_history(path, codes)
    cfg.setdefault("post_close_fill_enabled", True)
    cfg.setdefault("post_close_fill_batch", 2)
    svc = _service(path, source, codes, {}, lambda: box["now"], **cfg)
    svc.run_once()          # 盘中首轮：确立「当日已回填」，并让每票走一次 claim
    source.take()
    return svc, box


def test_post_close_fills_in_batches(tmp_path):
    codes = ["600000", "600001", "600002", "600003", "600004"]
    source = _full_day_source()
    svc, box = _post_close_service(tmp_path, source, codes)

    sizes = []
    for minute in (0, 1, 2, 3):
        box["now"] = datetime(2026, 12, 25, 15, minute, 30)
        summary = svc.run_once()
        assert summary["mode"] == "post_close"
        sizes.append(len(source.take()))
    # 每轮最多 2 只，5 只三轮跑完，第四轮空转
    assert sizes == [2, 2, 1, 0]
    stats = svc.status()["post_close"]
    assert stats["attempted"] == 5 and stats["filled"] == 5
    assert stats["pending"] == 0 and stats["failed"] == 0


def test_post_close_retries_failed_code_next_round(tmp_path):
    codes = ["600000", "600001", "600002", "600003"]
    source = _full_day_source()
    svc, box = _post_close_service(tmp_path, source, codes)
    source.fail["600001"] = 1          # 盘后第一轮该票失败一次

    box["now"] = datetime(2026, 12, 25, 15, 0, 30)
    first = svc.run_once()
    assert first["post_close"]["failed"] == 1
    assert first["failures"] == 1
    assert sorted(code for code, _s, _c in source.take()) == ["600000", "600001"]

    # 失败票回队：后续轮次重试并成功（max_attempts=2 内）；failed 是累计值
    retried = []
    for minute in (1, 2):
        box["now"] = datetime(2026, 12, 25, 15, minute, 30)
        summary = svc.run_once()
        retried.extend(code for code, _s, _c in source.take())
        assert summary["post_close"]["failed"] == 1      # 本轮无新增失败
    assert "600001" in retried
    stats = svc.status()["post_close"]
    assert stats["failed"] == 1 and stats["filled"] == 4
    assert stats["pending"] == 0


def test_post_close_gap_scan_runs_after_fill(tmp_path):
    codes = ["600000", "600001"]
    source = _full_day_source()
    svc, box = _post_close_service(tmp_path, source, codes)
    # 补全开启 → 扫描时点后移到 15:11（补全结束 +1 分钟）
    assert svc.status()["config"]["gap_scan_time"] == "15:11"

    for minute in (0, 5):
        box["now"] = datetime(2026, 12, 25, 15, minute, 30)
        svc.run_once()
        assert svc._gap_scan_day is None      # 补全未结束，不得记真缺口

    box["now"] = datetime(2026, 12, 25, 15, 11, 30)
    svc.run_once()
    assert svc._gap_scan_day == DAY


def test_post_close_window_ends_and_keeps_gate_state(tmp_path):
    """15:10 之后不再补全（回 after_window），但补全轮不跑 intraday。"""
    codes = ["600000"]
    source = _full_day_source()
    svc, box = _post_close_service(tmp_path, source, codes)

    box["now"] = datetime(2026, 12, 25, 15, 10)
    summary = svc.run_once()
    assert summary["mode"] == "post_close"
    assert svc.status()["gate"]["state"] == "post_close"

    box["now"] = datetime(2026, 12, 25, 15, 12, 30)
    summary = svc.run_once()
    assert summary["mode"] == "idle"
    assert svc.status()["gate"]["state"] == "after_window"


def test_post_close_disabled_keeps_legacy_gate_and_scan(tmp_path):
    """开关关闭：15:00–15:10 仍是 active（跑 intraday），扫描时点仍 15:05。"""
    codes = ["600000"]
    box = {"now": datetime(2026, 12, 25, 15, 0, 30)}
    path = _pool(tmp_path, "legacy")
    _cover_history(path, codes)
    source = _full_day_source()
    svc = _service(path, source, codes, {}, lambda: box["now"],
                   post_close_fill_enabled=False)
    assert svc.status()["config"]["gap_scan_time"] == "15:05"
    summary = svc.run_once()
    assert summary["mode"] == "backfill"       # 首轮仍是回填，不是补全
    assert svc.status()["gate"]["state"] == "active"


def test_post_close_and_today_claims_are_independent(tmp_path):
    """盘中已补过的票，盘后补全仍能补（两套 claim 互不干扰）。"""
    codes = ["600000"]
    source = _full_day_source()
    svc, box = _post_close_service(tmp_path, source, codes)
    assert "600000" in svc._today_fill_codes      # 盘中 claim 已占用

    box["now"] = datetime(2026, 12, 25, 15, 0, 30)
    svc.run_once()
    assert len(source.take()) == 1                 # 盘后 claim 独立，仍会补


def test_gap_scan_time_config_override(tmp_path):
    cfg = DownloadConfig.from_section({"gap_scan_time": "15:20"})
    assert cfg.gap_scan_time == "15:20"
    cfg = DownloadConfig.from_section({})
    assert cfg.gap_scan_time == ""
    assert cfg.post_close_fill_enabled is False
    assert cfg.post_close_fill_batch == 400
