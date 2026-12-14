"""基准重置时按资金份额比例重算存量顺延买单（2026-12-14）。

用户诉求：收盘后按柜台 100 万重置基准，但重置前已生成的存量 deferred 单
仍按旧账本（如 30 万）定量。新增显式选项 recalc_deferred=True，把这些单按
「新份额 / 旧份额」比例缩放，使存量单与新信号、与回测口径对齐。

锁定口径：
- 默认关：不传 recalc_deferred 时行为逐字不变（只打 baseline_version 留痕）；
- 只重算 BUY 且 signal_type ∈ {OPEN, ADD}，卖出/止损/减仓一律不动；
- 新量 = orig_quantity（首次重算锚点）× 新份额 / 旧份额，整手向下取整；
- 幂等：重复重置始终基于 orig_quantity 重算，不连乘放大；
- 双写：DB LiveOrder.quantity + 内存 OrderEvent.quantity（按 _deferred_row_id）；
- 审计：每笔写一条 LiveDecisionEvent（gate=capital_baseline_recalc）；
- 未运行会话（engines 无引擎）：只改 DB 行，行为一致。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import json

from core.models import (
    Base, LiveAccountSnapshot, LiveBaselineReset, LiveCashFlow, LiveDecisionEvent,
    LiveOrder, LiveSession, LiveSessionPortfolio, PortfolioStrategy,
)
from core.services import live_service as svc

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import pytest


_NOW = datetime(2026, 12, 14, 15, 30)


class _Cal:
    def is_trading_day(self, d):  # noqa: ARG002
        return True


def _freeze(monkeypatch, now=_NOW):
    monkeypatch.setattr(svc, "now_shanghai", lambda: now)
    monkeypatch.setattr(svc, "_baseline_reset_calendar", lambda: _Cal())


def _db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _setup(db, caps=(300000.0,), *, baseline=None):
    row = LiveSession(
        name="s", mode="simulation", engine="tdx", status="running",
        execution_mode="alert", live_capital=baseline, baseline_value=baseline,
        baseline_version=0,
        baseline_set_at=(datetime(2026, 12, 14, 9, 0) if baseline is not None else None),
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
    db.add(LiveAccountSnapshot(
        live_session_id=row.id, engine="tdx", captured_at=_NOW,
        total_asset=Decimal("1000000.00"), available_cash=Decimal("1000000.00")))
    db.commit()
    return row


def _port(pid, cash, initial, holdings=0):
    acct = SimpleNamespace(
        initial_capital=Decimal(str(initial)), cash=Decimal(str(cash)))
    rm = SimpleNamespace(peak_value=None, prev_close_value=None,
                         _last_bar_total_value=None, _last_bar_date=None)
    return SimpleNamespace(
        portfolio_id=pid, account=acct, risk_manager=rm, strategies=[],
        risk_equity=lambda: acct.cash + Decimal(str(holdings)),
        current_value=lambda: acct.cash + Decimal(str(holdings)),
        _holdings_value=lambda: Decimal(str(holdings)),
    )


def _engine(ports, deferred=None):
    # 内存顺延队列：每项带 _deferred_row_id，模拟内存 OrderEvent.quantity
    return SimpleNamespace(
        portfolios=ports, _equity_deviation_warned=True,
        _signal_bar_deferred=(deferred if deferred is not None else []),
    )


def _order(db, session, *, pid=1, qty=800, price="9.80",
           trade="BUY", sig="OPEN", status="deferred"):
    o = LiveOrder(
        live_session_id=session.id, portfolio_strategy_id=pid, strategy_id=9,
        stock_code="600000.SH", trade_type=trade, order_type="limit",
        signal_type=sig, quantity=qty, price=Decimal(price), status=status)
    db.add(o)
    db.commit()
    return o


# ---------------------------------------------------------------- 红灯测试

def test_default_off_leaves_quantity_unchanged(monkeypatch):
    """默认关（不传 recalc_deferred）：数量逐字不变，只打版本留痕。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])
    o = _order(db, session)

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng})

    assert ok_flag is True, data
    db.refresh(o)
    assert o.quantity == 800
    assert o.orig_quantity == 800
    assert o.baseline_version == 1
    assert db.query(LiveDecisionEvent).filter(
        LiveDecisionEvent.gate == "capital_baseline_recalc").count() == 0
    db.close()


def test_recalc_scales_buy_open_by_share_ratio(monkeypatch):
    """开启重算：单组合 30 万→100 万，800 股 × (100/30) = 2666 股（整手向下）。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])
    o = _order(db, session, qty=800)  # 800 股 @9.80 ≈ 7840 元（30万×10%量级）

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng}, recalc_deferred=True)

    assert ok_flag is True, data
    db.refresh(o)
    # 新份额 1000000 / 旧份额 300000 = 3.3333；800×3.3333=2666.67 → 2600（百股整手）
    assert o.quantity == 2600
    assert o.orig_quantity == 800, "orig_quantity 保留原始量作幂等锚点"
    assert o.baseline_version == 1
    # 审计事件
    ev = (db.query(LiveDecisionEvent)
          .filter(LiveDecisionEvent.gate == "capital_baseline_recalc").one())
    assert ev.requested_qty == 800
    assert ev.final_qty == 2600
    db.close()


def test_recalc_idempotent_on_second_reset(monkeypatch):
    """幂等：第二次重置到 200 万，仍基于 orig_quantity=800 算，不连乘。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])
    o = _order(db, session, qty=800)

    # 第一次：30万 → 100万（份额比 3.333）
    ok_flag, _ = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng}, recalc_deferred=True)
    assert ok_flag is True
    db.refresh(o)
    assert o.quantity == 2600
    # 端口径：把账本同步到 100 万（模拟 reset 后运行中账本）
    port.account.cash = Decimal("1000000.00")
    port.account.initial_capital = Decimal("1000000.00")

    # 第二次：100万 → 200万，柜台资产快照改为 200 万
    snap = db.query(LiveAccountSnapshot).one()
    snap.total_asset = Decimal("2000000.00")
    snap.available_cash = Decimal("2000000.00")
    db.commit()
    ok_flag, _ = svc.reset_baseline_from_account(
        db, session.id, value=2000000, engines={session.id: eng},
        recalc_deferred=True)
    assert ok_flag is True
    db.refresh(o)
    # 以 orig_quantity=800 为锚，新份额/旧份额 = 200万/100万 = 2 → 1600（不是 2600×2）
    assert o.quantity == 1600
    assert o.orig_quantity == 800
    db.close()


def test_recalc_only_buy_open_add(monkeypatch):
    """只重算 BUY+OPEN/ADD；卖出、STOP_LOSS、REDUCE 一律不动。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])
    buy_open = _order(db, session, qty=800, trade="BUY", sig="OPEN")
    buy_add = _order(db, session, qty=600, trade="BUY", sig="ADD")
    sell = _order(db, session, qty=500, trade="SELL", sig="CLOSE")
    stop = _order(db, session, qty=400, trade="SELL", sig="STOP_LOSS")
    reduce_ = _order(db, session, qty=300, trade="SELL", sig="REDUCE")

    ok_flag, _ = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng}, recalc_deferred=True)
    assert ok_flag is True

    db.refresh(buy_open)
    db.refresh(buy_add)
    db.refresh(sell)
    db.refresh(stop)
    db.refresh(reduce_)
    assert buy_open.quantity == 2600
    assert buy_add.quantity == 2000   # 600 × 3.3333 = 2000
    assert sell.quantity == 500
    assert stop.quantity == 400
    assert reduce_.quantity == 300
    db.close()


def test_recalc_updates_in_memory_order_quantity(monkeypatch):
    """双写：内存 OrderEvent.quantity 同步更新（放行读内存单）。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db)
    port = _port(1, "300000.00", "300000.00")
    o = _order(db, session, qty=800)
    mem = SimpleNamespace(_deferred_row_id=o.id, quantity=800)
    eng = _engine([port], deferred=[mem])

    ok_flag, _ = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng}, recalc_deferred=True)
    assert ok_flag is True
    assert mem.quantity == 2600, "内存单数量必须同步，否则放行仍读旧量"
    db.close()


def test_recalc_multi_portfolio_split_by_weight(monkeypatch):
    """多组合：按各组合权重份额缩放，不互相串用份额。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(100000.0, 200000.0), baseline=None)
    p1 = _port(1, "100000.00", "100000.00")
    p2 = _port(2, "200000.00", "200000.00")
    eng = _engine([p1, p2])
    o1 = _order(db, session, pid=1, qty=301)
    o2 = _order(db, session, pid=2, qty=601)

    ok_flag, _ = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng}, recalc_deferred=True)
    assert ok_flag is True
    db.refresh(o1)
    db.refresh(o2)
    # 组合1 份额 333333.33 / 旧 100000 = 3.3333 → 301×3.3333≈1003 → 1000（整手）
    # 组合2 份额 666666.67 / 旧 200000 = 3.3333 → 601×3.3333≈2003 → 2000
    assert o1.quantity == 1000
    assert o2.quantity == 2000
    db.close()


def test_recalc_no_engine_only_db(monkeypatch):
    """未运行会话：只改 DB 行，不报错，行为闭环。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, baseline=Decimal("300000.00"))
    o = _order(db, session, qty=800)

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, recalc_deferred=True)
    assert ok_flag is True, data
    db.refresh(o)
    # 无运行中账本 → 用会话旧基准切分；单组合 30万→100万，份额比 3.333
    assert o.quantity == 2600
    db.close()


def test_recalc_no_engine_multi_uses_same_old_base(monkeypatch):
    """多组合未运行：所有组合共用同一份重置前旧基准，不被首次调用改写。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(100000.0, 200000.0), baseline=Decimal("300000.00"))
    o1 = _order(db, session, pid=1, qty=301)
    o2 = _order(db, session, pid=2, qty=601)

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, recalc_deferred=True)
    assert ok_flag is True, data
    db.refresh(o1)
    db.refresh(o2)
    # 旧基准 30万按权重切 = 10万/20万；新 100万 = 33.33万/66.67万；份额比均 3.333
    assert o1.quantity == 1000
    assert o2.quantity == 2000
    db.close()
