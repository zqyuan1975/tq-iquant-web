"""快照合成 bar 保守落库（默认关：只补缺口、影子对照、不进信号链）。

背景（2026-12-25 只读评估）：快照 bar 无 ``amount``、``close`` 是该分钟最后采样
价（理想 5s 节拍下误差约 0.019%），且存在源端「全市场冻结且不报错」的问题
（当日 11:13–11:18 实测 1777 只同时冻结）→ **不能承担 1m/5m 信号**，只能做缺口
填补 / 影子对照 / 估值参考。因此本模块：

- 写入质量恒为 :data:`QUALITY_SNAPSHOT`（0），``MinuteStore`` 的质量闸保证它永远
  覆盖不了 ``native_lc1``(1) / ``tdx7709``(2) 的真 bar；
- 优先读层 ``StoreFirstMinuteDispatcher`` 只认 ``quality >= 1``，快照行即使落库
  也不会被当成定型 bar 参与判定；
- 开关 ``live.minute_download.snapshot_persist.*`` 全默认关（关闭时零写入）。

TODO(2026-12-25)：``freshness.by_period`` 尚未实现——先只做整体开关；后续按周期
（1m/5m 等）分别控制写入范围与新鲜度口径时在此扩展，不要往合成器里加。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

from .store import MinuteStore

logger = logging.getLogger(__name__)

#: 开关缺省值（全部安全侧：不写入 / 影子 / 只补缺口）。
DEFAULT_ENABLED = False
DEFAULT_SHADOW_ONLY = True
DEFAULT_ONLY_WHEN_GAP = True
DEFAULT_FLUSH_INTERVAL_SECONDS = 60.0


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no", "")
    return bool(value)


def resolve_snapshot_persist_config(section: Optional[dict]) -> dict:
    """读 ``live.minute_download.snapshot_persist``（缺键用安全默认，绝不抛）。

    代码内兜底而非依赖配置默认段：这几个键的 ``core.config._defaults()`` 与
    ``packaging/config.template.yaml`` 补齐由后续统一做，当前不依赖它们存在。
    """
    raw = (section or {}).get("snapshot_persist")
    if not isinstance(raw, dict):
        raw = {}
    try:
        interval = float(raw.get("flush_interval_seconds",
                                 DEFAULT_FLUSH_INTERVAL_SECONDS))
    except (TypeError, ValueError):
        interval = DEFAULT_FLUSH_INTERVAL_SECONDS
    return {
        "enabled": _as_bool(raw.get("enabled"), DEFAULT_ENABLED),
        "shadow_only": _as_bool(raw.get("shadow_only"), DEFAULT_SHADOW_ONLY),
        "only_when_gap": _as_bool(raw.get("only_when_gap"),
                                  DEFAULT_ONLY_WHEN_GAP),
        "flush_interval_seconds": max(interval, 1.0),
    }


class SnapshotBarPersister:
    """快照 bar 攒批落库：每 ``flush_interval_seconds`` 一批、单事务。

    装配（``live_service``）::

        persister = SnapshotBarPersister(store, **resolve_snapshot_persist_config(section))
        synth.on_bars_completed = persister.on_bars_completed
        synth.on_bars_dropped = persister.note_dropped

    ``shadow_only``：本版恒按影子写入（不参与任何判定，读层也不认 quality=0）；
    该值只影响日志标注，非影子路径留到后续版本再放开。
    """

    def __init__(
        self,
        store: MinuteStore,
        *,
        enabled: bool = DEFAULT_ENABLED,
        shadow_only: bool = DEFAULT_SHADOW_ONLY,
        only_when_gap: bool = DEFAULT_ONLY_WHEN_GAP,
        flush_interval_seconds: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self.enabled = bool(enabled)
        self.shadow_only = bool(shadow_only)
        self.only_when_gap = bool(only_when_gap)
        self.flush_interval_seconds = max(
            float(flush_interval_seconds or DEFAULT_FLUSH_INTERVAL_SECONDS), 1.0)
        self._clock = clock or datetime.now
        # 回调来自 deals 线程，手动 flush 也可能来自别处 → 缓冲/计数加锁。
        self._lock = threading.Lock()
        self._buffer: Dict[str, List[dict]] = {}
        self._frozen = 0
        self._last_flush: Optional[datetime] = None
        self._counters = {
            "written": 0, "skipped_existing": 0, "frozen": 0, "flushes": 0,
        }

    # ------------------------------------------------------------------
    # 合成器回调
    # ------------------------------------------------------------------

    def on_bars_completed(self, bars_by_code: Dict[str, List[dict]],
                          now: Optional[datetime] = None) -> None:
        """合成器「分钟完成」回调：攒批，到期即提交（关闭时直接返回）。"""
        if not self.enabled:
            return
        at = now or self._clock()
        with self._lock:
            for code, bars in (bars_by_code or {}).items():
                if bars:
                    self._buffer.setdefault(str(code), []).extend(bars)
            due = (self._last_flush is None
                   or at - self._last_flush
                   >= timedelta(seconds=self.flush_interval_seconds))
        if due:
            self.flush(at)

    def note_dropped(self, payload: Optional[dict]) -> None:
        """合成器丢弃回调（冻结根）：只计数，随下一批日志一起落一行。"""
        if not self.enabled:
            return
        try:
            n = int((payload or {}).get("bars") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return
        with self._lock:
            self._frozen += n

    # ------------------------------------------------------------------
    # 落库
    # ------------------------------------------------------------------

    def flush(self, now: Optional[datetime] = None) -> dict:
        """把缓冲的一批快照 bar 单事务落库；返回本批计数。

        关闭时零写入（不建库、不碰表）；写入失败只告警丢本批，绝不影响采样与
        判定链路。
        """
        if not self.enabled:
            return {"written": 0, "skipped_existing": 0, "frozen": 0}
        at = now or self._clock()
        with self._lock:
            batched, self._buffer = self._buffer, {}
            frozen, self._frozen = self._frozen, 0
            self._last_flush = at
        if not batched:
            with self._lock:
                self._counters["frozen"] += frozen
            if frozen:
                logger.info("[snapshot-persist] written=0 skipped_existing=0 "
                            "frozen=%d（本批无待写 bar）", frozen)
            return {"written": 0, "skipped_existing": 0, "frozen": frozen}
        try:
            result = self._store.upsert_snapshot_bars(
                batched, only_when_gap=self.only_when_gap)
        except Exception:  # noqa: BLE001 — 落库是旁路，失败不得影响主链路
            with self._lock:
                self._counters["frozen"] += frozen
            logger.warning("[snapshot-persist] 快照 bar 写入失败，本批丢弃"
                           "（不影响判定）", exc_info=True)
            return {"written": 0, "skipped_existing": 0, "frozen": frozen}
        written = int(result.get("written") or 0)
        skipped = int(result.get("skipped_existing") or 0)
        with self._lock:
            self._counters["written"] += written
            self._counters["skipped_existing"] += skipped
            self._counters["frozen"] += frozen
            self._counters["flushes"] += 1
        logger.info(
            "[snapshot-persist] written=%d skipped_existing=%d frozen=%d "
            "codes=%d%s", written, skipped, frozen, len(batched),
            "" if self.shadow_only else "（shadow_only=false：本版仍按影子写入）")
        return {"written": written, "skipped_existing": skipped,
                "frozen": frozen}

    def status(self) -> dict:
        """只读计数（供会话详情/排障查看，不参与判定）。"""
        with self._lock:
            return {
                "enabled": self.enabled,
                "shadow_only": self.shadow_only,
                "only_when_gap": self.only_when_gap,
                "flush_interval_seconds": self.flush_interval_seconds,
                "buffered_codes": len(self._buffer),
                "counters": dict(self._counters),
            }


__all__ = [
    "SnapshotBarPersister", "resolve_snapshot_persist_config",
]
