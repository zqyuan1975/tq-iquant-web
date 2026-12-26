# -*- coding: utf-8 -*-
"""P0/P1/P3：通达信链路自愈（返回值判据 / PID 精确匹配 / 守护线程状态机）。

覆盖的既有缺陷（2026-12-14 审计）：
- 旧探活只 ``except Exception``，而 tqcenter 断连时返回 None/空而不抛 → 永久
  「看起来已连接」，前端表现为「通达信未登录」，只能重启平台；
- ``_find_tdx_pid`` 用 tasklist 取第一个 tdxw.exe，本机多套通达信时可能连错实例；
- PID 为 None 时检测直接 return，重启检测永久失明；
- 无后台守护：早盘 08:45–09:15 没有 TQ 调用就没人探活。
"""
import threading
import time
from datetime import datetime

import pytest

from core.tq import link_watchdog
from core.tq import utils
from core.tq.utils import TDXConnectionError, get_tdx_lock


class FakeTQ:
    """tqcenter 替身：按队列返回探活结果（None/空列表都算断连）。"""

    def __init__(self, replies=None):
        self.replies = list(replies) if replies is not None else [["600000.SH"]]
        self.calls = []
        self.closed = False
        self.initialized = 0

    def get_stock_list(self, market=0):
        self.calls.append(market)
        if not self.replies:
            return None
        return self.replies.pop(0)

    def initialize(self, path):
        self.initialized += 1

    def close(self):
        self.closed = True


def _install(monkeypatch, fake, *, initialized=True):
    monkeypatch.setattr(utils, "_tq", fake, raising=False)
    monkeypatch.setattr(utils, "_tq_initialized", initialized, raising=False)


def _conf(**overrides):
    """按真实解析口径构造生效配置（窗口转分钟、阈值夹紧）。"""
    conf = link_watchdog.settings({"tq_link": {}})
    conf.update(overrides)
    return conf


# ---------------------------------------------------------------- 返回值判据
@pytest.mark.parametrize("raw, ok", [
    (None, False),
    ([], False),
    (["600000.SH"], True),
    ([{"Code": "000001.SZ"}], True),
    ([{}], False),
    ([{"Code": ""}], False),
    ("600000.SH", False),
    ([123], True),
])
def test_probe_value_ok(raw, ok):
    assert utils._probe_value_ok(raw)[0] is ok


def test_probe_link_treats_none_return_as_disconnect(monkeypatch):
    """tqcenter 断连时返回 None 而不抛异常——必须判失效（旧实现的主因）。"""
    fake = FakeTQ([None, None])
    _install(monkeypatch, fake)
    result = utils.probe_link()
    assert result["ok"] is False and result["skipped"] is False
    assert "None" in result["reason"]
    assert fake.calls == [0, "5"]          # 两个市场都试过才下结论


def test_probe_link_treats_empty_list_as_disconnect(monkeypatch):
    _install(monkeypatch, FakeTQ([[], []]))
    result = utils.probe_link()
    assert result["ok"] is False and result["skipped"] is False
    assert "空列表" in result["reason"]


def test_probe_link_ok_on_valid_return(monkeypatch):
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    assert utils.probe_link()["ok"] is True
    assert fake.calls == [0]


def test_probe_link_busy_channel_is_skipped(monkeypatch):
    """通道被占（长任务持闸）时是「无法判定」，绝不能当成断线。"""
    _install(monkeypatch, FakeTQ([["600000.SH"]]))
    started, release = threading.Event(), threading.Event()

    def holder():
        with get_tdx_lock(timeout=2):
            started.set()
            release.wait(3)

    thread = threading.Thread(target=holder)
    thread.start()
    assert started.wait(2)
    try:
        result = utils.probe_link(timeout=0.05)
    finally:
        release.set()
        thread.join(3)
    assert result["skipped"] is True and result["ok"] is False


def test_probe_link_reuses_gate_held_by_caller(monkeypatch):
    """data.py 在池查询里持闸后仍会 get_tq()→探活：不得因不可重入而抛。"""
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    with get_tdx_lock(timeout=1):
        result = utils.probe_link()
    assert result["ok"] is True
    assert fake.calls == [0]


# ---------------------------------------------------------------- PID 精确匹配
def test_find_pid_prefers_configured_path(monkeypatch):
    monkeypatch.setattr(utils, "_list_tdx_processes", lambda: [
        (100, r"D:\iTendx\tdxw.exe"),
        (200, r"D:\zd_zyb\tdxw.exe"),
    ])
    monkeypatch.setattr(utils, "_tdx_path", lambda: r"d:\ZD_ZYB")
    assert utils._find_tdx_pid() == 200


def test_find_pid_single_instance_outside_config(monkeypatch):
    monkeypatch.setattr(utils, "_list_tdx_processes",
                        lambda: [(300, r"C:\专业版\tdxw.exe")])
    monkeypatch.setattr(utils, "_tdx_path", lambda: r"D:\zd_zyb")
    assert utils._find_tdx_pid() == 300


def test_find_pid_ambiguous_instances_returns_none(monkeypatch):
    monkeypatch.setattr(utils, "_list_tdx_processes", lambda: [
        (1, r"C:\a\tdxw.exe"), (2, r"C:\b\tdxw.exe")])
    monkeypatch.setattr(utils, "_tdx_path", lambda: r"D:\zd_zyb")
    assert utils._find_tdx_pid() is None


def test_find_pid_unknown_path_falls_back_to_only_instance(monkeypatch):
    monkeypatch.setattr(utils, "_list_tdx_processes", lambda: [(9, "")])
    monkeypatch.setattr(utils, "_tdx_path", lambda: r"D:\zd_zyb")
    assert utils._find_tdx_pid() == 9


# ---------------------------------------------------------------- 热路径检测
def _hot_path(monkeypatch, **overrides):
    """把 _check_tdx_restarted 的输入全部固定（不读墙钟、不查真实进程）。"""
    monkeypatch.setattr(utils, "_pid_check_at", 0.0)
    monkeypatch.setattr(utils, "_probe_fail_streak", 0)
    monkeypatch.setattr(utils, "_link_settings_cache",
                        {"probe_fail_threshold": 2, "tdx_path": ""})
    for key, value in overrides.items():
        monkeypatch.setattr(utils, key, value)


def test_two_probe_failures_invalidate_link(monkeypatch):
    fake = FakeTQ([None, None, None, None])
    _install(monkeypatch, fake)
    _hot_path(monkeypatch, _tdx_pid=4242, _pid_alive=lambda pid: True,
              _find_tdx_pid=lambda: 4242)

    utils._check_tdx_restarted()
    assert utils._probe_fail_streak == 1
    assert utils._tq_initialized is True          # 单次失败不判断开

    monkeypatch.setattr(utils, "_pid_check_at", 0.0)
    utils._check_tdx_restarted()
    assert utils._tq is None and utils._tq_initialized is False
    assert utils.link_state()["state"] == utils.LINK_RECONNECTING
    assert fake.closed is True                    # 已失效单例，下次 get_tq 重连


def test_pid_change_triggers_reconnect(monkeypatch):
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    _hot_path(monkeypatch, _tdx_pid=111, _pid_alive=lambda pid: False,
              _find_tdx_pid=lambda: 222)

    utils._check_tdx_restarted()
    assert utils._tdx_pid == 222
    assert utils._tq is None and utils._tq_initialized is False
    assert "重启" in utils.link_state()["last_error"]


def test_unknown_pid_still_probes(monkeypatch):
    """PID 未知（多年实例同名）不再让检测永久失明：仍按返回值探活。"""
    fake = FakeTQ([None, None])
    _install(monkeypatch, fake)
    _hot_path(monkeypatch, _tdx_pid=None)
    utils._check_tdx_restarted()
    assert utils._probe_fail_streak == 1


# ---------------------------------------------------------------- 重连/就绪
def test_reconnect_link_bumps_generation(monkeypatch):
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    monkeypatch.setattr(utils, "_real_channel_disabled", lambda: False)
    monkeypatch.setattr(utils, "inject_tqcenter_path", lambda path: True)
    monkeypatch.setattr(utils, "_import_tq", lambda: fake)
    monkeypatch.setattr(utils, "_find_tdx_pid", lambda: 777)
    monkeypatch.setattr(utils, "_pid_check_at", 0.0)
    before = utils.link_generation()

    ok, error = utils.reconnect_link("测试重连")

    assert (ok, error) == (True, "")
    assert utils.link_generation() == before + 1
    state = utils.link_state()
    assert state["state"] == utils.LINK_CONNECTED
    assert state["pid"] == 777
    assert fake.initialized >= 1


def test_invalidate_link_marks_reconnecting_before_close_finishes(monkeypatch):
    """close() 在通达信重启期间可能阻塞很久：状态必须先置 reconnecting，
    否则 /health 与前端徽标会继续显示「在线」（2026-12-15 实证约 10 分钟）。"""
    close_started, release_close = threading.Event(), threading.Event()

    class SlowCloseTQ(FakeTQ):
        def close(self):
            close_started.set()
            release_close.wait(5)
            super().close()

    fake = SlowCloseTQ()
    _install(monkeypatch, fake)
    utils._set_link_state(utils.LINK_CONNECTED, "")
    result = {}
    worker = threading.Thread(
        target=lambda: result.setdefault("closed", utils.invalidate_link("进程重启")))
    worker.start()
    assert close_started.wait(2)
    try:
        assert utils.link_state()["state"] == utils.LINK_RECONNECTING
    finally:
        release_close.set()
        worker.join(3)
    assert result.get("closed") is True
    assert utils._tq is None and fake.closed is True


def test_reconnect_link_gate_busy_reports_not_recovered(monkeypatch):
    """等闸超时未 close 时不得假报已恢复（旧实现继续 probe→skipped→mark_ok）。"""
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    started, release = threading.Event(), threading.Event()

    def holder():
        with get_tdx_lock(timeout=2):
            started.set()
            release.wait(3)

    thread = threading.Thread(target=holder)
    thread.start()
    assert started.wait(2)
    try:
        monkeypatch.setattr(utils, "_INVALIDATE_LOCK_TIMEOUT", 0.05)
        ok, error = utils.reconnect_link("进程重启")
    finally:
        release.set()
        thread.join(3)
    assert ok is False and "占用" in error
    assert utils.link_state()["state"] == utils.LINK_RECONNECTING
    assert fake.closed is False
    assert utils._tq is fake and utils._tq_initialized is True


def test_ensure_tdx_ready_raises_clear_error(monkeypatch):
    """下单前离线：给明确文案（含原因与处置），而不是裸 -1。"""
    _install(monkeypatch, FakeTQ())
    monkeypatch.setattr(utils, "probe_link", lambda timeout=None: {
        "ok": False, "skipped": False,
        "reason": "探活返回 None（客户端未登录或 DLL 句柄已失效）"})

    def boom():
        raise TDXConnectionError("连接通达信失败，请确认通达信已启动并登录")

    monkeypatch.setattr(utils, "get_tq", boom)
    with pytest.raises(TDXConnectionError) as exc:
        utils.ensure_tdx_ready()
    assert "通达信交易链路不可用" in str(exc.value)
    assert "登录资金账号" in str(exc.value)


def test_ensure_tdx_ready_passes_when_probe_ok(monkeypatch):
    _install(monkeypatch, FakeTQ([["600000.SH"]]))
    utils.ensure_tdx_ready()          # 不抛即通过


# ---------------------------------------------------------------- 守护线程
def test_watchdog_idle_skips_probe(monkeypatch):
    dog = link_watchdog.TdxLinkWatchdog()
    conf = _conf()
    monkeypatch.setattr(link_watchdog, "settings",
                        lambda cfg=None, force_reload=False: dict(conf))
    monkeypatch.setattr(link_watchdog.tq_utils, "link_state",
                        lambda: {"state": utils.LINK_IDLE})
    monkeypatch.setattr(link_watchdog.tq_utils, "probe_link",
                        lambda timeout=None: pytest.fail("idle 状态不应探活"))
    assert dog.run_once() == "idle"


def test_watchdog_skips_busy_channel(monkeypatch):
    dog = link_watchdog.TdxLinkWatchdog()
    conf = _conf()
    monkeypatch.setattr(link_watchdog, "settings",
                        lambda cfg=None, force_reload=False: dict(conf))
    monkeypatch.setattr(link_watchdog.tq_utils, "link_state",
                        lambda: {"state": utils.LINK_CONNECTED})
    monkeypatch.setattr(link_watchdog.tq_utils, "probe_link",
                        lambda timeout=None: {"ok": False, "skipped": True,
                                              "reason": "通道忙"})
    monkeypatch.setattr(link_watchdog.tq_utils, "note_probe_failure",
                        lambda reason: pytest.fail("通道忙不应计失败"))
    assert dog.run_once() == "skipped"


def test_watchdog_offline_then_recovered(monkeypatch):
    dog = link_watchdog.TdxLinkWatchdog()
    events = []
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    monkeypatch.setattr(link_watchdog.tq_utils, "link_state",
                        lambda: {"state": utils.LINK_CONNECTED})
    monkeypatch.setattr(link_watchdog.tq_utils, "probe_link",
                        lambda timeout=None: {"ok": False, "skipped": False,
                                              "reason": "探活返回 None"})
    monkeypatch.setattr(link_watchdog.tq_utils, "note_probe_failure",
                        lambda reason: 2)
    monkeypatch.setattr(link_watchdog.tq_utils, "mark_link_ok", lambda: None)
    monkeypatch.setattr(link_watchdog.tq_utils, "reconnect_link",
                        lambda reason="": (False, "连接失败"))
    monkeypatch.setattr(dog, "_record_event",
                        lambda action, message: events.append(action))

    assert dog.run_once() == utils.LINK_OFFLINE
    assert dog._backoff == link_watchdog.DEFAULT_SETTINGS["reconnect_backoff_seconds"]
    assert dog.next_sleep_seconds() == max(
        dog._backoff, link_watchdog.DEFAULT_SETTINGS["watchdog_interval_seconds"])

    monkeypatch.setattr(link_watchdog.tq_utils, "reconnect_link",
                        lambda reason="": (True, ""))
    assert dog.run_once() == utils.LINK_CONNECTED
    assert dog._backoff == 0
    # 断线 → offline（trigger）→ 再探活失败进 reconnecting（trigger）→ 恢复（recover）
    assert events == ["trigger", "trigger", "recover"]


def test_watchdog_backoff_grows_and_caps(monkeypatch):
    dog = link_watchdog.TdxLinkWatchdog()
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    for expected in (5.0, 10.0, 20.0, 40.0, 60.0, 60.0):
        dog._grow_backoff(link_watchdog.settings())
        assert dog._backoff == expected


def test_watchdog_settings_parses_and_clamps():
    conf = link_watchdog.settings({"tq_link": {
        "watchdog_interval_seconds": "oops",
        "probe_fail_threshold": 0,
        "premarket_window": ["09:00", "09:30"],
        "reconnect_backoff_seconds": 30,
        "reconnect_backoff_max_seconds": 10,
    }})
    assert conf["watchdog_interval_seconds"] == 15.0
    assert conf["probe_fail_threshold"] == 1
    assert conf["premarket_window"] == [540, 570]
    assert conf["reconnect_backoff_max_seconds"] == 30.0


def test_interval_uses_premarket_window(monkeypatch):
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    assert link_watchdog.current_interval(datetime(2026, 12, 14, 9, 0)) == 5.0
    assert link_watchdog.current_interval(datetime(2026, 12, 14, 10, 0)) == 15.0
    assert link_watchdog.in_premarket(datetime(2026, 12, 14, 8, 40)) is False


def test_snapshot_shape(monkeypatch):
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    monkeypatch.setattr(link_watchdog.tq_utils, "link_state", lambda: {
        "state": utils.LINK_CONNECTED, "pid": 1, "generation": 3,
        "initialized": True, "last_ok_at": "2026-12-14 09:00:00",
        "last_error": "", "reconnect_count": 1, "consecutive_failures": 0,
        "tdx_path": r"D:\zd_zyb"})
    payload = link_watchdog.snapshot()
    assert payload["connected"] is True
    assert payload["premarket_window"] == ["08:45", "09:15"]
    assert payload["watchdog"]["running"] is False


def test_start_respects_disable_env(monkeypatch):
    monkeypatch.setenv("TQ_TDX_LINK_WATCHDOG_DISABLED", "1")
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    assert link_watchdog.start() is None


def test_start_and_stop_thread(monkeypatch):
    monkeypatch.delenv("TQ_TDX_LINK_WATCHDOG_DISABLED", raising=False)
    monkeypatch.setattr(link_watchdog, "_settings_cache", _conf())
    dog = link_watchdog.start()
    try:
        assert dog is not None and dog.running
    finally:
        link_watchdog.stop()
    assert dog is not None and not dog.running


# ---------------------------------------------------------------- 通道句柄换代
def test_dispatcher_drops_account_handle_on_generation_change(monkeypatch):
    from core.engine import tdx_tq_dispatcher as mod

    dispatcher = mod.TdxTqDispatcher(account="000000")
    dispatcher._connected = True
    dispatcher._account_id = 12
    dispatcher._link_generation = 1
    monkeypatch.setattr(mod, "link_generation", lambda: 2)

    dispatcher._sync_link_generation()

    assert dispatcher._account_id == -1
    assert dispatcher._connected is False
    assert dispatcher._link_generation == 2


def test_invalidate_link_defers_when_channel_held_by_p2(monkeypatch):
    """通道正被在途取数占用时，重连不抢 P0 闸、不 close 单例。"""
    fake = FakeTQ([["600000.SH"]])
    _install(monkeypatch, fake)
    utils._set_link_state(utils.LINK_CONNECTED, "")
    started, release = threading.Event(), threading.Event()

    def holder():
        with get_tdx_lock(timeout=2, priority="P2"):
            started.set()
            release.wait(3)

    thread = threading.Thread(target=holder)
    thread.start()
    assert started.wait(2)
    try:
        assert utils.invalidate_link("探活返回空列表") is False
    finally:
        release.set()
        thread.join(3)
    assert fake.closed is False
    assert "延后" in utils.link_state()["last_error"]


def test_invalidate_link_bounds_slow_close_holding_p0_gate(monkeypatch):
    """close() 卡死时按超时释放 P0 闸，不再把回测锁死数分钟。"""
    release_close = threading.Event()
    close_done = threading.Event()

    class WedgedCloseTQ(FakeTQ):
        def close(self):
            release_close.wait(5)
            super().close()
            close_done.set()

    fake = WedgedCloseTQ()
    _install(monkeypatch, fake)
    utils._set_link_state(utils.LINK_CONNECTED, "")
    monkeypatch.setattr(utils, "_RECONNECT_CLOSE_TIMEOUT", 0.2)
    t0 = time.monotonic()
    try:
        assert utils.invalidate_link("探活返回空列表") is False
        assert time.monotonic() - t0 < 2
        # P0 闸已释放：其它线程可以立即拿到通道
        got = threading.Event()
        def probe_gate():
            with get_tdx_lock(timeout=1, priority="P0"):
                got.set()
        checker = threading.Thread(target=probe_gate)
        checker.start()
        checker.join(2)
        assert got.is_set()
    finally:
        release_close.set()
        close_done.wait(2)


def test_watchdog_defers_reconnect_without_marking_offline(monkeypatch):
    """延后重连不算断线：不转 offline、不加深退避，下一轮继续探活。"""
    fake = FakeTQ([None, None])
    _install(monkeypatch, fake)
    utils._set_link_state(utils.LINK_CONNECTED, "")
    monkeypatch.setattr(utils, "reconnect_link", lambda reason=(
        ""): (False, "TQ 通道被占用（在途任务），延后本轮重连：" + reason))
    dog = link_watchdog.TdxLinkWatchdog()
    assert dog.run_once() == "suspect"
    assert dog.run_once() == "skipped"
    assert dog.next_sleep_seconds() == link_watchdog.DEFAULT_SETTINGS[
        "watchdog_interval_seconds"]
