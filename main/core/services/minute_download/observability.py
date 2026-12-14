"""分钟数据链只读观测（``/health`` 的 ``minute_data`` 段 + 会话缺口摘要）。

设计口径：

- **只读、零联网**：不触发下载、不建线程、不写库；读路径不做 ``ensure_schema``
  （那是一次写操作），表不存在时按「无数据」返回。
- **不做全表扫描**：``minute_bars`` 有 700 万行量级且 ``bar_time`` 不是主键首列，
  按日过滤等于全扫。当日行数/票数走物化表 ``minute_day_stats``，缺口走
  ``minute_label_gaps``（只存有缺口的行）。
- **不改 /health 的 ok 语义**：调用方只追加字段，采集失败一律吞掉。

「今天 0 行」这类静默污染是本节的首要观测目标，因此除了计数还给出
``warnings``（如 ``today_no_bars``）：交易日、已过首根标签时刻、当日却没有任何
行 → 说明下载器没在跑（或会话没开），而不是数据真的为 0。
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, time as dt_time
from typing import Dict, List, Optional, Sequence

from core.engine.live.timing import now_shanghai

from .downloader import PERIOD, SOURCE
from .store import MinuteStore

logger = logging.getLogger(__name__)

#: /health 轮询频繁：快照按 TTL 复用，避免每次请求都读几张表。
_CACHE_TTL_SECONDS = 10.0
_cache: dict = {"at": 0.0, "payload": None}
#: 当日首根已闭合 1m 标签（09:31）：过此点还 0 行即「今天没在采」。
_FIRST_LABEL = dt_time(9, 31)


def _section() -> dict:
    """读 ``live.minute_download`` 配置段（异常 → 空 dict）。"""
    try:
        from core.config import load_config

        cfg = load_config() or {}
        live = cfg.get("live") if isinstance(cfg, dict) else {}
        section = (live or {}).get("minute_download") \
            if isinstance(live, dict) else {}
    except Exception:  # pragma: no cover - 配置异常按关闭处理
        return {}
    return section if isinstance(section, dict) else {}


def _store(section: dict) -> MinuteStore:
    return MinuteStore(section.get("store_path") or None)


def _is_trading_day(day: date) -> bool:
    """交易日判定（与下载器同一份内置休市表，取不到则退化工作日）。"""
    if day.weekday() >= 5:
        return False
    try:
        from core.engine.live.calendar import BUILTIN_CLOSURES

        closed = BUILTIN_CLOSURES.get(day.year)
    except Exception:  # pragma: no cover - 日历异常按工作日放行
        return True
    return True if closed is None else day not in closed


def _downloader_summary() -> dict:
    """运行中的会话级下载器汇总（纯内存读取，零 IO）。"""
    try:
        from core.services import live_service

        services = list(live_service.MINUTE_DOWNLOADERS.values())
    except Exception:  # pragma: no cover - 导入失败按未运行处理
        services = []
    codes = 0
    running = 0
    last_round_at: Optional[str] = None
    age: Optional[float] = None
    errors: List[str] = []
    pending = 0
    for service in services:
        try:
            status = service.status()
        except Exception:  # noqa: BLE001 — 单个服务异常不影响汇总
            continue
        if status.get("running") or status.get("alive"):
            running += 1
        codes = max(codes, int(status.get("codes") or 0))
        stamp = status.get("last_round_at")
        if stamp and (last_round_at is None or str(stamp) > last_round_at):
            last_round_at = str(stamp)
        value = status.get("last_round_age_seconds")
        if value is not None:
            age = float(value) if age is None else min(age, float(value))
        if status.get("thread_error"):
            errors.append(str(status["thread_error"]))
        repairs = status.get("label_repairs") or {}
        pending += int(repairs.get("pending") or 0)
    return {
        "sessions": len(services),
        "running": running,
        "codes": codes,
        "last_round_at": last_round_at,
        "last_round_age_seconds": None if age is None else int(age),
        "thread_errors": errors[:5],
        "pending_repairs": pending,
    }


def gap_summary(store: MinuteStore, trade_date: Optional[str] = None,
                codes: Optional[Sequence[str]] = None) -> dict:
    """缺口台账摘要（可按票过滤）；``codes`` 为空表示全池。"""
    day = str(trade_date or "")[:10] or None
    rows = store.label_gaps(trade_date=day, source=SOURCE, period=PERIOD)
    allowed = None
    if codes:
        allowed = {str(c)[-6:] for c in codes if c}
    if allowed is not None:
        rows = [r for r in rows if str(r.get("code"))[:6] in allowed]
    flagged = [r for r in rows if r.get("missing")]
    return {
        "trade_date": day,
        "rows": len(rows),
        "flagged": len(flagged),
        "affects_judgment": sum(1 for r in rows if r.get("affects_judgment")),
        "missing_labels": sum(len(r.get("missing") or []) for r in rows),
        "repaired_at": max((str((r.get("detail") or {}).get("repaired_at"))
                            for r in rows
                            if (r.get("detail") or {}).get("repaired_at")),
                           default=None),
        "sample": [
            {
                "code": str(r.get("code"))[:6],
                "missing_count": len(r.get("missing") or []),
                "missing": (r.get("missing") or [])[:5],
                "affects_judgment": bool(r.get("affects_judgment")),
            }
            for r in flagged[:10]
        ],
    }


def session_gap_status(pool_codes: Optional[Sequence[str]] = None,
                       now: Optional[datetime] = None) -> dict:
    """会话详情用：当日缺口摘要（当日无行时回退到最近一个有台账的日期）。"""
    section = _section()
    store = _store(section)
    now = now or now_shanghai()
    today = now.date().isoformat()
    summary = gap_summary(store, today, pool_codes)
    if summary["rows"]:
        summary["fallback"] = False
        return summary
    latest = store.latest_gap_day(source=SOURCE)
    if latest and latest != today:
        summary = gap_summary(store, latest, pool_codes)
        summary["fallback"] = True
        return summary
    summary["fallback"] = False
    return summary


def health_snapshot(now: Optional[datetime] = None,
                    use_cache: bool = True) -> dict:
    """``/health`` 的 ``minute_data`` 段（异常一律降级为 ``{"ok": False}``）。"""
    if use_cache:
        age = time.monotonic() - float(_cache.get("at") or 0.0)
        if _cache.get("payload") is not None and age < _CACHE_TTL_SECONDS:
            return dict(_cache["payload"])
    try:
        payload = _build_snapshot(now)
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        logger.warning("分钟数据链状态采集失败（已忽略）", exc_info=True)
        payload = {"ok": False}
    _cache["at"] = time.monotonic()
    _cache["payload"] = payload
    return dict(payload)


def _build_snapshot(now: Optional[datetime] = None) -> dict:
    now = now or now_shanghai()
    section = _section()
    store = _store(section)
    today = now.date()
    today_text = today.isoformat()
    stats = store.day_stats(today_text)
    last_day = store.latest_stats_day()
    gaps_today = gap_summary(store, today_text)
    latest_gap = store.latest_gap_day(source=SOURCE)
    downloader = _downloader_summary()

    trading = _is_trading_day(today)
    past_first_label = (now.time() >= _FIRST_LABEL)
    warnings: List[str] = []
    if trading and past_first_label and stats["bars"] <= 0:
        warnings.append("today_no_bars")
    if latest_gap and latest_gap != today_text:
        warnings.append("gap_ledger_stale")
    if downloader["running"] == 0 and trading and past_first_label:
        warnings.append("no_running_downloader")

    stale_days: Optional[int] = None
    if last_day and last_day.get("trade_date"):
        try:
            stale_days = (today - date.fromisoformat(
                str(last_day["trade_date"]))).days
        except ValueError:
            stale_days = None

    return {
        "ok": True,
        "enabled": bool(section.get("enabled", True)),
        "store": {"path": str(store.path), "exists": store.path.exists()},
        "today": dict(stats, is_trading_day=trading),
        "last_day": last_day,
        "stale_days": stale_days,
        "gaps": {
            "today": gaps_today,
            "latest_trade_date": latest_gap,
        },
        "downloader": downloader,
        "warnings": warnings,
    }


__all__ = ["gap_summary", "health_snapshot", "session_gap_status"]
