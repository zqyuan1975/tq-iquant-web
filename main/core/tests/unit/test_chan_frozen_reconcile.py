"""frozen 核销回归（2026-12-09）。

覆盖：① 柜台全成 → filled 且持仓纳入；② 部成后撤只回填已成交部分；
     ③ 委托表无单/废单 → 须二次确认才 canceled；④ 柜台仍在途 → 保持 frozen；
     ⑤ /deals 交叉校验防持仓漏计；⑥ 非交易时段不碰柜台；
     ⑦ 不开 frozen→submitted；⑧ 手工回执入口拒绝 frozen。

全部用桩与临时库，不连柜台、不触发 TQ。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'frozen.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    from core.models import ChanAuditLog  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _in_session(monkeypatch):
    """核销默认在交易时段；非交易时段用例单独覆盖。"""
    from core.chan import chan_order_worker as worker
    monkeypatch.setattr(worker, "in_live_session", lambda now=None: True)


class _Disp:
    """柜台桩：query_orders / query_deals 返回预设行，并记录调用。"""

    def __init__(self, orders=None, deals=None, fail_orders=False):
        self.orders = list(orders or [])
        self.deals = list(deals or [])
        self.fail_orders = fail_orders
        self.calls = []

    def query_orders(self):
        self.calls.append("orders")
        if self.fail_orders:
            raise RuntimeError("柜台断线")
        return self.orders

    def query_deals(self, ref=None):
        self.calls.append("deals")
        return self.deals


def _frozen_sheet(db, *, code="000333", qty=1000, price=10.0, ref="R1",
                  engine="tdx_tq", day=None, note=None):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(
        trade_date=day or date(2026, 11, 30), code=code, name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="frozen",
        engine=engine, order_ref=ref, note=note,
        snapshot=json.dumps({"quantity": qty, "entry_price": price,
                             "execution_mode": "live"}, ensure_ascii=False))
    db.add(r)
    db.commit()
    return r


def _row(*, status, filled=0, price=10.0, ref="R1", code="000333", volume=1000):
    return {"order_ref": ref, "instrument": code, "direction": 48,
            "volume": volume, "filled_volume": filled,
            "price": price, "status": status}


def _deal(*, qty, price=10.0, ref="R1"):
    return {"order_ref": ref, "volume": qty, "price": price}


def test_frozen_all_filled_reconciles_to_filled_and_enters_positions(db):
    """柜台全成 → filled；持仓聚合纳入该单（防 canceled 漏计）。"""
    from core.chan import chan_execution_service as execution
    from core.chan import chan_holdings_service as holdings
    r = _frozen_sheet(db)
    d = _Disp(orders=[_row(status=56, filled=1000, price=10.2)])

    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d, operator="测试")

    assert res["ok"] is True and res["outcome"] == "filled"
    assert res["status"] == "filled" and res["filled_qty"] == 1000
    db.refresh(r)
    assert r.status == "filled" and float(r.filled_price) == pytest.approx(10.2)
    assert "冻结单核销" in (r.note or "")
    pos = holdings._positions_from_filled(db, date(2026, 12, 1))
    assert any(p["code"] == "000333" for p in pos)


def test_frozen_partial_canceled_backfills_only_filled_part(db):
    """部成后撤 → 只回填已成交部分，余量不追价且写进备注。"""
    from core.chan import chan_execution_service as execution
    r = _frozen_sheet(db, qty=1000)
    d = _Disp(orders=[_row(status=53, filled=400, price=10.1)],
              deals=[_deal(qty=400, price=10.1)])

    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d)

    assert res["ok"] is True and res["outcome"] == "filled"
    db.refresh(r)
    assert r.status == "filled" and r.filled_qty == 400
    assert "部成后撤" in (r.note or "")


def test_frozen_no_order_needs_confirm_then_canceled(db):
    """委托表查无此单：首次只返回 needs_confirm 不改状态；确认后才 canceled。"""
    from core.chan import chan_execution_service as execution
    r = _frozen_sheet(db)
    d = _Disp(orders=[])

    first = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d)
    assert first["ok"] is True and first["outcome"] == "needs_confirm"
    assert first["status"] == "frozen"
    db.refresh(r)
    assert r.status == "frozen"

    second = execution.reconcile_frozen_sheet(
        r.id, db, dispatcher=d, confirm=True, operator="复核人")
    assert second["ok"] is True and second["outcome"] == "canceled"
    db.refresh(r)
    assert r.status == "canceled"
    assert "柜台查无此单" in (r.note or "")


def test_frozen_rejected_sheet_needs_confirm(db):
    """柜台废单（57）同样须二次确认，不能自动撤销。"""
    from core.chan import chan_execution_service as execution
    r = _frozen_sheet(db)
    d = _Disp(orders=[_row(status=57)])

    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d)
    assert res["outcome"] == "needs_confirm" and "废单" in res["reason"]
    db.refresh(r)
    assert r.status == "frozen"


def test_frozen_still_active_keeps_frozen_and_audits(db):
    """柜台仍在途（55 部成）→ 保持 frozen，不自动撤、不回填。"""
    from core.chan import chan_execution_service as execution
    from core.chan import chan_audit
    r = _frozen_sheet(db)
    d = _Disp(orders=[_row(status=55, filled=300)])

    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d)

    assert res["ok"] is True and res["outcome"] == "still_active"
    assert res["status"] == "frozen"
    db.refresh(r)
    assert r.status == "frozen" and r.filled_qty is None
    actions = [a["action"] for a in chan_audit.list_recent(db, limit=20)]
    assert "frozen_reconcile" in actions


def test_frozen_deals_crosscheck_prevents_position_loss(db):
    """orders 查不到但 /deals 有成交 → 走回填，绝不误撤造成持仓漏计。"""
    from core.chan import chan_execution_service as execution
    from core.chan import chan_holdings_service as holdings
    r = _frozen_sheet(db)
    d = _Disp(orders=[], deals=[_deal(qty=700, price=10.3)])

    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=d, confirm=True)

    assert res["ok"] is True and res["outcome"] == "filled"
    assert res["status"] == "filled" and res["filled_qty"] == 700
    db.refresh(r)
    assert r.status == "filled"
    pos = holdings._positions_from_filled(db, date(2026, 12, 1))
    assert any(p["code"] == "000333" for p in pos)
    assert "orders" in d.calls and "deals" in d.calls


def test_frozen_outside_session_never_touches_broker(db, monkeypatch):
    """非交易时段返回提示，不建 dispatcher、不查柜台。"""
    from core.chan import chan_execution_service as execution
    from core.chan import chan_order_worker as worker
    monkeypatch.setattr(worker, "in_live_session", lambda now=None: False)
    r = _frozen_sheet(db)
    d = _Disp()

    res = execution.reconcile_frozen_sheet(
        r.id, db, dispatcher=d, now=datetime(2026, 12, 9, 3, 0))

    assert res["ok"] is False and res["outcome"] == "outside_session"
    assert d.calls == []
    db.refresh(r)
    assert r.status == "frozen"


def test_frozen_state_machine_has_only_two_outgoing_edges(db):
    """frozen 只开放 filled / canceled，绝不开放 submitted（会重复挂单）。"""
    from core.chan.chan_execution_service import VALID_TRANSITIONS
    assert VALID_TRANSITIONS["frozen"] == {"filled", "canceled"}
    assert "submitted" not in VALID_TRANSITIONS["frozen"]


def test_manual_fill_api_rejects_frozen_sheet(db):
    """手工回执入口拒绝 frozen，防绕过柜台核对直接改状态。"""
    from core.api import chan as chan_api
    r = _frozen_sheet(db)
    res = chan_api.sheet_fill(
        r.id, {"filled_qty": 1000, "filled_price": 10.0}, db)
    assert res["code"] == 409
    db.refresh(r)
    assert r.status == "frozen"


def test_reconcile_rejects_non_frozen_sheet(db):
    """非 frozen 单不可走核销入口（避免误操作已成交/已撤销单）。"""
    from core.chan import chan_execution_service as execution
    r = _frozen_sheet(db)
    r.status = "submitted"
    db.commit()
    res = execution.reconcile_frozen_sheet(r.id, db, dispatcher=_Disp())
    assert res["ok"] is False and res["code"] == 409
