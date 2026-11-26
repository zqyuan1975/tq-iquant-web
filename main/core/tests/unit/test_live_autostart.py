"""随系统一起启动（live_sessions.autostart）单元测试。

背景：进程重启后残留 running 会话会被置 stopped，次日竞价 deferred 单依赖会话
在 09:15 前运行。新增会话级勾选（默认关闭），后端启动后自动拉起已勾选的会话。
"""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.models import Base, LiveSession
from core.services import live_service
from core.api import live as live_api


def _db():
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.get_bind())
    return db


def _session(db, name: str, autostart: bool = False,
             status: str = "stopped") -> LiveSession:
    s = LiveSession(name=name, mode="live", engine="tdx", status=status,
                    autostart=autostart)
    db.add(s)
    db.commit()
    db.refresh(s)
    return s


def _fake_engine():
    return SimpleNamespace(
        bridge_online=True, pending_orders_count=0,
        last_backfill_time=None, reconcile_mismatches=[], _calendar=None,
    )


def test_autostart_defaults_off_and_edit_roundtrip():
    """默认关闭；取消/勾选通过 PUT 白名单写入，列表与详情都能回读。"""
    db = _db()
    s = _session(db, "会话一")
    assert s.autostart is False

    rows = live_service.list_sessions(db, engines={})
    assert [r for r in rows if r["id"] == s.id][0]["autostart"] is False

    ok, result = live_service.update_session(db, s.id, {"autostart": True}, {})
    assert ok is True
    assert "autostart" in result["applied"]
    assert result["effective_at"] == "now"
    db.refresh(s)
    assert s.autostart is True
    assert live_service.get_session(db, s.id)["autostart"] is True

    ok, _ = live_service.update_session(db, s.id, {"autostart": False}, {})
    assert ok is True
    db.refresh(s)
    assert s.autostart is False


def test_autostart_edit_while_running_applies_immediately():
    """运行中改勾选立即落库（只影响下次启动时机，不进待生效队列）。"""
    db = _db()
    s = _session(db, "运行中", autostart=False, status="running")

    ok, result = live_service.update_session(
        db, s.id, {"autostart": True}, {s.id: _fake_engine()})

    assert ok is True
    assert result["applied"] == ["autostart"]
    assert result["pending"] == []
    assert result["effective_at"] == "now"
    db.refresh(s)
    assert s.autostart is True


def test_autostart_starts_only_flagged_sessions_and_isolates_failures(monkeypatch):
    """只拉起勾选的会话（按 id 串行）；单个失败/异常不影响后续会话。

    每个会话启动前必须先等客户端就绪（2026-11-26 事故回归：会话先起、客户端后起）。
    """
    db = _db()
    first = _session(db, "会话A", autostart=True)
    skipped = _session(db, "会话B", autostart=False)
    second = _session(db, "会话C", autostart=True)
    third = _session(db, "会话D", autostart=True)

    monkeypatch.delenv("TQ_LIVE_AUTOSTART_DISABLED", raising=False)
    monkeypatch.setattr(
        live_api, "SessionLocal", sessionmaker(bind=db.get_bind()))

    calls = []

    async def fake_ready(session_id, name, engine_key, timeout=None):
        calls.append(("ready", session_id))
        return True

    async def fake_start(session_id, data, session_db):
        calls.append(("start", session_id))
        if session_id == second.id:
            return False, (409, "账户被占用")
        if session_id == third.id:
            raise RuntimeError("boom")
        return True, {"id": session_id, "status": "running"}

    monkeypatch.setattr(live_api, "_wait_client_ready", fake_ready)
    monkeypatch.setattr(live_api, "_start_session_impl", fake_start)

    started = asyncio.run(live_api.autostart_live_sessions(delay=0))

    assert started == 1
    assert calls == [
        ("ready", first.id), ("start", first.id),
        ("ready", second.id), ("start", second.id),
        ("ready", third.id), ("start", third.id),
    ]
    assert skipped.id not in [sid for _kind, sid in calls]


def test_autostart_env_switch_disables(monkeypatch):
    """TQ_LIVE_AUTOSTART_DISABLED=1 时整体关闭（测试/排障用）。"""
    monkeypatch.setenv("TQ_LIVE_AUTOSTART_DISABLED", "1")
    assert asyncio.run(live_api.autostart_live_sessions(delay=0)) == 0


def test_wait_client_ready_polls_until_online(monkeypatch):
    """客户端后起：离线时反复等待，转在线后立即放行。"""
    monkeypatch.setattr(live_api, "LIVE_AUTOSTART_READY_POLL_SECONDS", 0)
    monkeypatch.setattr(live_api, "LIVE_AUTOSTART_READY_TIMEOUT_SECONDS", 30.0)
    states = [False, False, True]

    def fake_probe(engine_key):
        return states.pop(0), False, "window"

    monkeypatch.setattr(live_api.svc, "_force_channel_probe", fake_probe)

    assert asyncio.run(
        live_api._wait_client_ready(1, "会话A", "tdx")) is True
    assert states == []


def test_wait_client_ready_timeout_fails_open(monkeypatch):
    """等待超时：返回 False（调用方仍启动，离线由心跳恢复），不抛异常。"""
    monkeypatch.setattr(live_api, "LIVE_AUTOSTART_READY_POLL_SECONDS", 0)
    monkeypatch.setattr(live_api.svc, "_force_channel_probe",
                        lambda engine_key: (False, False, "window"))

    assert asyncio.run(
        live_api._wait_client_ready(1, "会话A", "tdx", timeout=0.01)) is False


def test_wait_client_ready_unknown_channel_passes(monkeypatch):
    """未知/不支持探活的通道：不阻塞，按就绪处理（保持原行为）。"""
    monkeypatch.setattr(live_api, "LIVE_AUTOSTART_READY_POLL_SECONDS", 0)
    monkeypatch.setattr(live_api.svc, "_force_channel_probe",
                        lambda engine_key: (None, False, ""))

    assert asyncio.run(
        live_api._wait_client_ready(1, "会话A", "unknown")) is True


def test_wait_client_ready_env_zero_disables(monkeypatch):
    """TQ_LIVE_AUTOSTART_READY_TIMEOUT=0：关闭等待，直接启动。"""
    monkeypatch.setenv("TQ_LIVE_AUTOSTART_READY_TIMEOUT", "0")
    monkeypatch.setattr(
        live_api.svc, "_force_channel_probe",
        lambda engine_key: pytest.fail("关闭等待后不得再探活"))

    assert asyncio.run(
        live_api._wait_client_ready(1, "会话A", "tdx")) is True
