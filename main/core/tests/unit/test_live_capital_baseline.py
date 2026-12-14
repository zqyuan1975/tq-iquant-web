"""资金基准来源显式化 + 按柜台总资产重置（2026-12-01）。

覆盖：
- 未设置 live_capital → source=initial_capital、fallback=True、effective_total=各组合
  initial_capital 之和、hint 文案（前端红字横幅同源）；
- 已设置 → source=live_capital，按 initial_capital 占比切分且冻结（不随快照漂移）；
- 引擎每日一条 ``LiveDecisionEvent(gate=capital_baseline, action=fallback)``，同日不重复；
- ``reset_baseline_from_account``：取柜台总资产（不是可用现金）、只缩不放、
  一次操作 baseline_version 只 +1、顺延单数量不重算（只打版本留痕）；
- 盘中重置 → 403；无快照且探测不到 → 400。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.live_engine import LiveEngine
from core.models import (
    Base, LiveAccountSnapshot, LiveDecisionEvent, LiveOrder, LiveSession,
    LiveSessionPortfolio, PortfolioStrategy,
)
from core.services import live_service as svc

_NOW = datetime(2026, 12, 1, 15, 30)


class _Cal:
    def __init__(self, trading: bool):
        self.trading = trading

    def is_trading_day(self, d):  # noqa: ARG002
        return self.trading


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _freeze(monkeypatch, *, now=_NOW, trading=True):
    monkeypatch.setattr(svc, "now_shanghai", lambda: now)
    monkeypatch.setattr(svc, "_baseline_reset_calendar", lambda: _Cal(trading))


def _mk_session(db, *, live_cap=None, caps=(100000.0, 200000.0), frozen=True):
    row = LiveSession(
        name="s", mode="simulation", engine="tdx", status="stopped",
        execution_mode="alert", live_capital=live_cap, baseline_value=live_cap,
        baseline_version=0,
        baseline_set_at=(datetime(2026, 11, 20, 15, 30)
                         if (live_cap is not None and frozen) else None),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    for idx, cap in enumerate(caps, start=1):
        db.add(PortfolioStrategy(
            id=idx, name="p%d" % idx, stock_pool_id=1,
            initial_capital=Decimal(str(cap))))
        db.add(LiveSessionPortfolio(
            session_id=row.id, portfolio_strategy_id=idx))
    db.commit()
    return row


def _mk_snapshot(db, session_id, total="263515.51", available="108513.51"):
    db.add(LiveAccountSnapshot(
        live_session_id=session_id, engine="tdx", captured_at=datetime.now(),
        total_asset=Decimal(total), available_cash=Decimal(available)))
    db.commit()


# ---------------- 1. 基准来源与生效值 ----------------

def test_fallback_reports_initial_capital_source_and_total():
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(263515.51, 0))
    data = svc.capital_baseline_status(db, session.id, session_row=session)

    assert data["source"] == "initial_capital"
    assert data["fallback"] is True
    assert data["effective_value"] is None
    assert data["effective_total"] == pytest.approx(263515.51)
    assert data["hint"] == ("资金基准未设置，当前按组合初始资金 263,515.51 执行，"
                            "仓位按此计算")
    assert [p["effective_capital"] for p in data["portfolios"]] == [
        pytest.approx(263515.51), 0.0]
    # 无存量顺延单时给出明确文案（不再用「一律不重算」的静态说法）
    assert data["deferred_recalc_notice"] == "当前无存量顺延单"
    db.close()


def _mk_deferred(db, session_id, baseline_version, *, code="600000.SH", qty=100):
    db.add(LiveOrder(
        live_session_id=session_id, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, trade_type="buy", order_type="limit", quantity=qty,
        orig_quantity=qty, status="deferred", signal_type="OPEN",
        baseline_version=baseline_version,
    ))
    db.commit()


def _set_baseline(db, session, version, set_at):
    session.baseline_version = version
    session.baseline_set_at = set_at
    db.commit()


def test_deferred_notice_flags_stale_versions():
    db = _db_factory()()
    session = _mk_session(db, live_cap=300000, caps=(300000.0,))
    _set_baseline(db, session, 2, datetime(2026, 12, 14, 21, 0))
    _mk_deferred(db, session.id, 1)

    data = svc.capital_baseline_status(db, session.id, session_row=session)
    assert data["deferred_order_count"] == 1
    assert "旧基准版本" in data["deferred_recalc_notice"]
    assert "需放弃或重跑" in data["deferred_recalc_notice"]
    db.close()


def test_deferred_notice_reports_recalc_when_audit_after_reset():
    db = _db_factory()()
    session = _mk_session(db, live_cap=1000000, caps=(1000000.0,))
    _set_baseline(db, session, 2, datetime(2026, 12, 14, 21, 57, 9))
    _mk_deferred(db, session.id, 2, qty=500)
    db.add(LiveDecisionEvent(
        live_session_id=session.id, gate="capital_baseline_recalc",
        layer="capital_gate", action="recalc",
        stock_code="600000.SH", requested_qty=100, final_qty=500,
        created_at=datetime(2026, 12, 14, 21, 57, 9)))
    db.commit()

    data = svc.capital_baseline_status(db, session.id, session_row=session)
    assert "已对齐基准 v2" in data["deferred_recalc_notice"]
    assert "按份额比重算" in data["deferred_recalc_notice"]
    db.close()


def test_deferred_notice_reports_version_only_when_no_recalc_audit():
    db = _db_factory()()
    session = _mk_session(db, live_cap=1000000, caps=(1000000.0,))
    _set_baseline(db, session, 2, datetime(2026, 12, 14, 22, 0, 13))
    _mk_deferred(db, session.id, 2, qty=500)
    # 旧一轮的重算事件在本次 baseline_set_at 之前，不能算作本轮已重算
    db.add(LiveDecisionEvent(
        live_session_id=session.id, gate="capital_baseline_recalc",
        layer="capital_gate", action="recalc",
        stock_code="600000.SH", requested_qty=100, final_qty=500,
        created_at=datetime(2026, 12, 14, 21, 57, 9)))
    db.commit()

    data = svc.capital_baseline_status(db, session.id, session_row=session)
    assert "本轮数量未变" in data["deferred_recalc_notice"]
    assert "勾选" in data["deferred_recalc_notice"]
    db.close()


def test_deferred_notice_when_baseline_never_reset():
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(200000.0,))
    _mk_deferred(db, session.id, None)
    data = svc.capital_baseline_status(db, session.id, session_row=session)
    assert "尚未重置" in data["deferred_recalc_notice"]
    db.close()


def test_filled_baseline_is_frozen_and_split_by_initial_capital():
    db = _db_factory()()
    session = _mk_session(db, live_cap=300000, caps=(100000.0, 200000.0))
    # 冻结后不再被「当前快照总资产」截断（否则重启一次账本变一个数）
    _mk_snapshot(db, session.id, total="250000.00")
    data = svc.capital_baseline_status(db, session.id, session_row=session)

    assert data["source"] == "live_capital"
    assert data["fallback"] is False
    assert data["effective_value"] == pytest.approx(300000.0)
    assert data["effective_total"] == pytest.approx(300000.0)
    assert [p["effective_capital"] for p in data["portfolios"]] == [
        pytest.approx(100000.0), pytest.approx(200000.0)]
    db.close()


def test_unfrozen_baseline_still_truncated_by_counter_total():
    """未起账（baseline_set_at=NULL）时仍按 min(填写值, 真实总资产) 截断一次。"""
    db = _db_factory()()
    session = _mk_session(db, live_cap=300000, caps=(100000.0,), frozen=False)
    _mk_snapshot(db, session.id, total="263515.51")
    data = svc.capital_baseline_status(db, session.id, session_row=session)

    assert data["source"] == "live_capital"
    assert data["fallback"] is False
    assert data["effective_value"] == pytest.approx(263515.51)
    assert data["counter_total_asset"] == pytest.approx(263515.51)
    assert data["suggested_value"] == pytest.approx(263515.51)
    db.close()


# ---------------- 2. 每日一条 fallback 决策事件 ----------------

def _engine_stub(factory, cfg):
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1)   # session_id 是读 ctx 的 property
    eng._capital_baseline = cfg
    eng._capital_baseline_notified_date = None
    eng._db_session_factory = factory
    eng.emitted = []
    eng._emit = lambda t, p: eng.emitted.append((t, p))
    return eng


def _events(db):
    return (
        db.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.gate == "capital_baseline")
        .all()
    )


def test_fallback_event_written_once_per_day():
    factory = _db_factory()
    eng = _engine_stub(factory, {"fallback": True, "effective_total": 263515.51})

    eng._maybe_notify_capital_baseline_fallback(datetime(2026, 12, 1, 9, 31))
    eng._maybe_notify_capital_baseline_fallback(datetime(2026, 12, 1, 9, 32))

    db = factory()
    rows = _events(db)
    assert len(rows) == 1
    assert rows[0].action == "fallback"
    assert rows[0].layer == "capital_gate"
    assert rows[0].actual_value == pytest.approx(263515.51)
    assert "initial_capital" in rows[0].message
    assert eng.emitted and eng.emitted[0][1]["gate"] == "capital_baseline"
    db.close()


def test_no_fallback_event_when_baseline_filled():
    factory = _db_factory()
    eng = _engine_stub(factory, {"fallback": False, "effective_total": 300000.0})

    eng._maybe_notify_capital_baseline_fallback(datetime(2026, 12, 1, 9, 31))

    db = factory()
    assert _events(db) == []
    assert eng.emitted == []
    db.close()


# ---------------- 3. 按柜台总资产重置 ----------------

def test_reset_from_account_uses_total_asset_and_bumps_version_once(monkeypatch):
    _freeze(monkeypatch)
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(100000.0, 200000.0))
    _mk_snapshot(db, session.id, total="263515.51", available="108513.51")
    order = LiveOrder(
        live_session_id=session.id, portfolio_strategy_id=1, strategy_id=9,
        stock_code="600000.SH", trade_type="BUY", order_type="limit",
        quantity=19406, price=Decimal("9.80"), status="deferred")
    db.add(order)
    db.commit()

    ok_flag, data = svc.reset_baseline_from_account(db, session.id)

    assert ok_flag is True, data
    # 基准取总资产，不是可用现金
    assert data["baseline_value"] == pytest.approx(263515.51)
    assert data["counter_total_asset"] == pytest.approx(263515.51)
    assert data["counter_total_asset_source"] == "snapshot"
    # 多组合一次人工操作 = 版本只 +1
    assert data["baseline_version"] == 1
    assert data["baseline_set_at"].startswith("2026-12-01")
    assert data["capital_baseline"]["fallback"] is False
    assert data["capital_baseline"]["source"] == "live_capital"
    db.refresh(session)
    assert session.baseline_mode == "total_asset"
    assert float(session.baseline_value) == pytest.approx(263515.51)
    # 顺延单不重算：数量/状态不动，只打基准版本留痕
    db.refresh(order)
    assert order.quantity == 19406
    assert order.status == "deferred"
    assert order.baseline_version == 1
    db.close()


def test_reset_from_account_rejects_value_above_total_asset(monkeypatch):
    _freeze(monkeypatch)
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(100000.0,))
    _mk_snapshot(db, session.id, total="263515.51")

    ok_flag, error = svc.reset_baseline_from_account(db, session.id, 400000)

    assert ok_flag is False
    assert error[0] == 400
    assert "只缩不放" in error[1]
    db.refresh(session)
    assert session.baseline_version == 0
    db.close()


def test_reset_from_account_rejected_intraday(monkeypatch):
    _freeze(monkeypatch, now=datetime(2026, 12, 1, 10, 0))
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(100000.0,))
    _mk_snapshot(db, session.id)

    ok_flag, error = svc.reset_baseline_from_account(db, session.id)

    assert ok_flag is False
    assert error[0] == 403
    db.close()


def test_reset_from_account_without_total_asset_rejected(monkeypatch):
    _freeze(monkeypatch)
    monkeypatch.setattr(
        svc, "account_preview_by_engine", lambda *a, **kw: (None, (503, "no")))
    db = _db_factory()()
    session = _mk_session(db, live_cap=None, caps=(100000.0,))

    ok_flag, error = svc.reset_baseline_from_account(db, session.id)

    assert ok_flag is False
    assert error[0] == 400
    assert "柜台总资产" in error[1]
    db.close()
