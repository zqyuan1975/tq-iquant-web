"""C3 键鼠档互斥（tdx/ths）：默认硬拦 + 可配置退回软拦（A2，2026-11-16；2026-11-30 改默认）。

约束（2026-11-30 用户决策）：通达信与同花顺都要靠鼠标键盘操作同一个桌面，
物理上不能同时下单，所以**默认硬拦**（409，ack 也拒）；``keyboard_conflict_hard_block``
显式配 False 才退回软拦（未带 ack 409，带 ack 放行并留痕）。
"""
from datetime import datetime

from core.models import LiveDecisionEvent, LiveSession
from core.services import live_service as svc
from core.services.live_service import _check_keyboard_conflict


def _mk(db, name, *, engine, status="stopped"):
    row = LiveSession(
        name=name, mode="simulation", engine=engine, status=status,
        execution_mode="alert",
        started_at=datetime.now() if status in ("running", "stopping") else None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _soft_config():
    return {"tq_trade": {"keyboard_conflict_hard_block": False}}


def test_default_is_hard_block_rejects_without_ack(db_session, monkeypatch):
    """默认（未显式配置）＝硬拦：不带 ack 也 409，且不提示 ack。"""
    monkeypatch.setattr(svc, "load_config", lambda: {"tq_trade": {}})
    peer = _mk(db_session, "peer", engine="tdx", status="running")
    me = _mk(db_session, "me", engine="ths")
    err = _check_keyboard_conflict(db_session, me, {}, False)
    assert err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "keyboard_exclusive"
    assert err[2]["hard_block"] is True
    assert err[2]["requires_ack"] is False
    assert err[2]["occupied_by"]["session_id"] == peer.id


def test_hard_block_rejects_even_with_ack(db_session, monkeypatch):
    monkeypatch.setattr(svc, "load_config", lambda: {
        "tq_trade": {"keyboard_conflict_hard_block": True},
    })
    _mk(db_session, "peer", engine="tdx", status="running")
    me = _mk(db_session, "me", engine="ths")
    err = _check_keyboard_conflict(db_session, me, {}, True)
    assert err is not None
    assert err[0] == 409
    assert err[2]["hard_block"] is True
    assert err[2]["requires_ack"] is False


def test_hard_block_records_decision_event(db_session, monkeypatch):
    """拦截必须留痕（独立事务落 live_decision_events，gate=keyboard_exclusive）。"""
    monkeypatch.setattr(svc, "load_config", lambda: {"tq_trade": {}})
    _mk(db_session, "peer", engine="tdx", status="running")
    me = _mk(db_session, "me", engine="ths")
    assert _check_keyboard_conflict(db_session, me, {}, False) is not None
    db_session.expire_all()
    events = (
        db_session.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.live_session_id == me.id,
                LiveDecisionEvent.gate == "keyboard_exclusive")
        .all()
    )
    blocked = [e for e in events if e.action == "block"]
    assert len(blocked) == 1
    assert "键鼠" in (blocked[0].message or "")


def test_soft_block_without_ack_returns_409(db_session, monkeypatch):
    monkeypatch.setattr(svc, "load_config", _soft_config)
    peer = _mk(db_session, "peer", engine="tdx", status="running")
    me = _mk(db_session, "me", engine="ths")
    err = _check_keyboard_conflict(db_session, me, {}, False)
    assert err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "keyboard_exclusive"
    assert err[2]["requires_ack"] is True
    assert err[2]["hard_block"] is False
    assert err[2]["occupied_by"]["session_id"] == peer.id


def test_soft_block_with_ack_passes_and_records_event(db_session, monkeypatch):
    monkeypatch.setattr(svc, "load_config", _soft_config)
    peer = _mk(db_session, "peer", engine="tdx", status="running")
    me = _mk(db_session, "me", engine="ths")
    assert _check_keyboard_conflict(db_session, me, {}, True) is None
    events = (
        db_session.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.live_session_id == me.id)
        .all()
    )
    acked = [e for e in events if e.gate == "keyboard_exclusive" and e.action == "ack"]
    assert len(acked) == 1
    assert str(peer.id) in (acked[0].message or "") or acked[0].actual_value == float(peer.id)


def test_no_peer_engine_returns_none(db_session, monkeypatch):
    monkeypatch.setattr(svc, "load_config", lambda: {"tq_trade": {}})
    me = _mk(db_session, "me", engine="ths")
    assert _check_keyboard_conflict(db_session, me, {}, False) is None


def test_non_keyboard_engine_skips(db_session):
    _mk(db_session, "peer", engine="ths", status="running")
    me = _mk(db_session, "me", engine="iquant")
    # iquant 不参与键鼠互斥，不需要 ack
    assert _check_keyboard_conflict(db_session, me, {}, False) is None
