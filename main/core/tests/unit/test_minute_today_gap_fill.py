# -*- coding: utf-8 -*-
"""分钟下载：会话中途启动的「当日缺口」补齐（回归用例）。

事故（2026-12-25 只读核查）：会话 11:12:30 启动、池 501 只，其中 103 只只有
11:08 之后的 23 根，缺 09:31–11:07 共 97 根，且盘中不会自愈。原因是最新交易日
首轮 backfill 只按「台账里缺哪些交易日」决定是否发请求，对「今天已有部分 bar、
台账无缺日」的票直接 return；盘中轮每票只取最新 intraday_count 根，追不回早段。

本文件只覆盖当日缺口：按「已闭合应得根数 − 已入库根数」判断并按当日区间补一次，
每票每日一次，请求走同一条限频/主站池链路。全部离线，用临时 sqlite。
"""
import logging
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
DLOGGER = "core.services.minute_download.downloader"


# ---------------------------------------------------------------------------
# 工具：主站假数据源 / 下载器装配 / 台账预置
# ---------------------------------------------------------------------------

def _bar(day, hh, mm, close=10.0):
    return {
        "stime": "%s%02d%02d00" % (day.strftime("%Y%m%d"), hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 100, "amount": 1000.0,
    }


def _record(day, hh, mm, close=10.0):
    return protocol.BarRecord(day=day, minute=time(hh, mm), open=close,
                              high=close, low=close, close=close,
                              amount=1000.0, volume=100)


def _day_records(day, start_hhmm, end_hhmm):
    """某日 [start, end] 的逐分钟记录（升序）。"""
    out = []
    cursor = datetime.combine(day, start_hhmm)
    limit = datetime.combine(day, end_hhmm)
    while cursor <= limit:
        out.append(_record(day, cursor.hour, cursor.minute))
        cursor += timedelta(minutes=1)
    return out


class _Source:
    """按「最新在前」的真实主站语义切片返回记录，并记录每次请求区间。"""

    def __init__(self, records, fail_times=0):
        self.records = sorted(
            records, key=lambda r: (r.day, r.minute), reverse=True)
        self.calls = []
        self._fail_left = fail_times
        self._lock = threading.Lock()

    def __call__(self, host, port, market, code, start, count):
        with self._lock:
            self.calls.append((code, start, count))
            if self._fail_left > 0:
                self._fail_left -= 1
                raise OSError("source down")
        return self.records[start:start + count]


def _cover_history(db, code, today):
    """把回看窗口内的历史交易日全部记为已覆盖（复现「台账无缺日」）。"""
    days = ledger.trading_days(
        today - timedelta(days=30), today - timedelta(days=1))
    ledger.record_coverage(code, "1m", ledger.FIELD_ALL,
                           [(d, d) for d in days], source=SOURCE, db_path=db)
    return days


def _service(tmp_path, source, codes=("600000",), now=None, **cfg):
    cfg.setdefault("max_req_per_second", 0)
    cfg.setdefault("retry_times", 0)
    cfg.setdefault("retry_backoff_seconds", 0)
    if callable(now):
        clock = now
    else:
        clock = (lambda: now) if now is not None else None
    return MinuteDownloadService(
        store=MinuteStore(tmp_path / "minute.sqlite3"),
        config=DownloadConfig(**cfg),
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: list(codes),
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=source,
        clock=clock,
    )


def _today_labels_in_store(store, code, day):
    return {bar["bar_time"][11:16]
            for bar in store.bars_between(code, "1m",
                                          day.isoformat(), day.isoformat())}


# ---------------------------------------------------------------------------
# 口径：当日「已闭合应得标签」（午休 / 收盘边界）
# ---------------------------------------------------------------------------

def test_expected_today_labels_boundaries():
    def count(hh, mm):
        return len(expected_today_labels(DAY, datetime(2026, 12, 25, hh, mm)))

    assert count(9, 30) == 0          # 还没有任何闭合分钟
    assert count(9, 31) == 0
    assert count(9, 32) == 1          # 09:31
    assert count(11, 31) == 120       # 早盘 09:31..11:30
    assert count(12, 59) == 120       # 午休不产根
    assert count(13, 1) == 120        # 13:00 不是有效标签
    assert count(13, 2) == 121        # 13:01
    assert count(15, 1) == 240        # 收盘后满 240 根，不再增长
    assert count(16, 0) == 240
    # 非当日 → 空（跨日不补）
    assert expected_today_labels(DAY, datetime(2026, 12, 24, 11, 0)) == []


# ---------------------------------------------------------------------------
# 主回归：11:12 启动、库里只有 11:08 之后的 bar
# ---------------------------------------------------------------------------

def test_midday_start_fills_today_gap_then_stops(tmp_path):
    now_box = {"now": datetime(2026, 12, 25, 11, 12, 30)}
    source = _Source(
        _day_records(DAY, time(9, 31), time(11, 12))       # 源侧今日 102 根
        + _day_records(DAY - timedelta(days=1), time(14, 58), time(15, 0)))
    svc = _service(tmp_path, source, now=lambda: now_box["now"])
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)

    # 实测形态：库里只有 11:08 之后的 5 根已闭合 bar（11:08..11:12）
    seeded = [_bar(DAY, 11, mm) for mm in range(8, 13)]
    svc.store.upsert_bars("600000", "1m", seeded)

    first = svc.run_once()

    # 1) 首轮向该票发了「覆盖 09:30–11:07」的当日区间请求：最新 N 根至少
    #    要够到今日开盘首根（102 根 = 09:31..11:12），start 必须从 0 起。
    assert first["mode"] == "backfill"
    assert len(source.calls) == 1
    code, start, count = source.calls[0]
    assert code == "600000" and start == 0
    assert count >= 102, "请求根数必须覆盖到 09:31（含正在形成的那根余量）"
    assert count <= svc.config.page_size

    # 2) 缺口闭合：09:31..11:11 全部入库，且只写今日（昨日记录不落库）
    labels = _today_labels_in_store(svc.store, "600000", DAY)
    expected = {t.strftime("%H:%M") for t in
                expected_today_labels(DAY, now_box["now"])}
    assert len(expected) == 101                    # 09:31..11:11
    assert expected.issubset(labels)
    assert "09:31" in labels and "11:07" in labels
    assert svc.store.count("600000") == 102        # 今日 102 根，昨日不落库
    assert first["requests"] == 1
    assert first["bars"] == 102                    # 覆盖写（幂等，不重复计行）

    # 3) 第二轮（盘中轻量轮）只取最新 10 根，不再重复拉早段
    source.calls.clear()
    now_box["now"] = datetime(2026, 12, 25, 11, 13, 30)
    second = svc.run_once()
    assert second["mode"] == "intraday"
    assert source.calls == [("600000", 0, 10)]

    # 4) 即使回填轮再来一次（如整轮失败重试 / intraday_count=0），当日补齐
    #    也不重复：台账无缺日 + 已记账 → 零请求
    source.calls.clear()
    svc._backfill_day = None
    third = svc.run_once()
    assert third["mode"] == "backfill"
    assert source.calls == []
    assert third["requests"] == 0


# ---------------------------------------------------------------------------
# 无需补齐 / 每票每日一次 / 计入限频
# ---------------------------------------------------------------------------

def test_today_complete_needs_no_request(tmp_path):
    now_box = {"now": datetime(2026, 12, 25, 10, 0, 30)}
    source = _Source(_day_records(DAY, time(9, 31), time(10, 0)))
    svc = _service(tmp_path, source, now=lambda: now_box["now"])
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)
    # 09:31..09:59 齐全 = 10:00:30 时应得的全部已闭合标签
    svc.store.upsert_bars(
        "600000", "1m", [_bar(DAY, 9, mm) for mm in range(31, 60)])

    summary = svc.run_once()
    assert summary["mode"] == "backfill"
    assert summary["requests"] == 0
    assert source.calls == []


def test_today_fill_runs_once_per_code_per_day(tmp_path):
    """补齐记账：同一票同一天第二次调用直接跳过，不再发请求。"""
    now = datetime(2026, 12, 25, 11, 12, 30)
    source = _Source(_day_records(DAY, time(9, 31), time(11, 12)))
    svc = _service(tmp_path, source, now=now)
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)
    svc.store.upsert_bars("600000", "1m", [_bar(DAY, 11, 10)])

    assert svc._fill_today_gap("600000", DAY, now)["requests"] == 1
    assert svc._fill_today_gap("600000", DAY, now)["requests"] == 0
    assert len(source.calls) == 1


def test_today_fill_request_goes_through_rate_limiter(tmp_path):
    class _SpyLimiter:
        def __init__(self):
            self.calls = 0

        def acquire(self):
            self.calls += 1

    now = datetime(2026, 12, 25, 11, 12, 30)
    source = _Source(_day_records(DAY, time(9, 31), time(11, 12)))
    svc = _service(tmp_path, source, now=now)
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)
    svc.store.upsert_bars("600000", "1m", [_bar(DAY, 11, 10)])
    spy = _SpyLimiter()
    svc._limiter = spy

    # 直接走单票回填路径：run_once 会先按池规模重建限频器，替换会被覆盖
    result = svc._download_code("600000", "backfill")
    assert result["requests"] == 1
    assert len(source.calls) == 1
    assert spy.calls == len(source.calls)   # 补齐请求同样过全局限频


def test_today_fill_failure_is_retried_by_next_backfill(
        tmp_path, caplog):
    """补齐失败（源不可用）撤销记账并计为单票失败：次轮回填自动重试。"""
    caplog.set_level(logging.WARNING, logger=DLOGGER)
    now_box = {"now": datetime(2026, 12, 25, 11, 12, 30)}
    source = _Source(_day_records(DAY, time(9, 31), time(11, 12)),
                     fail_times=1)
    svc = _service(tmp_path, source, now=lambda: now_box["now"])
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)
    svc.store.upsert_bars("600000", "1m", [_bar(DAY, 11, 10)])

    first = svc.run_once()
    assert first["requests"] == 0
    assert first["failures"] == 1
    assert any("当日缺口补齐失败" in r.getMessage() for r in caplog.records)
    assert "09:31" not in _today_labels_in_store(svc.store, "600000", DAY)

    # 整轮零写入 + 有失败 → 当日「已回填」标记被撤销，下一轮仍是回填轮
    now_box["now"] = datetime(2026, 12, 25, 11, 13, 30)
    second = svc.run_once()
    assert second["mode"] == "backfill"
    assert second["requests"] == 1
    assert "09:31" in _today_labels_in_store(svc.store, "600000", DAY)


def test_afternoon_start_fills_morning_gap(tmp_path):
    """午后 13:30 启动、库里只有午后 29 根：早盘整段（含午休边界）要补齐。"""
    now = datetime(2026, 12, 25, 13, 30, 30)
    records = (_day_records(DAY, time(9, 31), time(11, 30))
               + _day_records(DAY, time(13, 1), time(13, 29)))
    source = _Source(records)
    svc = _service(tmp_path, source, now=now)
    _cover_history(tmp_path / "ledger.sqlite3", "600000", DAY)
    svc.store.upsert_bars(
        "600000", "1m",
        [_bar(DAY, 13, mm) for mm in range(1, 30)])

    summary = svc.run_once()
    assert summary["requests"] == 1
    labels = _today_labels_in_store(svc.store, "600000", DAY)
    assert len(labels) == 149                      # 120 早盘 + 29 午后
    assert "09:31" in labels and "11:30" in labels and "13:28" in labels
    # 午休（11:31–13:00）不产根，缺口口径不得按「连续分钟」误判
    assert "12:00" not in labels
