"""重置资金基准后同步运行中账本（2026-12-14 P0）。

根因：reset_baseline 只写 DB session.baseline_value + 风控锚点，未同步运行中
port.account.cash / initial_capital；而资金分配（capital_base / _strategy_fund /
_bar_equity）读的正是这两个内存值。实证：盘中回落 30 万启动 → 收盘重置 100 万
→ 16:10 新信号仍按 30 万放行。

锁定口径：
- 重置后按会话基准、以各组合 ps.initial_capital 权重切分，写回运行中账本；
- 组合总净值对齐份额（空仓 cash=份额；有持仓 cash=份额−持仓市值）；
- 只改内存，不写 live_cash_flows、不动 external_net_inflow；
- 走 reset_baseline（单组合）与 reset_baseline_from_account（整会话）两个入口；
- 未运行时（engines 无引擎）行为逐字不变。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import json

from core.models import (
    Base, LiveAccountSnapshot, LiveBaselineReset, LiveCashFlow, LiveOrder,
    LiveSession, LiveSessionPortfolio, PortfolioStrategy,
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
    """运行中组合桩：账本字段 + 风控锚点 + 按当前 cash 动态返回的净值。"""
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


def _engine(ports):
    return SimpleNamespace(
        portfolios=ports, _equity_deviation_warned=True)


def test_single_portfolio_ledger_realizes_to_full_baseline(monkeypatch):
    """单组合：盘中按 30 万起账 → 收盘重置 100 万 → 内存账本即 100 万。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(300000.0,), baseline=None)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])

    ok_flag, data = svc.reset_baseline(
        db, session.id, 1, None, engines={session.id: eng})

    assert ok_flag is True, data
    # 新信号资金分配的唯一基数：内存账本已对齐柜台总资产
    assert port.account.initial_capital == Decimal("1000000.00")
    assert port.account.cash == Decimal("1000000.00")
    # 风控锚点仍按重置前实际净值重锚（基准调整不虚增峰值/昨收，现有口径）
    link = (db.query(LiveSessionPortfolio)
            .filter_by(session_id=session.id, portfolio_strategy_id=1).one())
    state = json.loads(link.risk_state)
    assert state["peak_value"] == "300000.00"
    assert state["prev_close_value"] == "300000.00"
    # 不写现金流、不动外部净流入（账本只改内存）
    assert db.query(LiveCashFlow).count() == 0
    db.close()


def test_multi_portfolio_ledger_split_by_initial_capital_weight(monkeypatch):
    """多组合：按 ps.initial_capital 权重切分，不能每个组合都拿满 100 万。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(100000.0, 200000.0), baseline=None)
    p1 = _port(1, "100000.00", "100000.00")
    p2 = _port(2, "200000.00", "200000.00")
    eng = _engine([p1, p2])

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng})

    assert ok_flag is True, data
    assert p1.account.cash == Decimal("333333.33")
    assert p2.account.cash == Decimal("666666.67")
    assert p1.account.initial_capital == Decimal("333333.33")
    assert p2.account.initial_capital == Decimal("666666.67")
    assert p1.account.cash + p2.account.cash == Decimal("1000000.00")
    # 一次操作 baseline_version 只 +1
    db.refresh(session)
    assert session.baseline_version == 1
    db.close()


def test_ledger_cash_reserves_holdings_value(monkeypatch):
    """有持仓：cash = 份额 − 持仓市值，使组合总净值恰好等于新基准份额。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(300000.0,), baseline=None)
    port = _port(1, "150000.00", "300000.00", holdings=50000)
    eng = _engine([port])

    ok_flag, data = svc.reset_baseline(
        db, session.id, 1, None, engines={session.id: eng})

    assert ok_flag is True, data
    assert port.account.initial_capital == Decimal("1000000.00")
    # 持仓 5 万，现金补到 95 万 → total_value = 100 万
    assert port.account.cash == Decimal("950000.00")
    assert port.current_value() == Decimal("1000000.00")
    db.close()


def test_no_engine_keeps_old_behavior(monkeypatch):
    """未运行（engines 未传）：只写 DB 基准与锚点，不触碰任何账本。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(300000.0,), baseline=Decimal("300000.00"))

    ok_flag, data = svc.reset_baseline_from_account(db, session.id)

    assert ok_flag is True, data
    db.refresh(session)
    assert session.baseline_value == Decimal("1000000.00")
    assert db.query(LiveBaselineReset).count() == 1
    db.close()


def test_deferred_order_quantity_unchanged(monkeypatch):
    """存量顺延单数量不因基准重置被重算（只打版本留痕）。"""
    db = _db()
    _freeze(monkeypatch)
    session = _setup(db, caps=(300000.0,), baseline=None)
    port = _port(1, "300000.00", "300000.00")
    eng = _engine([port])
    order = LiveOrder(
        live_session_id=session.id, portfolio_strategy_id=1, strategy_id=9,
        stock_code="600000.SH", trade_type="BUY", order_type="limit",
        quantity=800, price=Decimal("9.80"), status="deferred")
    db.add(order)
    db.commit()

    ok_flag, data = svc.reset_baseline_from_account(
        db, session.id, engines={session.id: eng})

    assert ok_flag is True, data
    db.refresh(order)
    assert order.quantity == 800
    assert order.orig_quantity == 800
    assert order.baseline_version == 1
    db.close()
