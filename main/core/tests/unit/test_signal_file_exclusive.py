"""P1-5 预警文件独占闭环（2026-12-25）。

背景：创建/编辑会话时只校验「当时是否已有 running/stopping 会话消费同一预警
文件」；两个 stopped 会话可以先后用同一 ``signal_file_path`` 创建，真正启动时
占用方才确定，旧实现不再校验 → 两个会话同时消费同一文件，同一预警被重复下单。

覆盖：
  1. 创建冲突 → 专用异常（API 层 409），不再是裸 ValueError(500)；
  2. 两个 stopped 会话同文件：先启动者成功，后启动者 409（带冲突会话 id）；
  3. ``allow_shared_signal_file=true`` → 放行（只告警）；
  4. API 创建走 409 body-code，错误体与编辑路径一致（同一文案）。
"""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.api import live as live_api
from core.models import (
    Base, Formula, FormulaSignal, LiveSession, LiveSessionPortfolio,
    PortfolioStrategy, StockPool, StockPoolStock, Strategy,
)
from core.services import live_service

_SIGNAL = "D:/tdx/T0002/signals/alert_000300.txt"


def _factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed(db, sid: int, *, status: str = "stopped",
          signal_file_path: str = _SIGNAL, name: str = "",
          allow_shared: bool = False):
    """一条最小可启动会话：非空股票池 + 公式 + 组合 + 策略。"""
    db.add(LiveSession(id=sid, name=name or ("s%d" % sid), mode="simulation",
                       status=status, engine="tdx", execution_mode="alert",
                       signal_file_path=signal_file_path,
                       allow_shared_signal_file=(True if allow_shared else None)))
    pool = StockPool(code="P%d" % sid, name="p")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ"))
    formula = Formula(id=sid, name="momentum%d" % sid, content="C")
    db.add(formula)
    db.flush()
    db.add(FormulaSignal(formula_id=formula.id, signal_name="buy",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=sid, name="p%d" % sid, stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.add(LiveSessionPortfolio(session_id=sid,
                                portfolio_strategy_id=port.id))
    db.add(Strategy(id=sid, portfolio_id=port.id, name="s%d" % sid,
                    formula_id=formula.id, period="1d", role="master",
                    signal_frequency="1d"))
    db.commit()


class _FakeAlertDispatcher:
    channel = "alert"
    supports_remark = False
    supports_batch_quote = True

    def __init__(self, **kwargs):
        self.last_error = ""

    def heartbeat(self):
        return True

    def query_calendar(self):
        return []

    def query_quote(self, code, period="1m", count=10):
        return []

    def close(self):
        pass


@pytest.fixture
def start_env(monkeypatch):
    """隔离通道/账户/公式预检：本文件的用例只验证预警文件独占。"""
    monkeypatch.setattr(live_service, "AlertDataDispatcher", _FakeAlertDispatcher)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    monkeypatch.setattr(live_service, "_smoke_formula_outputs",
                        lambda *a, **kw: None)
    monkeypatch.setattr(live_service, "_check_channel_conflict",
                        lambda *a, **kw: None)
    monkeypatch.setattr(live_service, "_account_key_guard",
                        lambda *a, **kw: (None, None))
    monkeypatch.setattr(live_service, "apply_pending_changes",
                        lambda *a, **kw: None)
    monkeypatch.setattr(
        live_service, "compute_params_drift", lambda *a, **kw: {"drifted": False})
    return monkeypatch


def _mark_running(db, sid: int) -> None:
    """模拟路由「注册 + status=running 落库」；丢弃 start_session 未提交字段。"""
    db.rollback()
    db.execute(text("update live_sessions set status='running' where id=:i"),
               {"i": sid})
    db.commit()


def test_start_rejects_second_session_on_same_signal_file(start_env):
    """两个 stopped 会话同文件：先启动者成功，后启动者 409（带冲突会话 id）。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, name="first")
    _seed(db, 2, name="second")

    engine1, _s1, err1 = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert err1 is None and engine1 is not None      # 先启动者成功
    _mark_running(db, 1)

    engine2, sess2, err2 = live_service.start_session(
        db, 2, {}, "simulation", db_session_factory=factory)
    assert engine2 is None
    assert err2 is not None
    assert err2[0] == 409
    assert "预警文件独占" in err2[1] and "first" in err2[1]
    payload = err2[2]
    assert payload["rule"] == "signal_file_exclusive"
    assert payload["conflict_session_id"] == 1
    assert payload["signal_file_path"] == _SIGNAL
    assert sess2.id == 2 and sess2.status == "stopped"
    db.close()


def test_start_allows_shared_signal_file_with_ack(start_env):
    """显式二次确认 allow_shared_signal_file=true → 放行（只落 WARNING）。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, name="first")
    _seed(db, 2, name="second")
    engine1, _s1, err1 = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert err1 is None and engine1 is not None
    _mark_running(db, 1)

    engine2, _s2, err2 = live_service.start_session(
        db, 2, {}, "simulation", db_session_factory=factory,
        allow_shared_signal_file=True)
    assert err2 is None and engine2 is not None
    db.close()


def test_start_reads_persisted_allow_shared_flag(start_env):
    """落库的 allow_shared_signal_file=True：重启（含开机自启，无请求体）也放行。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, name="first")
    _seed(db, 2, name="second", allow_shared=True)
    engine1, _s1, err1 = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert err1 is None and engine1 is not None
    _mark_running(db, 1)

    # 不带任何 ack 参数（等价于开机自启的 {} 请求体）→ 已落库的确认生效
    engine2, _s2, err2 = live_service.start_session(
        db, 2, {}, "simulation", db_session_factory=factory)
    assert err2 is None and engine2 is not None
    db.close()


def test_start_rejects_when_persisted_flag_not_set(start_env):
    """未置该列（NULL=未确认）的会话仍按旧口径 409 被拒。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, name="first")
    _seed(db, 2, name="second")            # allow_shared_signal_file 为 NULL
    engine1, _s1, err1 = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert err1 is None and engine1 is not None
    _mark_running(db, 1)

    engine2, _s2, err2 = live_service.start_session(
        db, 2, {}, "simulation", db_session_factory=factory)
    assert engine2 is None and err2 is not None and err2[0] == 409
    assert err2[2]["rule"] == "signal_file_exclusive"
    db.close()


def test_create_and_edit_persist_allow_shared_flag():
    """创建/编辑带 allow_shared_signal_file 时落库（True），取消确认写回 NULL。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, status="running")
    created = live_service.create_session(
        db, {"name": "shared", "engine": "tdx",
             "signal_file_path": _SIGNAL,
             "allow_shared_signal_file": True}, "simulation")
    sid = created["id"]
    row = db.query(LiveSession).filter(LiveSession.id == sid).one()
    assert row.allow_shared_signal_file is True

    ok, _ = live_service.update_session(
        db, sid, {"allow_shared_signal_file": False}, {})
    assert ok
    db.expire_all()
    row = db.query(LiveSession).filter(LiveSession.id == sid).one()
    assert row.allow_shared_signal_file is None
    db.close()


def test_start_without_signal_file_keeps_old_behavior(start_env):
    """未启用外部信号（路径为空）→ 不做任何独占校验，行为与改前一致。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, name="first", signal_file_path=None)
    _seed(db, 2, name="second", signal_file_path=None)
    engine1, _s1, err1 = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert err1 is None and engine1 is not None
    _mark_running(db, 1)
    engine2, _s2, err2 = live_service.start_session(
        db, 2, {}, "simulation", db_session_factory=factory)
    assert err2 is None and engine2 is not None
    db.close()


def test_create_session_conflict_raises_dedicated_error():
    """服务层创建冲突 → SessionSignalFileConflict（不是裸 ValueError）。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, status="running")
    with pytest.raises(live_service.SessionSignalFileConflict) as exc:
        live_service.create_session(
            db, {"name": "dup", "engine": "tdx",
                 "signal_file_path": _SIGNAL}, "simulation")
    assert "预警文件独占" in str(exc.value)
    db.close()


def test_api_create_session_conflict_returns_409():
    """API 创建冲突 → 409 body-code（此前漏成 500），文案与编辑路径一致。"""
    factory = _factory()
    db = factory()
    _seed(db, 1, status="running", name="keeper")
    _seed(db, 2, name="second")

    # 编辑路径文案（同一条 signal_file_path 的 409）
    edit = live_api.update_session(2, {"signal_file_path": _SIGNAL}, db)
    assert edit["code"] == 409

    resp = live_api.create_session(
        {"name": "dup", "mode": "simulation", "engine": "tdx",
         "signal_file_path": _SIGNAL}, db)
    assert resp["code"] == 409
    assert "预警文件独占" in resp["message"]
    assert resp["message"] == edit["message"]      # 错误体与编辑路径一致
    db.close()
