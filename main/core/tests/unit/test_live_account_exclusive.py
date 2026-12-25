"""C1 引擎独占 / C2 账户独占 / 会话上限 / 建会话软校验（A1、2026-11-16）。

全部用两行会话数据 + mock，不启动真实引擎、不连交易通道。
"""
from datetime import datetime, timedelta

from core.models import LiveSession
from core.services import live_service as svc
from core.services.live_service import (
    MAX_ACTIVE_LIVE_SESSIONS,
    _check_account_conflict,
    _check_channel_conflict,
    _occupied_sessions,
    create_session,
    resolve_account_key,
    start_session,
)


def _mk(db, name="s", *, engine="tdx", status="stopped", account_key=None,
        started_at=None, stopped_at=None):
    row = LiveSession(
        name=name, mode="simulation", engine=engine, status=status,
        execution_mode="alert", account_key=account_key,
        started_at=started_at, stopped_at=stopped_at,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# C2 账户键解析三态：桥 /ping → config → 降级 engine:<key>
# ---------------------------------------------------------------------------

def test_resolve_account_key_bridge_ping(monkeypatch):
    dispatcher = type("D", (), {"last_ping": {"account": "410038214257"}})()
    monkeypatch.setattr(svc, "load_config", lambda: {})
    assert resolve_account_key("iquant", dispatcher) == (
        "iquant:410038214257", "bridge")


def test_resolve_account_key_config_fallback(monkeypatch):
    monkeypatch.setattr(svc, "load_config", lambda: {
        "iquant_bridge": {"account_id": "410038214257"},
    })
    assert resolve_account_key("iquant", None) == (
        "iquant:410038214257", "config")


def test_resolve_account_key_degraded(monkeypatch):
    monkeypatch.setattr(svc, "load_config", lambda: {})
    monkeypatch.setattr(svc, "tq_trade_config", lambda: {})
    assert resolve_account_key("tdx") == ("engine:tdx", "degraded")
    assert resolve_account_key("goldminer", None) == (
        "engine:goldminer", "degraded")


def test_resolve_account_key_tdx_uses_configured_account(monkeypatch):
    """tdx 填了资金账号 → 账户键落到真实账户（TQ 读不回账号，只能靠配置）。"""
    monkeypatch.setattr(svc, "tq_trade_config",
                        lambda: {"account": "11297321"})
    assert resolve_account_key("tdx") == ("tdx:11297321", "config")


# ---------------------------------------------------------------------------
# C1 引擎独占 409 结构
# ---------------------------------------------------------------------------

def test_engine_conflict_returns_409_with_occupied_by(db_session):
    peer = _mk(db_session, "peer", engine="tdx", status="running",
               started_at=datetime.now())
    me = _mk(db_session, "me", engine="tdx")
    err = _check_channel_conflict(db_session, me, {})
    assert err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "engine_exclusive"
    assert err[2]["occupied_by"]["session_id"] == peer.id


# ---------------------------------------------------------------------------
# C2 混合引擎同账户互斥
# ---------------------------------------------------------------------------

def test_account_conflict_across_engines(db_session):
    peer = _mk(db_session, "peer", engine="tdx", status="running",
               account_key="shared:8888", started_at=datetime.now())
    me = _mk(db_session, "me", engine="ths")
    err = _check_account_conflict(db_session, me, {}, "shared:8888")
    assert err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "account_exclusive"
    assert err[2]["occupied_by"]["session_id"] == peer.id


def test_account_conflict_ignores_different_account(db_session):
    _mk(db_session, "peer", engine="tdx", status="running",
        account_key="tdx:111", started_at=datetime.now())
    me = _mk(db_session, "me", engine="ths")
    assert _check_account_conflict(db_session, me, {}, "ths:222") is None


# ---------------------------------------------------------------------------
# H：账户键降级 → 独占 fail-closed（2026-12-23）
# ---------------------------------------------------------------------------

def test_degraded_key_blocks_second_session_fail_closed(db_session):
    """两队引擎各自降级成不同键（tdx / iquant），仍要拦住——旧实现会放行并行。"""
    peer = _mk(db_session, "peer", engine="tdx", status="running",
               account_key="engine:tdx", started_at=datetime.now())
    me = _mk(db_session, "me", engine="iquant")
    err = _check_account_conflict(db_session, me, {}, "engine:iquant")
    assert err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "account_exclusive_degraded"
    assert err[2]["account_key_source"] == "degraded"
    assert err[2]["occupied_by"]["session_id"] == peer.id
    assert "fail-closed" in err[1]


def test_degraded_key_blocks_even_when_peer_key_differs(db_session):
    """对端账户键已明确（tdx:111），本会话降级 → 无法证明不同账户，同样拦。"""
    _mk(db_session, "peer", engine="tdx", status="running",
        account_key="tdx:111", started_at=datetime.now())
    me = _mk(db_session, "me", engine="ths")
    err = _check_account_conflict(db_session, me, {}, "engine:ths")
    assert err is not None and err[2]["rule"] == "account_exclusive_degraded"


def test_degraded_key_allowed_when_alone(db_session):
    """没有其它运行中会话时，降级键不阻断自己启动（只提示）。"""
    me = _mk(db_session, "me", engine="tdx")
    assert _check_account_conflict(db_session, me, {}, "engine:tdx") is None


def test_start_session_records_degraded_event_and_warning(db_session):
    """启动横幅 + 决策事件都要明示降级原因（不静默降级后并行）。"""
    from core.models import LiveDecisionEvent
    from core.services.live_service import _account_key_guard

    peer = _mk(db_session, "peer", engine="tdx", status="running",
               account_key="tdx:111", started_at=datetime.now())
    me = _mk(db_session, "me", engine="ths")

    conflict, warning = _account_key_guard(
        db_session, me, {}, "engine:ths", "degraded", False)

    assert conflict is not None and conflict[0] == 409
    assert conflict[2]["rule"] == "account_exclusive_degraded"
    assert warning and "fail-closed" in warning          # 启动横幅文案
    evs = db_session.query(LiveDecisionEvent).filter_by(
        gate="account_key", action="degraded").all()
    assert evs and "fail-closed" in (evs[0].message or "")
    assert peer.id in [conflict[2]["occupied_by"]["session_id"]]


def test_account_key_guard_shadow_skips_and_no_peer_passes(db_session):
    """影子模式不校验；无其它运行中会话时降级只提示不拦。"""
    from core.services.live_service import _account_key_guard

    me = _mk(db_session, "me", engine="tdx")
    conflict, warning = _account_key_guard(
        db_session, me, {}, "engine:tdx", "degraded", True)
    assert conflict is None and warning is None

    conflict, warning = _account_key_guard(
        db_session, me, {}, "engine:tdx", "degraded", False)
    assert conflict is None and warning            # 有提示、不阻断


def test_degraded_warning_names_where_to_fill_tdx_account(db_session):
    """降级横幅必须说清「填哪个字段、在哪填」，不能只说「补齐账户配置」。

    tdx 的根因就是 config.tq_trade.account 留空（TQ 读不回资金账号），所以文案
    要指到「系统配置 → 通达信 TQ 通道 → 资金账号」，且 fail-closed 语义不变。
    """
    from core.services.live_service import _account_key_guard

    me = _mk(db_session, "me", engine="tdx")
    conflict, warning = _account_key_guard(
        db_session, me, {}, "engine:tdx", "degraded", False)

    assert conflict is None                       # 无其它运行中会话 → 不阻断
    assert warning and "fail-closed" in warning   # 降级仍按 fail-closed 明示
    assert "config.tq_trade.account" in warning
    assert "系统配置" in warning and "通达信 TQ 通道" in warning


def test_degraded_conflict_message_names_tdx_account_field(db_session):
    """被 fail-closed 拦下时，409 文案同样要指到具体字段。"""
    peer = _mk(db_session, "peer", engine="tdx", status="running",
               account_key="tdx:111", started_at=datetime.now())
    me = _mk(db_session, "me", engine="tdx")

    err = _check_account_conflict(db_session, me, {}, "engine:tdx")

    assert err is not None and err[0] == 409
    assert err[2]["rule"] == "account_exclusive_degraded"
    assert "fail-closed" in err[1]
    assert "config.tq_trade.account" in err[1]
    assert peer.id == err[2]["occupied_by"]["session_id"]


# ---------------------------------------------------------------------------
# stopping 计入占用 / 120s 僵尸释放
# ---------------------------------------------------------------------------

def test_stopping_session_counts_as_occupied(db_session):
    peer = _mk(db_session, "peer", engine="tdx", status="stopping",
               started_at=datetime.now(), stopped_at=datetime.now())
    me = _mk(db_session, "me", engine="tdx")
    assert peer.id in _occupied_sessions(db_session, {}, me.id)


def test_stale_stopping_released_after_120s(db_session):
    peer = _mk(db_session, "peer", engine="tdx", status="stopping",
               started_at=datetime.now() - timedelta(seconds=200),
               stopped_at=datetime.now() - timedelta(seconds=121))
    me = _mk(db_session, "me", engine="tdx")
    occupied = _occupied_sessions(db_session, {}, me.id)
    assert peer.id not in occupied
    db_session.refresh(peer)
    assert peer.status == "stopped"


# ---------------------------------------------------------------------------
# A1 会话总量硬上限
# ---------------------------------------------------------------------------

def test_start_session_rejects_fifth_active_session(db_session):
    for idx, eng in enumerate(("tdx", "ths", "iquant", "goldminer")):
        _mk(db_session, "p%d" % idx, engine=eng, status="running",
            started_at=datetime.now())
    me = _mk(db_session, "me", engine="tdx")
    engine, session, err = start_session(
        db_session, me.id, {}, "simulation")
    assert engine is None and session is not None and err is not None
    assert err[0] == 409
    assert err[2]["rule"] == "session_limit"
    assert err[2]["limit"] == MAX_ACTIVE_LIVE_SESSIONS
    assert len(err[2]["occupied_by"]) == MAX_ACTIVE_LIVE_SESSIONS


def test_start_session_limit_not_triggered_at_three(db_session):
    for idx, eng in enumerate(("tdx", "ths", "iquant")):
        _mk(db_session, "p%d" % idx, engine=eng, status="running",
            started_at=datetime.now())
    me = _mk(db_session, "me", engine="goldminer")
    # 未到上限：应继续进入 C1 校验（此处无同引擎占用，返回的下一个门是空池 503）
    engine, session, err = start_session(
        db_session, me.id, {}, "simulation")
    assert engine is None
    assert err is not None and err[0] != 409


# ---------------------------------------------------------------------------
# A1 建会话软校验（warnings，不阻断）
# ---------------------------------------------------------------------------

def test_create_session_returns_warning_when_engine_occupied(db_session):
    _mk(db_session, "peer", engine="tdx", status="running",
        started_at=datetime.now())
    out = create_session(db_session, {
        "name": "new", "engine": "tdx", "portfolio_ids": [],
    }, "simulation")
    assert out["warnings"]
    assert "启动前需先停止" in out["warnings"][0]
    assert out["status"] == "stopped"


def test_create_session_no_warning_when_engine_free(db_session):
    out = create_session(db_session, {
        "name": "new", "engine": "iquant", "portfolio_ids": [],
    }, "simulation")
    assert out["warnings"] == []
