"""盘后对账重锚定时器（2026-11-26，方案 B，默认关闭）。

交易日 ``live.baseline_auto_reset.time``（默认 15:05）触发，按会话逐组合调用
``reanchor_daily_baseline``：基准 = 当日真实总资产、昨收/末值 = 当前净值、
峰值取 ``max(旧峰值, 当前净值)``（不回撤，多日回撤口径不变）。

- 失败按 ``retry_offsets_minutes`` 重试，仍失败只告警、绝不猜测数值；
- 同一交易日同一组合只成功执行一次（服务层按审计行判重）；
- 环境变量 ``TQ_BASELINE_AUTO_RESET_DISABLED=1`` 可整体关闭。
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Dict, Optional

logger = logging.getLogger(__name__)

_DEFAULT_TIME = (15, 5)
_DEFAULT_RETRY = (5, 15)


def _parse_hm(text) -> tuple:
    try:
        hh, mm = str(text).strip().split(":")
        hh, mm = int(hh), int(mm)
    except (AttributeError, TypeError, ValueError):
        return _DEFAULT_TIME
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return _DEFAULT_TIME


class BaselineAutoResetScheduler:
    """进程内 daemon 线程；与选股宽库调度同构，异常不拖垮主服务。"""

    def __init__(self, cfg_provider: Optional[Callable[[], dict]] = None,
                 session_factory: Optional[Callable] = None,
                 engines_provider: Optional[Callable[[], dict]] = None,
                 now_fn: Optional[Callable] = None,
                 interval_seconds: float = 30.0):
        from core.db import SessionLocal

        if cfg_provider is None:
            from core.config import load_config

            cfg_provider = load_config
        if now_fn is None:
            from core.tq.gate import now_shanghai

            now_fn = now_shanghai
        if engines_provider is None:
            from core.services import live_service

            engines_provider = lambda: live_service.ENGINES  # noqa: E731
        self._cfg = cfg_provider
        self._session_factory = session_factory or SessionLocal
        self._engines = engines_provider
        self._now = now_fn
        self._interval = max(float(interval_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._attempted: Optional[tuple] = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="baseline-auto-reset", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.maybe_run()
            except Exception:  # noqa: BLE001 — 调度异常不得拖垮进程
                logger.exception("盘后对账重锚调度异常（下轮重试）")
            if self._stop.wait(self._interval):
                break

    def _settings(self) -> dict:
        return (((self._cfg() or {}).get("live") or {})
                .get("baseline_auto_reset") or {})

    def maybe_run(self) -> Optional[Dict]:
        if os.environ.get("TQ_BASELINE_AUTO_RESET_DISABLED") == "1":
            return None
        settings = self._settings()
        if not settings.get("enabled"):
            return None
        from core.tq.gate import is_trading_day

        now = self._now()
        if not is_trading_day(now.date()):
            return None
        hh, mm = _parse_hm(settings.get("time"))
        base = hh * 60 + mm
        offsets = settings.get("retry_offsets_minutes")
        if not isinstance(offsets, (list, tuple)):
            offsets = _DEFAULT_RETRY
        slots = [base]
        for offset in offsets:
            try:
                value = int(offset)
            except (TypeError, ValueError):
                continue
            if value > 0:
                slots.append(base + value)
        minutes = now.hour * 60 + now.minute
        due = [slot for slot in slots if minutes >= slot]
        if not due:
            return None
        slot = max(due)
        key = (now.date(), slot)
        if self._attempted == key:
            return None
        self._attempted = key
        return self._run_once()

    def _run_once(self) -> Dict:
        from core.models.live_session import LiveSession
        from core.services import live_service as svc

        db = self._session_factory()
        results: Dict[int, object] = {}
        try:
            session_ids = [row[0] for row in db.query(LiveSession.id).all()]
            for session_id in session_ids:
                try:
                    ok_flag, info = svc.reanchor_daily_baseline(
                        db, session_id, engines=self._engines())
                except Exception:  # noqa: BLE001 — 单会话失败不影响其他会话
                    logger.exception("盘后对账重锚异常：会话 #%s", session_id)
                    db.rollback()
                    continue
                results[session_id] = info if ok_flag else {"error": info}
                if ok_flag:
                    logger.info("盘后对账重锚完成：会话 #%s %s", session_id, info)
                else:
                    logger.warning("盘后对账重锚跳过/失败：会话 #%s %s",
                                   session_id, info)
            return results
        finally:
            db.close()
