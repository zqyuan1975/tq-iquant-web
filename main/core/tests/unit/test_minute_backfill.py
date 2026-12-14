# -*- coding: utf-8 -*-
"""分钟缺口闭环（P0-a/P0-b）与观测（P1/P2）单元测试。

覆盖：
- 停会话前的强制缺根扫描（12-11 停在 14:49 那类「收盘扫描没跑到」）；
- 标签级回补：只写缺失标签、补齐后删台账行并登记覆盖、部分补齐记 repaired_at；
- 按需补数：当日只补「已闭合且早于当前分钟」的标签，历史日整日可补；
- 日统计物化表（/health 用它低成本回答「今天几行」）；
- /health minute_data 段与本地 .lc1 文件新鲜度（只 stat）。

全部离线：不连主站、不读写 vipdoc、不碰真实业务库。
"""
import os
import threading
from datetime import date, datetime, timedelta

import pytest

from core.engine.live.minute_labels import canonical_labels
from core.services.minute_download import protocol
from core.services.minute_download.downloader import (
    DownloadConfig, MinuteDownloadService, planned_missing_days,
)
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.store import MinuteStore

DAY = date(2026, 11, 20)  # 周五


def _bar(hh, mm, close=10.0, volume=100, day=DAY):
    return {
        "stime": "%s%02d%02d00" % (day.strftime("%Y%m%d"), hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "amount": 1000.0,
    }


def _rec(day, hh, mm, close=10.0):
    return protocol.BarRecord(day=day, minute=_hhmm(hh, mm), open=close,
                              high=close, low=close, close=close,
                              amount=0.0, volume=10)


def _hhmm(hh, mm):
    from datetime import time as dt_time

    return dt_time(hh, mm)


def _canonical_records(day=DAY, limit=None):
    """该日全部标准 1m 标签（升序）的 BarRecord。"""
    out = []
    for moment in canonical_labels(day):
        out.append(_rec(day, moment.hour, moment.minute))
        if limit and len(out) >= limit:
            break
    return out


def _service(tmp_path, store, request_fn, codes=("600000",), now=None, **cfg):
    config = DownloadConfig(max_req_per_second=0, **cfg)
    return MinuteDownloadService(
        store=store,
        config=config,
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: list(codes),
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=request_fn,
        clock=(lambda: now) if now else None,
    )


def _mark_as_session(svc):
    """模拟「作为常驻会话线程启动过」：只有这种用法 stop() 才补扫缺根台账。"""
    thread = threading.Thread(target=lambda: None, daemon=True)
    thread.start()
    svc._thread = thread


# ---------------------------------------------------------------------------
# 停会话前的强制缺根扫描
# ---------------------------------------------------------------------------

def test_stop_scans_gaps_even_before_close(tmp_path):
    """会话在 14:50 被停：仍要落台账（否则尾部缺口永远不可见、不可补）。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, m) for m in range(31, 41)])
    now = datetime(2026, 11, 20, 14, 50)
    svc = _service(tmp_path, store, lambda *a: [], now=now)
    svc._codes = ["600000"]
    _mark_as_session(svc)

    svc.stop(timeout=0.1)

    rows = store.label_gaps(trade_date=DAY.isoformat())
    assert len(rows) == 1
    assert rows[0]["affects_judgment"] is True
    assert "15:00" in rows[0]["missing"]      # 收盘尾部确实进了台账
    assert "09:41" in rows[0]["missing"]      # 09:40 之后一直没写
    # 扫出的缺口进了下一轮回补队列（会话若仍在线可立即闭环）
    assert ("600000", DAY) in svc._pending_repairs


def test_one_shot_run_once_then_stop_does_not_scan(tmp_path):
    """缠论扩面式的一次性 run_once + stop：不写当日缺口行（避免盘中误报）。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: [],
                   codes=("600000",), now=datetime(2026, 11, 20, 14, 50))

    svc.run_once()
    svc.stop(timeout=0.1)

    assert store.label_gaps(trade_date=DAY.isoformat()) == []
    assert not svc._pending_repairs


def test_stop_scan_is_idempotent(tmp_path):
    """同一交易日只扫一次：收尾扫描不重复落行/重复排队。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    now = datetime(2026, 11, 20, 14, 50)
    svc = _service(tmp_path, store, lambda *a: [], now=now)
    svc._codes = ["600000"]
    _mark_as_session(svc)
    svc.stop(timeout=0.1)
    first = store.label_gaps(trade_date=DAY.isoformat())
    svc.stop(timeout=0.1)
    assert store.label_gaps(trade_date=DAY.isoformat()) == first
    assert len(svc._pending_repairs) == 1


# ---------------------------------------------------------------------------
# 标签级回补
# ---------------------------------------------------------------------------

def test_label_repair_fills_only_missing_and_clears_ledger(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    now = datetime(2026, 11, 20, 16, 0)

    def req(host, port, market, code, start, count):
        assert start == 0
        return _canonical_records()

    svc = _service(tmp_path, store, req, now=now)
    rows, flagged = svc.scan_label_gaps(DAY, ["600000"])
    assert flagged and store.upsert_label_gaps(rows) == 1

    result = svc._backfill_day_labels("600000", DAY)

    assert result["repaired"] == 239           # 只补缺失的 239 根
    assert store.count("600000") == 240
    # 补齐后台账行被删（不留噪声），且覆盖已登记
    assert store.label_gaps(trade_date=DAY.isoformat()) == []
    assert planned_missing_days(
        "600000", DAY, DAY, db_path=tmp_path / "ledger.sqlite3") == []


def test_label_repair_partial_keeps_row_with_repaired_at(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    now = datetime(2026, 11, 20, 16, 0)

    def req(host, port, market, code, start, count):
        return _canonical_records(limit=10)     # 上游只到 09:40

    svc = _service(tmp_path, store, req, now=now)
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)

    result = svc._backfill_day_labels("600000", DAY)

    assert result["repaired"] == 9
    rows = store.label_gaps(trade_date=DAY.isoformat(), code="600000")
    assert len(rows) == 1                      # 仍不完整 → 行保留
    assert rows[0]["detail"]["repaired_at"]    # 但记下了「补过」的时刻
    assert rows[0]["missing"][0] == "09:41"
    # 部分补齐不得登记整日覆盖（否则整日回填会误以为该日已齐）
    assert planned_missing_days(
        "600000", DAY, DAY, db_path=tmp_path / "ledger.sqlite3") == [DAY]


def test_label_repair_skips_when_upstream_has_no_day(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 16, 0))
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)

    result = svc._backfill_day_labels("600000", DAY)

    assert result["repaired"] == 0 and result["found"] is False
    assert store.count("600000") == 1
    # 拉不到数据不改库、不改台账（上游真的没有，不能当成已补）
    assert len(store.label_gaps(trade_date=DAY.isoformat())) == 1


def test_planned_missing_labels_respects_cutoff_and_lunch_bridge(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    # 只有 11:29/13:00（13:00 承载 11:29–11:30）：11:30 不算真缺
    store.upsert_bars("600000", "1m",
                      [_bar(11, 29), _bar(13, 0), _bar(13, 1), _bar(10, 0)])
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 30))

    missing = svc.planned_missing_labels("600000", DAY, up_to=datetime(2026, 11, 20, 10, 1))
    assert "10:00" not in missing             # 10:00 不早于 10:01
    assert "09:32" in missing
    assert "11:30" not in svc.planned_missing_labels("600000", DAY)


def test_planned_missing_labels_empty_day_only_when_allowed(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 30))
    assert svc.planned_missing_labels("600000", DAY) == []
    assert len(svc.planned_missing_labels(
        "600000", DAY, include_empty_day=True)) == 240


# ---------------------------------------------------------------------------
# 按需补数
# ---------------------------------------------------------------------------

def test_backfill_on_demand_today_only_fills_closed_labels(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    now = datetime(2026, 11, 20, 10, 3, 20)

    def req(host, port, market, code, start, count):
        return _canonical_records()             # 上游其实有全天数据

    svc = _service(tmp_path, store, req, now=now)
    cutoff = now.replace(second=0, microsecond=0)
    result = svc.backfill_on_demand(["600000"], [DAY], up_to=cutoff)

    # 只补「早于 10:03」的标签：09:32..10:02 共 31 根，10:03 及以后不动
    assert result["repaired"] == 31
    assert store.count("600000") == 32
    assert store.latest_bar_time("600000") == "2026-11-20 10:02"
    assert result["still_missing"] == 0


def test_backfill_on_demand_historical_day_is_full_day(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    now = datetime(2026, 11, 23, 10, 0)         # 周一补上周五

    def req(host, port, market, code, start, count):
        return _canonical_records()

    svc = _service(tmp_path, store, req, now=now)
    result = svc.backfill_on_demand(["600000"], [DAY])

    assert result["repaired"] == 240
    assert result["still_missing"] == 0
    assert store.label_gaps(trade_date=DAY.isoformat()) == []


def test_backfill_on_demand_skips_future_and_before_first_label(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    calls = []

    def req(host, port, market, code, start, count):
        calls.append(code)
        return _canonical_records()

    svc = _service(tmp_path, store, req, now=datetime(2026, 11, 20, 9, 20))
    # 当日还没有任何已闭合标签 → 不发请求
    result = svc.backfill_on_demand(["600000"], [DAY])
    assert calls == [] and result["repaired"] == 0
    # 未来日期直接忽略（不请求、不写库）
    result = svc.backfill_on_demand(["600000"], [date(2026, 11, 23)])
    assert result["codes"] == 1 and result["days"] == []
    assert calls == []


def test_throttle_for_live_caps_connections_and_rate(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 0),
                   adaptive_enabled=True)
    svc.throttle_for_live(connections=1, rps=2.0)
    status = svc.status()
    assert status["config"]["connections"] == 1
    assert status["config"]["max_req_per_second"] == 2.0
    assert status["utilization"]["explicit_override"] is True


# ---------------------------------------------------------------------------
# 日统计物化表（/health 用）
# ---------------------------------------------------------------------------

def test_day_stats_tracks_rows_and_codes(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31), _bar(9, 32)])
    store.upsert_bars("000001", "1m", [_bar(9, 31)])
    stats = store.day_stats(DAY.isoformat())
    assert stats["bars"] == 3 and stats["codes"] == 2

    store.upsert_bars("600000", "1m", [_bar(9, 31, close=10.5)])   # 幂等
    assert store.day_stats(DAY.isoformat())["bars"] == 3
    assert store.latest_stats_day()["trade_date"] == DAY.isoformat()


def test_day_stats_empty_when_no_data(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    stats = store.day_stats("2026-11-20")
    assert stats == {"trade_date": "2026-11-20", "bars": 0, "codes": 0,
                     "updated_at": None}
    assert store.latest_stats_day() is None


def test_day_stats_bootstrap_backfills_existing_rows(tmp_path):
    """升级到 schema 3：老库（无日统计表）首次打开按票×日聚合一次。"""
    import sqlite3

    path = tmp_path / "minute.sqlite3"
    store = MinuteStore(path)
    store.upsert_bars("600000", "1m", [_bar(9, 31), _bar(9, 32)])
    store.upsert_bars("600000", "1m", [_bar(9, 31, day=date(2026, 11, 19))])
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM minute_day_stats")
    conn.execute("DELETE FROM minute_meta WHERE k='day_stats_bootstrapped'")
    conn.commit()
    conn.close()

    fresh = MinuteStore(path)
    fresh.ensure_schema()

    assert fresh.day_stats(DAY.isoformat())["bars"] == 2
    assert fresh.latest_stats_day()["trade_date"] == DAY.isoformat()
    # 二次打开不再重复聚合（标记已写）
    again = MinuteStore(path)
    again.ensure_schema()
    assert again.day_stats(DAY.isoformat())["bars"] == 2


# ---------------------------------------------------------------------------
# /health minute_data 段
# ---------------------------------------------------------------------------

def test_health_snapshot_flags_empty_today(tmp_path, monkeypatch):
    from core.services.minute_download import observability

    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31, day=date(2026, 11, 20))])
    monkeypatch.setattr(
        observability, "_section",
        lambda: {"enabled": True, "store_path": str(store.path)})
    monkeypatch.setattr(observability, "_downloader_summary", lambda: {
        "sessions": 0, "running": 0, "codes": 0, "last_round_at": None,
        "last_round_age_seconds": None, "thread_errors": [],
        "pending_repairs": 0,
    })

    snap = observability.health_snapshot(
        now=datetime(2026, 11, 23, 10, 0), use_cache=False)

    assert snap["ok"] is True and snap["enabled"] is True
    assert snap["today"]["bars"] == 0 and snap["today"]["is_trading_day"] is True
    assert snap["last_day"]["trade_date"] == "2026-11-20"
    assert "today_no_bars" in snap["warnings"]
    assert "no_running_downloader" in snap["warnings"]


def test_health_snapshot_reports_gap_ledger(tmp_path, monkeypatch):
    from core.services.minute_download import observability

    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 0))
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)
    monkeypatch.setattr(
        observability, "_section",
        lambda: {"enabled": True, "store_path": str(store.path)})
    monkeypatch.setattr(observability, "_downloader_summary", lambda: {
        "sessions": 1, "running": 1, "codes": 1, "last_round_at": None,
        "last_round_age_seconds": 0, "thread_errors": [], "pending_repairs": 0,
    })

    snap = observability.health_snapshot(
        now=datetime(2026, 11, 20, 10, 30), use_cache=False)

    assert snap["gaps"]["latest_trade_date"] == DAY.isoformat()
    assert snap["gaps"]["today"]["affects_judgment"] == 1
    assert snap["gaps"]["today"]["sample"][0]["code"] == "600000"
    assert "gap_ledger_stale" not in snap["warnings"]


def test_session_gap_status_falls_back_to_latest_day(tmp_path, monkeypatch):
    from core.services.minute_download import observability

    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 0))
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)
    monkeypatch.setattr(
        observability, "_section",
        lambda: {"enabled": True, "store_path": str(store.path)})

    status = observability.session_gap_status(
        ["600000"], now=datetime(2026, 11, 23, 10, 0))
    assert status["trade_date"] == DAY.isoformat()
    assert status["fallback"] is True and status["affects_judgment"] == 1

    # 池内没有这只票 → 不展示（避免把别人的缺口算到本会话头上）
    empty = observability.session_gap_status(
        ["000001"], now=datetime(2026, 11, 23, 10, 0))
    assert empty["rows"] == 0


# ---------------------------------------------------------------------------
# 本地 .lc1 新鲜度（只 stat）
# ---------------------------------------------------------------------------

def test_local_minute_file_status_detects_stale(tmp_path):
    from core.engine.live.native_minute import local_minute_file_status

    root = tmp_path / "tdx"
    folder = root / "vipdoc" / "sh" / "minline"
    folder.mkdir(parents=True)
    target = folder / "sh600000.lc1"
    target.write_bytes(b"lc1")
    stamp = datetime(2026, 11, 10, 15, 0).timestamp()
    os.utime(target, (stamp, stamp))

    out = local_minute_file_status(
        ["600000"], tdx_root=str(root), now=datetime(2026, 11, 20, 10, 0))

    assert out["enabled"] is True and out["checked"] == 1
    assert out["newest_code"] == "600000"
    assert out["age_days"] == 10 and out["stale"] is True
    assert out["newest_at"].startswith("2026-11-10")


def test_local_minute_file_status_without_codes_does_not_stat(tmp_path):
    from core.engine.live.native_minute import local_minute_file_status

    root = tmp_path / "tdx"
    (root / "vipdoc" / "sh" / "minline").mkdir(parents=True)
    out = local_minute_file_status([], tdx_root=str(root),
                                   now=datetime(2026, 11, 20, 10, 0))
    assert out["checked"] == 0 and out["reason"] == "no_codes"


def test_local_minute_file_status_missing_dir(tmp_path):
    from core.engine.live.native_minute import local_minute_file_status

    out = local_minute_file_status(
        ["600000"], tdx_root=str(tmp_path / "nope"),
        now=datetime(2026, 11, 20, 10, 0))
    assert out["checked"] == 0 and out["newest_at"] is None


# ---------------------------------------------------------------------------
# 台账删改（回补闭环的存储原语）
# ---------------------------------------------------------------------------
def test_delete_and_mark_gap_rows(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    svc = _service(tmp_path, store, lambda *a: [], now=datetime(2026, 11, 20, 10, 0))
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)

    assert store.mark_label_gap_repaired(
        DAY.isoformat(), "600000", source="tdx7709", period="1m",
        labels=["09:32"], at="2026-11-20 16:00:00") is True
    row = store.label_gaps(trade_date=DAY.isoformat())[0]
    assert row["detail"]["repaired_at"] == "2026-11-20 16:00:00"
    assert row["detail"]["repaired_labels"] == ["09:32"]

    assert store.delete_label_gaps(
        DAY.isoformat(), code="600000", source="tdx7709",
        period="1m") == 1
    assert store.label_gaps(trade_date=DAY.isoformat()) == []


# ---------------------------------------------------------------------------
# POST /api/live/minute/backfill 的 service 层（参数校验 + 让行接线）
# ---------------------------------------------------------------------------

def test_backfill_rejects_bad_input(monkeypatch):
    from core.services import live_service as svc_mod

    monkeypatch.setattr(svc_mod, "minute_download_section",
                        lambda: {"enabled": False})
    ok_flag, err = svc_mod.backfill_minute_data(None, {})
    assert ok_flag is False and err[0] == 400 and "已关闭" in err[1]

    monkeypatch.setattr(svc_mod, "minute_download_section",
                        lambda: {"enabled": True})
    ok_flag, err = svc_mod.backfill_minute_data(
        None, {"date": "2099-01-05", "codes": ["600000"]})
    assert ok_flag is False and err[0] == 400 and "未来" in err[1]

    # 2026-12-13 是周日：没有分钟数据可补
    ok_flag, err = svc_mod.backfill_minute_data(
        None, {"date": "2026-12-13", "codes": ["600000"]})
    assert ok_flag is False and err[0] == 400 and "不是交易日" in err[1]

    ok_flag, err = svc_mod.backfill_minute_data(
        None, {"date": "2026-12-11", "codes": ["abc"]})
    assert ok_flag is False and err[0] == 400 and "未解析到标的" in err[1]


def test_backfill_throttles_when_live_downloader_running(monkeypatch):
    """有实盘下载器在跑：手动补数必须收敛成低速率（P2 让行语义）。"""
    from core.services import live_service as svc_mod
    from core.services import minute_download as pkg

    captured = {}

    class _FakeService:
        def __init__(self):
            self.throttled = False

        def throttle_for_live(self, *args, **kwargs):
            self.throttled = True

        def backfill_on_demand(self, codes, days, up_to=None):
            captured["codes"] = list(codes)
            captured["days"] = list(days)
            captured["up_to"] = up_to
            return {"codes": len(codes), "days": [d.isoformat() for d in days],
                    "requests": 3, "bars": 4, "repaired": 4,
                    "still_missing": 0, "failures": 0, "results": []}

    fake = _FakeService()
    monkeypatch.setattr(svc_mod, "minute_download_section",
                        lambda: {"enabled": True})
    monkeypatch.setattr(pkg, "is_enabled", lambda section: True)
    monkeypatch.setattr(pkg, "build_service", lambda **kwargs: fake)
    monkeypatch.setitem(svc_mod.MINUTE_DOWNLOADERS, 42,
                        type("_D", (), {"running": True})())

    ok_flag, result = svc_mod.backfill_minute_data(
        None, {"date": "2026-12-11", "codes": ["600000", "sh000001"]})

    assert ok_flag is True
    assert captured["codes"] == ["600000", "000001"]
    assert captured["days"] == [date(2026, 12, 11)]
    assert captured["up_to"] is None          # 历史日整日可补
    assert fake.throttled is True
    assert result["throttled"] is True and result["date"] == "2026-12-11"
    assert result["source"] == "codes"


# ---------------------------------------------------------------------------
# 默认池的「目标日」解析（2026-12-14）：补历史日不能补成「最近会话」的池
# ---------------------------------------------------------------------------

def _mk_session(db, sid, name, started, stopped=None, status="stopped"):
    from core.models import LiveSession
    row = LiveSession(id=sid, name=name, mode="simulation", status=status,
                      created_at=started, started_at=started,
                      stopped_at=stopped, updated_at=stopped or started)
    db.add(row)
    db.commit()
    return row


def _mk_link(db, sid, pid):
    from core.models import LiveSessionPortfolio
    db.add(LiveSessionPortfolio(session_id=sid, portfolio_strategy_id=pid))
    db.commit()


def test_backfill_default_pool_uses_session_active_on_target_day(
        db_session, monkeypatch):
    """补 12-11 时用 12-11 当天的会话池，而不是 id 最大的「今天」会话。"""
    from core.services import live_service as svc_mod

    _mk_session(db_session, 1, "12-11 会话", datetime(2026, 12, 10, 9, 0),
                datetime(2026, 12, 12, 15, 5))
    _mk_session(db_session, 2, "今天会话", datetime(2026, 12, 14, 9, 0))
    _mk_link(db_session, 1, 101)
    _mk_link(db_session, 2, 202)
    monkeypatch.setattr(svc_mod, "ENGINES", {})
    monkeypatch.setattr(svc_mod, "resolve_stock_codes",
                        lambda db, pid: {101: ["600111"], 202: ["600222"]}[pid])

    codes, source, meta = svc_mod._resolve_minute_backfill_codes(
        db_session, {}, date(2026, 12, 11), date(2026, 12, 14))

    assert codes == ["600111"]
    assert source == "session_day:1"
    assert meta["fallback"] is False and meta["session_id"] == 1
    assert meta["session_name"] == "12-11 会话"


def test_backfill_default_pool_falls_back_to_latest_with_flag(
        db_session, monkeypatch):
    """目标日没有任何会话 → 退回最近会话，但必须显式标记 fallback。"""
    from core.services import live_service as svc_mod

    _mk_session(db_session, 3, "今天会话", datetime(2026, 12, 14, 9, 0))
    _mk_link(db_session, 3, 303)
    monkeypatch.setattr(svc_mod, "ENGINES", {})
    monkeypatch.setattr(svc_mod, "resolve_stock_codes",
                        lambda db, pid: ["600333"])

    codes, source, meta = svc_mod._resolve_minute_backfill_codes(
        db_session, {}, date(2026, 12, 11), date(2026, 12, 14))

    assert codes == ["600333"]
    assert source == "session_latest:3"
    assert meta["fallback"] is True


def test_backfill_default_pool_prefers_running_session_for_today(
        db_session, monkeypatch):
    """目标日=今天：运行中会话优先（补的是正在跑的池）。"""
    from core.services import live_service as svc_mod

    _mk_session(db_session, 5, "昨日会话", datetime(2026, 12, 13, 9, 0),
                datetime(2026, 12, 13, 15, 5))
    _mk_session(db_session, 6, "运行中", datetime(2026, 12, 14, 9, 0),
                None, status="running")
    _mk_link(db_session, 5, 505)
    _mk_link(db_session, 6, 606)
    monkeypatch.setattr(svc_mod, "ENGINES", {6: object()})
    monkeypatch.setattr(svc_mod, "resolve_stock_codes",
                        lambda db, pid: {505: ["600555"], 606: ["600666"]}[pid])

    codes, source, meta = svc_mod._resolve_minute_backfill_codes(
        db_session, {}, date(2026, 12, 14), date(2026, 12, 14))

    assert codes == ["600666"]
    assert source == "session_running:6"
    assert meta["fallback"] is False


def test_backfill_result_reports_pool_and_fallback_hint(db_session, monkeypatch):
    """接口返回必须披露实际用的池；退回最近会话时带 hint，避免「以为修完了」。"""
    from core.services import live_service as svc_mod
    from core.services import minute_download as pkg

    _mk_session(db_session, 4, "今天会话", datetime(2026, 12, 14, 9, 0))
    _mk_link(db_session, 4, 404)

    class _Svc:
        def throttle_for_live(self, *args, **kwargs):
            pass

        def backfill_on_demand(self, codes, days, up_to=None):
            return {"codes": len(codes), "days": [d.isoformat() for d in days],
                    "requests": 1, "bars": 2, "repaired": 2,
                    "still_missing": 0, "failures": 0, "results": []}

    monkeypatch.setattr(svc_mod, "ENGINES", {})
    monkeypatch.setattr(svc_mod, "minute_download_section",
                        lambda: {"enabled": True})
    monkeypatch.setattr(pkg, "is_enabled", lambda section: True)
    monkeypatch.setattr(pkg, "build_service", lambda **kwargs: _Svc())
    monkeypatch.setattr(svc_mod, "resolve_stock_codes",
                        lambda db, pid: ["600444"])

    ok_flag, result = svc_mod.backfill_minute_data(
        db_session, {"date": "2026-12-11"})

    assert ok_flag is True
    assert result["pool"]["session_id"] == 4
    assert result["pool"]["fallback"] is True
    assert result["pool"]["pool_size"] == 1 and result["pool"]["used"] == 1
    assert "退回最近会话" in result["hint"]
