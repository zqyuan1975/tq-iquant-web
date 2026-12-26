# -*- coding: utf-8 -*-
"""通达信链路守护（P1）：后台探活 + 自动重连 + 状态机。

为什么需要它
------------
``core/tq/utils.py`` 的探活只在 ``get_tq()`` 被调用时触发（30s 节流）。早盘
08:50–09:15 通达信初始化/重启、盘中网络抖动断连时，若这一段时间**恰好没有**
TQ 调用（页面没刷新、回测没跑），链路就一直停在「看起来已连接」的状态；等
下一个调用进来才发现失效，而那时已经错过下单/取数窗口。

本模块是独立的 daemon 线程：

- 常态 15s 一轮，**早盘窗口（默认 08:45–09:15）加密到 5s**；
- 探活只做一次轻量只读调用并**校验返回值**（tqcenter 断连时不抛异常而返回
  None/空，见 ``utils.probe_link``）；
- 连续 ``probe_fail_threshold``（默认 2）次失败才判断开 → ``reconnect_link()``
  失效单例并重新 initialize；仍失败则按 5s→60s 指数退避重试，恢复后归零；
- 状态迁移（connected/reconnecting/offline）记 WARNING，并在有运行中实盘会话时
  落一条 ``live_decision_events``（``gate=tdx_link``），便于事后核查「那次为什
  么没下单」。

边界：只读探活、只重置本进程的 tqcenter 单例；**不重启**任何进程，**不驱动**
通达信客户端 UI，不改任何业务数据。本进程从未连过通达信（``state=idle``）时
完全空转，避免新装用户被反复初始化 DLL。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from typing import Optional

from core.config import load_config
from core.tq import utils as tq_utils
from core.tq.gate import now_shanghai

logger = logging.getLogger(__name__)

#: 默认参数（config.yaml 的 ``tq_link`` 段可覆盖；缺键/非法值回落这里）。
DEFAULT_SETTINGS = {
    "enabled": True,
    "watchdog_interval_seconds": 15.0,
    "premarket_interval_seconds": 5.0,
    "premarket_window": ["08:45", "09:15"],
    "probe_fail_threshold": 2,
    "reconnect_backoff_seconds": 5.0,
    "reconnect_backoff_max_seconds": 60.0,
    "event_max_per_hour": 20,
}

#: 决策事件 gate 标记（与 channel_offline / tq_gate_override 并列）。
EVENT_GATE = "tdx_link"

_EVENT_ACTION = {
    tq_utils.LINK_CONNECTED: "recover",
    tq_utils.LINK_RECONNECTING: "trigger",
    tq_utils.LINK_OFFLINE: "trigger",
}

_settings_cache: Optional[dict] = None


def _positive_float(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _hm_minutes(raw) -> int:
    """``'HH:MM'`` → 当日分钟数；兼容 YAML 把未加引号的 ``08:00`` 解析成 480。"""
    if isinstance(raw, int):
        return raw
    text = str(raw or "").strip()
    hh, _, mm = text.partition(":")
    try:
        return int(hh) * 60 + int(mm or 0)
    except ValueError:
        return -1


def _parse_window(raw) -> list:
    """``[start, end]`` → [分钟, 分钟]；非法回退默认窗口（早盘 08:45–09:15）。"""
    default = [_hm_minutes(DEFAULT_SETTINGS["premarket_window"][0]),
               _hm_minutes(DEFAULT_SETTINGS["premarket_window"][1])]
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return default
    start, end = _hm_minutes(raw[0]), _hm_minutes(raw[1])
    if start < 0 or end < 0 or start >= end:
        return default
    return [start, end]


def settings(cfg: Optional[dict] = None, force_reload: bool = False) -> dict:
    """``config.tq_link`` 生效值（进程内缓存一次；改配置需重启 Core）。

    ``cfg`` 显式注入时不走缓存（测试用）。
    """
    global _settings_cache
    if cfg is None and _settings_cache is not None and not force_reload:
        return dict(_settings_cache)
    if cfg is None:
        try:
            cfg = load_config()
        except Exception:  # noqa: BLE001 — 配置损坏按默认值，绝不阻断线程
            cfg = {}
    raw = (cfg or {}).get("tq_link") if isinstance(cfg, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    merged = dict(DEFAULT_SETTINGS)
    merged["enabled"] = bool(raw.get("enabled", merged["enabled"]))
    merged["watchdog_interval_seconds"] = _positive_float(
        raw.get("watchdog_interval_seconds"),
        DEFAULT_SETTINGS["watchdog_interval_seconds"])
    merged["premarket_interval_seconds"] = _positive_float(
        raw.get("premarket_interval_seconds"),
        DEFAULT_SETTINGS["premarket_interval_seconds"])
    merged["premarket_window"] = _parse_window(raw.get("premarket_window"))
    try:
        threshold = int(raw.get("probe_fail_threshold",
                                merged["probe_fail_threshold"]))
    except (TypeError, ValueError):
        threshold = int(merged["probe_fail_threshold"])
    merged["probe_fail_threshold"] = max(1, threshold)
    merged["reconnect_backoff_seconds"] = _positive_float(
        raw.get("reconnect_backoff_seconds"),
        DEFAULT_SETTINGS["reconnect_backoff_seconds"])
    merged["reconnect_backoff_max_seconds"] = _positive_float(
        raw.get("reconnect_backoff_max_seconds"),
        DEFAULT_SETTINGS["reconnect_backoff_max_seconds"])
    if merged["reconnect_backoff_max_seconds"] < merged["reconnect_backoff_seconds"]:
        merged["reconnect_backoff_max_seconds"] = merged["reconnect_backoff_seconds"]
    if cfg is None:
        _settings_cache = dict(merged)
    return merged


def in_premarket(now: Optional[datetime] = None) -> bool:
    """当前是否处于早盘加密窗口（默认 08:45–09:15，左闭右开）。"""
    now = now or now_shanghai()
    start, end = settings()["premarket_window"]
    return start <= now.hour * 60 + now.minute < end


def current_interval(now: Optional[datetime] = None) -> float:
    """本轮休眠间隔：早盘窗口内用加密间隔，其余用常态间隔。"""
    conf = settings()
    if in_premarket(now):
        return conf["premarket_interval_seconds"]
    return conf["watchdog_interval_seconds"]


class TdxLinkWatchdog:
    """进程内链路守护线程（单例由 :func:`start` 管理）。"""

    def __init__(self, name: str = "tdx-link-watchdog") -> None:
        self._name = name
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._scan_count = 0
        self._last_scan_at: Optional[str] = None
        self._last_result = ""
        self._backoff = 0.0
        self._last_state: Optional[str] = None
        self._event_budget_at = 0.0
        self._event_budget = 0

    # -- 生命周期 ------------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def scan_count(self) -> int:
        with self._lock:
            return self._scan_count

    @property
    def last_scan_at(self) -> Optional[str]:
        with self._lock:
            return self._last_scan_at

    def start(self) -> "TdxLinkWatchdog":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=self._name, daemon=True)
        self._thread.start()
        logger.info("通达信链路守护已启动（常态 %ss，早盘 %ss，窗口 %s）",
                    settings()["watchdog_interval_seconds"],
                    settings()["premarket_interval_seconds"],
                    "-".join("%02d:%02d" % divmod(m, 60)
                             for m in settings()["premarket_window"]))
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        self._thread = None

    # -- 单轮 ----------------------------------------------------------
    def run_once(self, now: Optional[datetime] = None) -> str:
        """执行一轮探活/重连，返回本轮结论（供测试与日志）。

        取值：``idle``（本进程未用过通达信）/ ``skipped``（通道忙，不判失效）/
        ``connected`` / ``suspect``（失败未达阈值）/ ``reconnecting`` / ``offline``。
        """
        now = now or now_shanghai()
        conf = settings()
        with self._lock:
            self._scan_count += 1
            self._last_scan_at = now.isoformat(timespec="seconds")

        state = tq_utils.link_state()
        if state["state"] == tq_utils.LINK_IDLE:
            result = "idle"
        else:
            result = self._probe_cycle(state, conf)
        with self._lock:
            self._last_result = result
        return result

    def _probe_cycle(self, state: dict, conf: dict) -> str:
        probe = tq_utils.probe_link()
        if probe["skipped"]:
            # 通道被占（回测/下单正在用）或尚未初始化：本轮不判失效、不计失败。
            return "skipped"
        if probe["ok"]:
            tq_utils.mark_link_ok()
            self._backoff = 0.0
            self._transition(tq_utils.LINK_CONNECTED, "")
            return tq_utils.LINK_CONNECTED

        failures = tq_utils.note_probe_failure(probe["reason"])
        threshold = max(1, int(conf["probe_fail_threshold"]))
        if failures < threshold:
            logger.warning("通达信探活失败（第 %d/%d 次，暂不重连）：%s",
                           failures, threshold, probe["reason"])
            return "suspect"

        self._transition(tq_utils.LINK_RECONNECTING,
                         "%d 次探活失败：%s" % (failures, probe["reason"]))
        ok, error = tq_utils.reconnect_link(probe["reason"] or "探活失败")
        if ok:
            self._backoff = 0.0
            self._transition(tq_utils.LINK_CONNECTED, "")
            return tq_utils.LINK_CONNECTED
        if tq_utils.RECONNECT_DEFERRED_TAG in (error or ""):
            # 通道正被在途回测/取数占用：不判断线、不加退避，下一轮继续探活
            logger.warning("通达信通道仍有在途任务，延后本轮重连（不判断线）：%s", error)
            return "skipped"
        self._grow_backoff(conf)
        self._transition(tq_utils.LINK_OFFLINE, error)
        return tq_utils.LINK_OFFLINE

    def _grow_backoff(self, conf: dict) -> None:
        base = float(conf["reconnect_backoff_seconds"])
        ceiling = float(conf["reconnect_backoff_max_seconds"])
        self._backoff = base if self._backoff <= 0 else min(self._backoff * 2, ceiling)

    def next_sleep_seconds(self, now: Optional[datetime] = None) -> float:
        """下一轮休眠秒数：退避期间按退避值（不低于常态间隔），恢复后回常态。"""
        conf = settings()
        if self._backoff > 0:
            return min(max(self._backoff, conf["watchdog_interval_seconds"]),
                       conf["reconnect_backoff_max_seconds"])
        return current_interval(now)

    # -- 状态迁移留痕 --------------------------------------------------
    def _transition(self, new_state: str, detail: str) -> None:
        with self._lock:
            previous = self._last_state
            if previous == new_state:
                return
            self._last_state = new_state
        if previous is None:
            return
        if new_state == tq_utils.LINK_CONNECTED:
            message = "通达信链路已恢复（探活正常）"
        elif new_state == tq_utils.LINK_RECONNECTING:
            message = "通达信链路探活失败，开始自动重连：%s" % detail
        else:
            message = "通达信链路重连失败，按退避继续重试（%.0fs）：%s" % (
                self._backoff, detail)
        logger.warning("%s（上一次状态：%s）", message, previous)
        self._record_event(_EVENT_ACTION.get(new_state, "trigger"), message)

    def _record_event(self, action: str, message: str) -> None:
        """落一条 ``live_decision_events``（best-effort；无运行中会话则跳过）。"""
        conf = settings()
        if not self._take_event_budget(conf):
            return
        try:
            from core.db import SessionLocal
            from core.models import LiveDecisionEvent, LiveSession

            db = SessionLocal()
            try:
                session = (
                    db.query(LiveSession)
                    .filter(LiveSession.status.in_(("running", "stopping")))
                    .order_by(LiveSession.id.desc())
                    .first()
                )
                if session is None:
                    return
                db.add(LiveDecisionEvent(
                    live_session_id=session.id,
                    gate=EVENT_GATE,
                    layer="live_gate",
                    action=action,
                    message=message[:200],
                ))
                db.commit()
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 观测链路失败绝不影响守护线程
            logger.debug("tdx_link 状态事件落库失败（已忽略）", exc_info=True)

    def _take_event_budget(self, conf: dict) -> bool:
        """每小时事件上限（默认 20）：反复断连时防止刷库。"""
        limit = int(conf.get("event_max_per_hour") or 20)
        if limit <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            if now - self._event_budget_at >= 3600:
                self._event_budget_at = now
                self._event_budget = limit
            if self._event_budget <= 0:
                return False
            self._event_budget -= 1
            return True

    def status(self) -> dict:
        """线程自身状态（并入 :func:`snapshot`）。"""
        with self._lock:
            return {
                "running": self.running,
                "scans": self._scan_count,
                "last_scan_at": self._last_scan_at,
                "last_result": self._last_result,
                "backoff_seconds": round(self._backoff, 1),
            }

    # -- 线程主体 ------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 — 单轮异常不得让守护线程退出
                logger.exception("通达信链路守护单轮异常（已忽略，继续下一轮）")
            try:
                sleep_for = self.next_sleep_seconds()
            except Exception:  # noqa: BLE001
                sleep_for = DEFAULT_SETTINGS["watchdog_interval_seconds"]
            self._stop.wait(sleep_for)


# ---------------------------------------------------------------- 单例管理
_watchdog: Optional[TdxLinkWatchdog] = None
_watchdog_lock = threading.Lock()


def start(force: bool = False) -> Optional[TdxLinkWatchdog]:
    """启动守护线程（``TQ_TDX_LINK_WATCHDOG_DISABLED=1`` 或 config 关闭时跳过）。

    ``force=True`` 供测试/手工用：忽略开关。
    """
    global _watchdog
    conf = settings()
    if not force and (not conf["enabled"]
                      or os.environ.get("TQ_TDX_LINK_WATCHDOG_DISABLED") == "1"):
        logger.info("通达信链路守护未启动（enabled=%s，环境变量=%s）",
                    conf["enabled"],
                    os.environ.get("TQ_TDX_LINK_WATCHDOG_DISABLED", ""))
        return None
    with _watchdog_lock:
        if _watchdog is None:
            _watchdog = TdxLinkWatchdog()
        elif _watchdog.running:
            return _watchdog
        return _watchdog.start()


def stop() -> None:
    global _watchdog
    with _watchdog_lock:
        dog, _watchdog = _watchdog, None
    if dog is not None:
        dog.stop()
        logger.info("通达信链路守护已停止")


def current() -> Optional[TdxLinkWatchdog]:
    return _watchdog


def snapshot() -> dict:
    """链路状态快照（``/health`` 的 ``tdx`` 段与 ``GET /api/system/tdx-status``）。

    纯内存读取，零 TQ 调用、零数据库访问，可被高频轮询。
    """
    conf = settings()
    state = tq_utils.link_state()
    dog = current()
    payload = {
        "enabled": bool(conf["enabled"]),
        "state": state["state"],
        "connected": state["state"] == tq_utils.LINK_CONNECTED,
        "initialized": state["initialized"],
        "pid": state["pid"],
        "generation": state["generation"],
        "tdx_path": state["tdx_path"],
        "last_ok_at": state["last_ok_at"],
        "last_error": state["last_error"],
        "reconnect_count": state["reconnect_count"],
        "consecutive_failures": state["consecutive_failures"],
        "fail_threshold": conf["probe_fail_threshold"],
        "interval_seconds": conf["watchdog_interval_seconds"],
        "premarket_interval_seconds": conf["premarket_interval_seconds"],
        "premarket_window": ["%02d:%02d" % divmod(m, 60)
                             for m in conf["premarket_window"]],
        "in_premarket": in_premarket(),
        "watchdog": dog.status() if dog is not None else {"running": False},
    }
    return payload
