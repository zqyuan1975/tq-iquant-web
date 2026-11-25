# -*- coding: utf-8 -*-
"""分钟下载主站池：轮换、隔离、健康复测与状态承担量。

背景（2026-11-25）：6 个主站里 3 个不可用（超时/拒绝连接）被自动隔离后，
其余请求全部压到单一可用站，属可用性风险。本文件锁定：

- 多站按「成功承担量最少」轮换，不让单站长期硬扛；
- 业务失败即换站并隔离，同一请求内不重撞；
- 隔离中/长期未成功的站独立复测；复测失败不接真实流量，成功即回池；
- 状态快照给出每站可用性、承担量与占比。
"""
from datetime import date, datetime, time
from collections import Counter

from core.services.minute_download import protocol
from core.services.minute_download.downloader import (
    DownloadConfig, MinuteDownloadService,
)
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.store import MinuteStore

DAY = date(2026, 11, 20)


class _Mono:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


def _rec(day, hh, mm, close=10.0):
    return protocol.BarRecord(day=day, minute=time(hh, mm), open=close,
                              high=close, low=close, close=close,
                              amount=0.0, volume=10)


# --- 轮换 ---

def test_pick_rotates_by_least_served():
    clk = _Mono()
    pool = HostPool([("a", 1), ("b", 2), ("c", 3)], clock=clk)

    seen = []
    for _ in range(6):
        cand = pool.pick()
        seen.append(cand[0])
        pool.report_success(cand[0], cand[1], latency_ms=10.0)

    assert Counter(seen) == {"a": 2, "b": 2, "c": 2}


def test_pick_excludes_hosts_failed_in_same_request():
    clk = _Mono()
    pool = HostPool([("a", 1), ("b", 2)], clock=clk)
    pool.report_failure("a", 1, "timeout")

    assert pool.pick(exclude=[("a", 1)]) == ("b", 2)
    assert pool.pick(exclude=[("a", 1), ("b", 2)]) is None


# --- 隔离与复测回池 ---

def test_probe_failure_keeps_host_out_then_success_restores():
    clk = _Mono()
    pool = HostPool([("a", 1), ("b", 2)], failure_threshold=1,
                    isolation_seconds=60.0, clock=clk)
    pool.report_failure("a", 1, "timeout")
    assert ("a", 1) not in pool.available()
    assert pool.pick() == ("b", 2)

    # 隔离到期，但探活失败 → 仍不接真实流量（顺延隔离）
    clk.advance(61)
    assert pool.report_probe("a", 1, False, error="refused") is False
    assert pool.pick() == ("b", 2)
    snap = {row["host"]: row for row in pool.snapshot()}
    assert snap["a:1"]["available"] is False
    assert snap["a:1"]["probe_ok"] is False

    # 探活成功 → 立即解除隔离并回池（按承担量优先，尚未承担者先上）
    assert pool.report_probe("a", 1, True, latency_ms=30.0) is True
    assert ("a", 1) in pool.available()
    assert pool.pick() == ("a", 1)


def test_probe_targets_covers_isolated_cold_and_skips_healthy():
    clk = _Mono()
    pool = HostPool([("a", 1), ("b", 2), ("c", 3)], clock=clk)

    # 从未成功/从未探活：全部需要首测
    assert set(pool.probe_targets()) == {("a", 1), ("b", 2), ("c", 3)}

    pool.report_probe("a", 1, True, latency_ms=20.0)
    pool.report_success("a", 1, latency_ms=20.0)
    clk.advance(31)
    # a 刚成功且刚探活 → 不在复测清单；b/c 仍冷 → 继续测
    assert set(pool.probe_targets()) == {("b", 2), ("c", 3)}


# --- 状态承担量 ---

def test_snapshot_reports_share_and_summary():
    clk = _Mono()
    pool = HostPool([("a", 1), ("b", 2), ("c", 3)], clock=clk)
    for host in ("a", 1), ("a", 1), ("a", 1), ("b", 2), ("b", 2), ("c", 3):
        pool.report_success(host[0], host[1], latency_ms=10.0)

    rows = {row["host"]: row for row in pool.snapshot()}
    assert rows["a:1"]["requests"] == 3
    assert rows["a:1"]["share_pct"] == 50.0
    assert rows["b:2"]["share_pct"] == 33.3
    assert rows["c:3"]["share_pct"] == 16.7
    summary = pool.summary()
    assert summary["size"] == 3 and summary["available"] == 3
    assert summary["served_total"] == 6
    assert summary["top_host"] == "a:1"
    assert summary["top_share_pct"] == 50.0


# --- 服务级：探活先于真实请求、恢复自动回池 ---

def _service(tmp_path, pool, request_fn, probe_fn, now=None):
    return MinuteDownloadService(
        store=MinuteStore(tmp_path / "minute.sqlite3"),
        config=DownloadConfig(max_req_per_second=0, retry_times=0,
                              retry_backoff_seconds=0, connections=1),
        host_pool=pool,
        codes_provider=lambda: ["600000"],
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=request_fn,
        probe_fn=probe_fn,
        clock=(lambda: now) if now else None,
    )


def test_service_probes_failed_host_and_keeps_it_out_of_requests(tmp_path):
    seen = []

    def req(host, port, market, code, start, count):
        seen.append(host)
        return [_rec(DAY, 9, 31)]

    def probe(host, port):
        if host == "bad":
            raise OSError("connect timeout")
        return 5.0

    pool = HostPool([("bad", 1), ("good", 2)], failure_threshold=1,
                    isolation_seconds=600.0, clock=_Mono())
    svc = _service(tmp_path, pool, req, probe,
                   now=datetime(2026, 11, 20, 10, 10))
    summary = svc.run_once()

    assert summary["bars"] == 1
    assert seen == ["good"]          # 探活失败的站不接真实请求
    rows = {row["host"]: row for row in pool.snapshot()}
    assert rows["bad:1"]["probe_ok"] is False
    assert rows["good:2"]["probe_ok"] is True
    svc.stop(timeout=1)


def test_service_recovers_site_and_emits_event(tmp_path):
    events = []
    seen = []

    def req(host, port, market, code, start, count):
        seen.append(host)
        return [_rec(DAY, 9, 31)]

    state = {"bad_ok": False}

    def probe(host, port):
        if host == "bad" and not state["bad_ok"]:
            raise OSError("connect timeout")
        return 5.0

    clk = _Mono()
    pool = HostPool([("bad", 1), ("good", 2)], failure_threshold=1,
                    isolation_seconds=600.0, clock=clk)
    svc = _service(tmp_path, pool, req, probe,
                   now=datetime(2026, 11, 20, 10, 10))
    svc._emit_event = events.append       # 观察恢复事件，不接 risk 流
    svc.run_once()
    assert seen == ["good"]

    state["bad_ok"] = True                # 站点恢复
    clk.advance(31)                       # 越过探活间隔
    svc.run_once()

    assert "bad" in seen                  # 恢复站点回到轮换池并承担请求
    assert any(e.get("rule") == "host_recovered" for e in events)
    assert svc.status()["hosts_summary"]["available"] == 2
    svc.stop(timeout=1)
