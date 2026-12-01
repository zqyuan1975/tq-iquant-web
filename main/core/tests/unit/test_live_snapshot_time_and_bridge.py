"""账户快照时间语义 + 桥状态观测（2026-11-30 体检修复）。

锁住两件事：
1. ``live_account_snapshots`` 的 ``captured_at`` 与 ``created_at`` 语义一致
   （同为 Asia/Shanghai 墙钟），按日聚合不跨日错位；
2. ``GET /sessions/{id}/bridge-status`` 只读引擎内存态、不阻塞探活。
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func

from core.models import LiveAccountSnapshot
from core.services import live_service as svc

_SH_TZ = timezone(timedelta(hours=8))


class _FakeEngine:
    """最小引擎替身：只有桥状态字段，没有 dispatcher 心跳。"""

    _engine_key = "tdx"

    def __init__(self, online, last_ok=None, last_fail=None, err=None,
                 offline_since=None):
        self._bridge_online = online
        self._bridge_last_ok_at = last_ok
        self._bridge_last_fail_at = last_fail
        self._bridge_last_error = err
        self._offline_since = offline_since


def test_snapshot_created_at_is_shanghai_wallclock(db_session):
    """ORM 默认值必须是上海墙钟（回归：曾由 SQLite func.now() 写 UTC，差 8 小时）。"""
    now = datetime.now(_SH_TZ).replace(tzinfo=None) - timedelta(minutes=1)
    snap = LiveAccountSnapshot(
        live_session_id=1, engine="tdx", captured_at=now,
        total_asset=100000, available_cash=50000, market_value=50000,
    )
    db_session.add(snap)
    db_session.commit()
    db_session.refresh(snap)

    assert snap.created_at is not None
    sh_now = datetime.now(_SH_TZ).replace(tzinfo=None)
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    # 与上海墙钟差 < 5s（写入时刻）
    assert abs((snap.created_at - sh_now).total_seconds()) < 5, (
        f"created_at={snap.created_at} 不是上海墙钟")
    # 与 UTC 墙钟差 > 7h，证明不再是 UTC
    assert abs((snap.created_at - utc_now).total_seconds()) > 7 * 3600, (
        f"created_at={snap.created_at} 仍像 UTC 口径")
    # 与 captured_at 同一交易日、且不早于采集时刻
    assert snap.created_at.date() == snap.captured_at.date()
    assert snap.created_at >= snap.captured_at


def test_daily_grouping_not_shifted_across_midnight(db_session):
    """按 captured_at 与按 created_at 聚合「今日」必须落到同一天。

    选取 09:26 上海时间：若 created_at 仍写 UTC（01:26）虽同日，但 08:00 前
    的采集会整体前移一天——这里用 07:30 与 00:05 两个边界值锁住不跨日错位。
    """
    today = datetime.now(_SH_TZ).date()
    for ts in (datetime.combine(today, datetime.min.time()).replace(hour=0, minute=5),
               datetime.combine(today, datetime.min.time()).replace(hour=7, minute=30)):
        db_session.add(LiveAccountSnapshot(
            live_session_id=2, engine="tdx", captured_at=ts,
            total_asset=1, available_cash=1, market_value=0))
    db_session.commit()

    by_captured = db_session.query(
        func.date(LiveAccountSnapshot.captured_at)).filter(
        LiveAccountSnapshot.live_session_id == 2).all()
    by_created = db_session.query(
        func.date(LiveAccountSnapshot.created_at)).filter(
        LiveAccountSnapshot.live_session_id == 2).all()
    assert sorted(r[0] for r in by_captured) == sorted(r[0] for r in by_created)
    assert all(r[0] == today.isoformat() for r in by_created)


def test_bridge_status_reads_memory_only():
    """有缓存态时不发探针；没有 dispatcher 也不能抛错。"""
    eng = _FakeEngine(
        True, last_ok=datetime(2026, 11, 30, 9, 26, 31),
        last_fail=datetime(2026, 11, 30, 9, 20, 0), err="heartbeat_failed")
    data = svc.bridge_status(1, "running", eng)

    assert data["online"] is True
    assert data["status"] == "running"
    assert data["engine"] == "tdx"
    assert data["last_heartbeat_at"].startswith("2026-11-30T09:26:31+08:00")
    assert data["last_failure_at"].startswith("2026-11-30T09:20:00+08:00")
    assert data["last_error"] == "heartbeat_failed"
    assert data["offline_since"] is None


def test_bridge_status_unknown_does_not_probe(monkeypatch):
    """引擎无缓存在线态时返回 None（未知），不得回落到心跳探活。"""
    class _NoHeartbeat:
        _engine_key = "tdx"

    # 若实现退化成调用 heartbeat，这里会因缺少属性而报错
    data = svc.bridge_status(1, "running", _NoHeartbeat())
    assert data["online"] is None


def test_bridge_status_not_running():
    data = svc.bridge_status(9, "stopped", None)
    assert data["online"] is None
    assert data["status"] == "stopped"
    assert data["last_heartbeat_at"] is None
