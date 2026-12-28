# -*- coding: utf-8 -*-
"""长耗时库任务维护闸覆盖范围：宽库构建 / 看板自动刷新 / 备份 / 增量回测。

2026-12-28 冒烟实测：首次启动补跑时，selection_wide_build 与
board_auto_refresh 同时批量写 SQLite，5s busy_timeout 触发
``database is locked``，宽库构建 failed 且看板 1d/30m 轨道异常。
根因是二者未纳入既有的 ``MAINTENANCE_GATE``，本用例锁定统一互斥口径。
"""
from datetime import datetime

import pytest

from core.db import MAINTENANCE_GATE
from core.selection import wide_build
from core.services import board_auto_refresh
from core.services import board_service as board_svc

WIDE_NOW = datetime(2026, 11, 24, 16, 30)   # 交易日盘后补跑时点
BOARD_NOW = datetime(2026, 11, 24, 16, 5)


@pytest.fixture
def session_factory():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from core.models import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


def _wide_scheduler(monkeypatch, session_factory, run_calls, now=WIDE_NOW):
    monkeypatch.setattr(wide_build, "read_state", lambda: {})
    monkeypatch.setattr(wide_build.store, "done_batches", lambda db, rid: set())
    monkeypatch.setattr(wide_build.SelectionWideBuildScheduler,
                        "deliver_selection", lambda self, as_of: {"delivered": 0})
    cfg = {"selection_wide_build": {
        "enabled": True, "daily_at": "15:30",
        "retry_slots": ["15:45", "16:15", "16:45"],
    }}
    from core.tq import gate
    monkeypatch.setattr(gate, "is_trading_day", lambda d: True)
    return wide_build.SelectionWideBuildScheduler(
        cfg_provider=lambda: cfg,
        session_factory=session_factory,
        now_fn=lambda: now,
    )


def _board_scheduler(session_factory, run_calls, notifies, now=BOARD_NOW):
    cfg = {"investment_board": {"auto_refresh": {
        "enabled": True, "times": ["16:00"], "period": "1d", "scope": "all",
        "times_30m": ["16:00"], "scope_30m": "industries",
        "retry_partial": False, "retry_cooldown_minutes": 5,
    }}}

    def run_fn(trigger, period, scope, as_of):
        run_calls.append((trigger, period, scope))
        return {"status": "ok"}

    return board_auto_refresh.BoardAutoRefreshScheduler(
        cfg_provider=lambda: cfg,
        session_factory=session_factory,
        run_fn=run_fn,
        notify_fn=lambda *args: notifies.append(args),
        policy_fn=lambda: {"p2_allowed": True, "window": "after_close"},
        is_trading_day_fn=lambda d: True,
        now_fn=lambda: now,
    )


def test_maintenance_gate_blocks_other_long_running_tasks():
    """维护闸为非重入 Lock：持闸期间任何其它维护任务（含同线程）都抢不到。"""
    assert MAINTENANCE_GATE.acquire(blocking=False)
    try:
        assert not MAINTENANCE_GATE.acquire(blocking=False)
    finally:
        MAINTENANCE_GATE.release()
    assert MAINTENANCE_GATE.acquire(blocking=False)
    MAINTENANCE_GATE.release()


def test_wide_build_skips_when_maintenance_gate_held(monkeypatch, session_factory):
    calls = []
    sched = _wide_scheduler(monkeypatch, session_factory, calls)
    monkeypatch.setattr(
        wide_build, "run_build",
        lambda **kw: (calls.append(kw) or {"status": "succeeded"}))
    assert MAINTENANCE_GATE.acquire(blocking=False)
    try:
        assert sched.maybe_run() is None
        assert calls == []
        assert not wide_build.build_running()
    finally:
        MAINTENANCE_GATE.release()
    # 闸门释放后下一轮可正常执行
    assert (sched.maybe_run() or {}).get("status") == "succeeded"
    assert len(calls) == 1
    assert not wide_build.build_running()


def test_board_refresh_skips_when_maintenance_gate_held(session_factory):
    calls, notifies = [], []
    sched = _board_scheduler(session_factory, calls, notifies)
    assert MAINTENANCE_GATE.acquire(blocking=False)
    try:
        assert sched.maybe_run() == []
        assert calls == []
        assert notifies == []
        assert not board_svc.REFRESH_LOCK.locked()
    finally:
        MAINTENANCE_GATE.release()
    result = sched.maybe_run()
    assert len(result) == 2 and all(r["status"] == "ok" for r in result)
    assert len(calls) == 2
    assert not board_svc.REFRESH_LOCK.locked()


def test_wide_and_board_mutually_exclusive(monkeypatch, session_factory):
    """宽库构建持闸期间，看板自动刷新必须跳过；释放后看板恢复。"""
    wide_calls, board_calls, notifies = [], [], []
    wide = _wide_scheduler(monkeypatch, session_factory, wide_calls)
    board = _board_scheduler(session_factory, board_calls, notifies)

    def fake_run_build(**kw):
        wide_calls.append(kw)
        board.maybe_run()   # 宽库仍持闸时看板必须跳过
        return {"status": "succeeded"}

    monkeypatch.setattr(wide_build, "run_build", fake_run_build)
    out = wide.maybe_run()
    assert (out or {}).get("status") == "succeeded"
    assert len(wide_calls) == 1
    assert board_calls == []
    # 闸门已由两处 finally 正确释放
    assert MAINTENANCE_GATE.acquire(blocking=False)
    MAINTENANCE_GATE.release()
    assert len(board.maybe_run()) == 2
    assert len(board_calls) == 2


def test_api_manual_entries_respect_maintenance_gate():
    """手工/API 触发宽库构建与看板刷新同样受维护闸保护，不启动后台线程。"""
    from core.api import investment_board as board_api
    from core.api import selection as sel_api

    assert MAINTENANCE_GATE.acquire(blocking=False)
    try:
        out = sel_api.warehouse_build(sel_api.WarehouseBuildReq(mode="incremental"))
        assert out["data"]["status"] == "busy"
        assert out["data"]["reason"] == "maintenance_gate_busy"
        assert not wide_build.build_running()
        out2 = board_api.post_refresh(board_api.RefreshReq(), db=None)
        assert out2["code"] == 409
        assert not board_svc.REFRESH_LOCK.locked()
    finally:
        MAINTENANCE_GATE.release()
