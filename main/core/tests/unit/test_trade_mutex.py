"""交易互斥闸（trade_mutex）测试：分档矩阵 + 双向拦截 + 竞态 + 跨进程 UI 闸。

口径（2026-11-30 用户决策）：互斥按「是否占用鼠键桌面」分档——
tdx/ths 键鼠档全平台唯一（平台实盘会话与缠论实盘执行共用同一套鼠标键盘，
必须双向互斥）；掘金/QMT 桥档按引擎各自独占，且与键鼠档并行。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'trade_mutex.db'}",
        connect_args={"check_same_thread": False},
    )
    from core.models import Base
    import core.models  # noqa: F401 — 触发全部建表元数据
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture(autouse=True)
def _clean_reservations():
    from core.services import trade_mutex as mutex
    mutex.reset()
    yield
    mutex.reset()


def _live_session(db, engine, name="会话", status="running"):
    from core.models import LiveSession
    row = LiveSession(name=name, mode="live", status=status, engine=engine,
                      execution_mode="auto")
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _chan_sheet(db, engine="tdx_tq", status="submitted", mode="live", qty=500):
    from core.models import ChanOrderSheet
    snap = {"quantity": qty, "execution_mode": mode, "entry_price": 9.5}
    row = ChanOrderSheet(
        trade_date=date(2026, 11, 28), code="000333", name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status=status,
        engine=engine, snapshot=json.dumps(snap, ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---------------- ① 分档映射 ----------------

def test_tier_mapping():
    from core.services import trade_mutex as mutex
    assert mutex.tier_of("tdx") == mutex.TIER_KEYBOARD
    assert mutex.tier_of("tdx_tq") == mutex.TIER_KEYBOARD
    assert mutex.tier_of("ths") == mutex.TIER_KEYBOARD
    assert mutex.tier_of("ths_ui") == mutex.TIER_KEYBOARD
    assert mutex.tier_of("iquant") == mutex.TIER_BRIDGE
    assert mutex.tier_of("goldminer") == mutex.TIER_BRIDGE
    # 未知/空引擎按键鼠档（会话 engine 为 NULL 时回退默认引擎 tdx，宁可多拦）
    assert mutex.tier_of("") == mutex.TIER_KEYBOARD
    assert mutex.tier_of("qmt") == mutex.TIER_KEYBOARD
    assert mutex.normalize_engine("tdx_tq") == "tdx"
    assert mutex.normalize_engine("THS_UI") == "ths"


# ---------------- ② 占位互斥矩阵 ----------------

def test_keyboard_reservation_is_exclusive():
    from core.services import trade_mutex as mutex
    token = mutex.reserve("chan:1", mutex.TIER_KEYBOARD, "tdx_tq")
    with pytest.raises(mutex.TradeGateBusy) as ei:
        mutex.reserve("live:2", mutex.TIER_KEYBOARD, "ths")
    assert ei.value.rule == "trade_mutex"
    assert ei.value.payload["held_by"]["owner"] == "chan:1"
    assert "键鼠档" in ei.value.message
    mutex.release(token)
    again = mutex.reserve("live:2", mutex.TIER_KEYBOARD, "ths")
    mutex.release(again)
    assert mutex.active_reservations() == []


def test_bridge_parallel_with_keyboard_and_other_bridge():
    from core.services import trade_mutex as mutex
    kb = mutex.reserve("live:1", mutex.TIER_KEYBOARD, "tdx")
    qmt = mutex.reserve("live:2", mutex.TIER_BRIDGE, "iquant")
    gold = mutex.reserve("live:3", mutex.TIER_BRIDGE, "goldminer")
    # 同引擎桥档独占：第二个 iquant 被拒（同终端同账户）
    with pytest.raises(mutex.TradeGateBusy) as ei:
        mutex.reserve("live:4", mutex.TIER_BRIDGE, "iquant")
    assert ei.value.payload["held_by"]["engine"] == "iquant"
    for token in (kb, qmt, gold):
        mutex.release(token)
    # 反向顺序同样允许（桥先占，键鼠后占）
    qmt = mutex.reserve("live:5", mutex.TIER_BRIDGE, "iquant")
    kb = mutex.reserve("live:6", mutex.TIER_KEYBOARD, "ths")
    mutex.release(qmt)
    mutex.release(kb)


def test_reservation_ttl_releases_stale_holder(monkeypatch):
    from core.services import trade_mutex as mutex
    monkeypatch.setattr(mutex, "RESERVATION_TTL_SECONDS", 0.05)
    mutex.reserve("chan:9", mutex.TIER_KEYBOARD, "tdx")
    time.sleep(0.15)
    token = mutex.reserve("live:9", mutex.TIER_KEYBOARD, "ths")
    assert token
    mutex.release(token)


def test_concurrent_reserve_has_single_winner():
    """两个入口同时进闸：锁内判定 ⇒ 恰好一个拿到占位（无双重通过）。"""
    from core.services import trade_mutex as mutex
    barrier = threading.Barrier(2)
    results = []

    def _slow_check():
        # 在闸内故意放慢，放大「双方都检查过」的窗口——若判定与占位不同步就会双赢
        time.sleep(0.08)
        return None

    def _worker(owner):
        try:
            barrier.wait(timeout=5)
            token = mutex.reserve(owner, mutex.TIER_KEYBOARD, "tdx",
                                  db_check=_slow_check, note=owner)
            results.append((owner, "ok", token))
        except mutex.TradeGateBusy:
            results.append((owner, "busy", None))

    threads = [threading.Thread(target=_worker, args=(f"entry:{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r[1] for r in results) == ["busy", "ok"], results
    for owner, state, token in results:
        if state == "ok":
            mutex.release(token)


# ---------------- ③ DB 事实判定（双向） ----------------

def test_live_session_conflict_tiering(db):
    from core.services import trade_mutex as mutex
    assert mutex.live_session_conflict(db, mutex.TIER_KEYBOARD, "ths_ui") is None
    _live_session(db, "tdx", "主链tdx")
    assert mutex.live_session_conflict(db, mutex.TIER_KEYBOARD, "ths_ui") is not None
    # 桥档不受键鼠档占用影响
    assert mutex.live_session_conflict(db, mutex.TIER_BRIDGE, "iquant") is None
    _live_session(db, "iquant", "主链qmt")
    assert mutex.live_session_conflict(db, mutex.TIER_BRIDGE, "iquant") is not None
    # 不同桥引擎互不影响
    assert mutex.live_session_conflict(db, mutex.TIER_BRIDGE, "goldminer") is None


def test_live_session_conflict_ignores_shadow(db):
    from core.services import trade_mutex as mutex
    from core.models import LiveSession
    row = LiveSession(name="影子", mode="live", status="running", engine="tdx",
                      execution_mode="shadow")
    db.add(row)
    db.commit()
    assert mutex.live_session_conflict(db, mutex.TIER_KEYBOARD, "ths") is None


def test_chan_live_conflict_tiering(db):
    from core.services import trade_mutex as mutex
    assert mutex.chan_live_conflict(db, mutex.TIER_KEYBOARD, "ths") is None
    _chan_sheet(db, "tdx_tq")
    assert mutex.chan_live_conflict(db, mutex.TIER_KEYBOARD, "ths") is not None
    # 键鼠档在途不阻塞桥档（各用各的资源）
    assert mutex.chan_live_conflict(db, mutex.TIER_BRIDGE, "iquant") is None
    # 桥档在途只拦同引擎
    _chan_sheet(db, "iquant")
    assert mutex.chan_live_conflict(db, mutex.TIER_BRIDGE, "iquant") is not None
    assert mutex.chan_live_conflict(db, mutex.TIER_BRIDGE, "goldminer") is None


def test_chan_live_conflict_ignores_simulation(db):
    from core.services import trade_mutex as mutex
    _chan_sheet(db, "tdx_tq", mode="simulation")
    assert mutex.chan_live_conflict(db, mutex.TIER_KEYBOARD, "tdx") is None


# ---------------- ④ 缠论入口：分档拦截 ----------------

def _approved_sheet(db, engine="tdx_tq"):
    return _chan_sheet(db, engine=engine, status="approved")


def test_execute_live_blocked_by_keyboard_session_only(db):
    from core.chan.chan_execution_service import execute_sheet
    from core.services import trade_mutex as mutex

    _live_session(db, "tdx", "主链tdx")
    sheet = _approved_sheet(db, "tdx_tq")
    out = execute_sheet(sheet.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and out["rule"] == "trade_mutex"
    assert "键鼠档" in out["error"]
    assert mutex.active_reservations() == []          # 拦截不留占位
    db.refresh(sheet)
    assert "交易互斥拦截" in str(sheet.note or "")

    # 桥档缠论（QMT）与键鼠档会话并行：只会在纪律输入处失败，不是互斥
    sheet2 = _approved_sheet(db, "iquant")
    out2 = execute_sheet(sheet2.id, db, engine="iquant", mode="live")
    assert out2["ok"] is False
    assert "交易互斥" not in str(out2.get("error"))
    assert mutex.active_reservations() == []


def test_execute_live_keyboard_allowed_when_only_bridge_session_runs(db):
    from core.chan.chan_execution_service import execute_sheet
    from core.services import trade_mutex as mutex

    _live_session(db, "iquant", "主链qmt")
    sheet = _approved_sheet(db, "tdx_tq")
    out = execute_sheet(sheet.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False
    assert "交易互斥" not in str(out.get("error"))   # 已通过互斥闸
    assert mutex.active_reservations() == []

    # 缠论 QMT 真单 vs 平台 QMT 会话：同引擎桥档 → 互斥
    sheet2 = _approved_sheet(db, "iquant")
    out2 = execute_sheet(sheet2.id, db, engine="iquant", mode="live")
    assert out2["ok"] is False and out2["rule"] == "trade_mutex"
    assert "桥档" in out2["error"]


# ---------------- ⑤ 平台入口：分档拦截 + 占位释放 ----------------

@pytest.fixture
def _no_security(monkeypatch):
    import core.services.security_guard as guard
    monkeypatch.setattr(guard, "security_preflight", lambda db=None: None)


def test_start_session_blocked_by_chan_keyboard_inflight(db, _no_security):
    from core.services import live_service as svc
    from core.services import trade_mutex as mutex
    from core.models import LiveDecisionEvent

    _chan_sheet(db, "tdx_tq")
    row = _live_session(db, "tdx", "主链tdx", status="stopped")
    engine, session, err = svc.start_session(db, row.id, {}, "live")
    assert engine is None and err is not None
    assert err[0] == 409 and err[2]["rule"] == "trade_mutex"
    assert "键鼠档" in err[1]
    assert mutex.active_reservations() == []        # 失败路径不残留占位
    db.expire_all()
    events = (db.query(LiveDecisionEvent)
              .filter(LiveDecisionEvent.live_session_id == row.id,
                      LiveDecisionEvent.gate == "trade_mutex").all())
    assert events and events[0].action == "block"


def test_start_session_allows_chan_bridge_inflight_for_keyboard_session(db, _no_security):
    from core.services import live_service as svc
    from core.services import trade_mutex as mutex

    _chan_sheet(db, "iquant")
    row = _live_session(db, "tdx", "主链tdx", status="stopped")
    engine, session, err = svc.start_session(db, row.id, {}, "live")
    assert err is not None
    assert err[0] != 409 or err[2].get("rule") != "trade_mutex"
    assert "交易互斥" not in str(err[1])
    assert mutex.active_reservations() == []        # 后续失败也释放占位


def test_release_start_guard_releases_token():
    from core.services import live_service as svc
    from core.services import trade_mutex as mutex

    token = mutex.reserve("live:42", mutex.TIER_KEYBOARD, "tdx")

    class _Engine:
        pass

    engine = _Engine()
    engine._trade_mutex_token = token
    svc.release_start_guard(engine)
    assert mutex.active_reservations() == []
    assert engine._trade_mutex_token is None
    svc.release_start_guard(engine)                 # 幂等
    svc.release_start_guard(None)


# ---------------- ⑥ 引擎自身：跨进程 UI 自动化闸 ----------------

@pytest.mark.skipif(os.name != "nt", reason="Windows 命名互斥体才有的跨进程语义")
def test_ui_gate_cross_instance_exclusive():
    from core.engine.live.win_dialog_scope import _UIGate
    name = "Local\\TQ_test_ui_gate_%d" % os.getpid()
    gate_a = _UIGate(name)
    gate_b = _UIGate(name)
    assert gate_a.acquire() is True
    got = []

    def _other():
        got.append(gate_b.acquire(timeout=0.2))

    thread = threading.Thread(target=_other)
    thread.start()
    thread.join()
    assert got == [False], got                 # 另一个实例（模拟另一进程）被挡
    gate_a.release()
    assert gate_b.acquire(timeout=2.0) is True  # 释放后可得
    gate_b.release()


@pytest.mark.skipif(os.name != "nt", reason="Windows 命名互斥体才有的跨进程语义")
def test_ui_gate_reentrant_same_thread():
    from core.engine.live.win_dialog_scope import _UIGate
    name = "Local\\TQ_test_ui_gate_re_%d" % os.getpid()
    gate = _UIGate(name)
    assert gate.acquire() is True
    assert gate.acquire() is True               # 可重入（对应 TDX/THS 嵌套段落）
    gate.release()
    gate.release()
    with pytest.raises(RuntimeError):
        gate.release()                          # 已归零：非持有线程/未持有必须报错
