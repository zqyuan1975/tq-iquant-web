"""缠论订单生命周期守护测试（chan_order_worker）。

柜台边界用桩 dispatcher（绝不触真实柜台）；状态码语义与主链状态机对齐：
56全成 / 53部撤 / 54全撤 / 57废单 / 48~52、55在途。时间全部注入（UTC）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


def _make_submitted(db, *, order_ref="BRIDGE123", code="000001",
                    signal_type="OPEN", qty=1000, entry=10.0,
                    attempts=0, submitted_min_ago=0, engine="tdx_tq"):
    from core.models import ChanOrderSheet
    from datetime import datetime as dt
    snap = {
        "quantity": qty,
        "entry_price": entry,
        "execution_mode": "live",
        "discipline_computed": {"entry_price": entry},
    }
    r = ChanOrderSheet(
        trade_date=dt.utcnow().date(), code=code, name="平安银行",
        signal_name="CHAN_B2", signal_type=signal_type,
        status="submitted", engine=engine,
        snapshot=json.dumps(snap, ensure_ascii=False),
        order_ref=order_ref,
        submitted_at=dt.utcnow() - timedelta(minutes=submitted_min_ago),
        requote_attempts=attempts,
    )
    db.add(r)
    db.commit()
    return r


class FakeDispatcher:
    """桩柜台：query_orders 返回预置行；place_order 记录委托并返回新 ref。"""

    def __init__(self, rows=None, deals=None, cancel_ok=True, place_ref="REQUOTE1"):
        self.rows = rows or []
        self.deals = deals or []
        self.cancel_ok = cancel_ok
        self.place_ref = place_ref
        self.placed = []
        self.cancelled = []

    def query_orders(self, order_id=None):
        return self.rows

    def query_deals(self, order_id=None):
        return self.deals

    def cancel_order(self, order_ref, stock_code=""):
        self.cancelled.append((order_ref, stock_code))
        return self.cancel_ok

    def place_order(self, order, price_type=None):
        self.placed.append((order, price_type))
        return self.place_ref


def _row(status=50, ref="BRIDGE123", code="000001", direction=48,
         volume=1000, filled=0, price=10.0):
    return {"order_ref": ref, "instrument": code, "direction": direction,
            "volume": volume, "filled_volume": filled, "traded_volume": filled,
            "price": price, "status": status, "insert_fabricated": False}


def test_full_fill_backfills_sheet(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db)
    d = FakeDispatcher(rows=[_row(status=56, filled=1000, price=10.05)],
                       deals=[{"volume": 600, "price": 10.04},
                              {"volume": 400, "price": 10.06}])
    action = process_sheet(db, r, d)
    assert action == "filled"
    assert r.status == "filled" and int(r.filled_qty) == 1000
    assert abs(float(r.filled_price) - 10.048) < 1e-6   # 600×10.04+400×10.06 加权


def test_partial_cancel_backfills_filled_part_only(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, qty=1000)
    d = FakeDispatcher(rows=[_row(status=53, filled=500, price=10.0)])
    action = process_sheet(db, r, d)
    assert action == "filled_partial"
    assert r.status == "filled" and int(r.filled_qty) == 500
    assert "余量 500 股未自动追价" in (r.note or "")
    # 部成后撤不自动追价（安全优先）
    assert not d.placed


def test_cancel_then_requote_updates_ref_and_price(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, entry=10.0, qty=1000)
    d = FakeDispatcher(rows=[_row(status=54, filled=0, price=10.0)],
                       place_ref="REQUOTE1")
    action = process_sheet(db, r, d)
    assert action == "requote"
    assert r.status == "submitted"
    assert int(r.requote_attempts) == 1
    assert str(r.order_ref) == "REQUOTE1"
    # 买入追价 = 入场价 + 1 tick（0.01）；桩未实现 supports_price_type → 桥语义
    # 的显式 price_type 不下发（tdx place_order(order) 无该参数，与真实 TDX 一致）
    placed_order, price_type = d.placed[0]
    assert float(placed_order.price) == pytest.approx(10.01)
    assert r.submitted_at is not None


def test_sell_requote_ticks_down(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, signal_type="CLOSE", entry=10.0)
    d = FakeDispatcher(rows=[_row(status=54, direction=49, filled=0)],
                       place_ref="R2")
    action = process_sheet(db, r, d)
    assert action == "requote"
    placed_order, _ = d.placed[0]
    assert float(placed_order.price) == pytest.approx(9.99)


def test_live_session_gate_covers_restart_takeover():
    """在途单守护只在交易日交易时段动柜台；重启后由下一交易时段接手。"""
    from core.chan.chan_order_worker import in_live_session
    assert in_live_session(datetime(2026, 11, 30, 14, 30)) is True
    assert in_live_session(datetime(2026, 11, 30, 9, 20)) is False
    assert in_live_session(datetime(2026, 11, 30, 15, 6)) is False
    assert in_live_session(datetime(2026, 11, 30, 20, 0)) is False
    assert in_live_session(datetime(2026, 11, 29, 10, 0)) is False   # 周日


def test_requote_chases_from_last_order_price(db):
    """追价基准 = 上一笔实际挂价（±1 tick 递进），不是计划入场价。

    分钟级交易里行情走过入场价后，按入场价重挂只会原价反复报单、永不成交。
    """
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, entry=10.0, qty=1000)
    snap = json.loads(r.snapshot)
    snap["last_order_price"] = 10.05
    r.snapshot = json.dumps(snap)
    db.commit()
    d = FakeDispatcher(rows=[_row(status=54, filled=0)], place_ref="R3")
    assert process_sheet(db, r, d) == "requote"
    placed_order, _ = d.placed[0]
    assert float(placed_order.price) == pytest.approx(10.06)
    assert json.loads(r.snapshot)["last_order_price"] == pytest.approx(10.06)


def test_requote_exhausted_converges_canceled(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, attempts=2)
    d = FakeDispatcher(rows=[_row(status=54, filled=0)])
    action = process_sheet(db, r, d)
    assert action == "canceled_exhausted"
    assert r.status == "canceled"
    assert not d.placed


def test_active_past_timeout_sends_cancel(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, submitted_min_ago=5)   # > 180s
    d = FakeDispatcher(rows=[_row(status=50)], cancel_ok=True)
    action = process_sheet(db, r, d)
    assert action == "cancel_sent"
    assert d.cancelled and d.cancelled[0] == ("BRIDGE123", "000001")
    assert r.status == "submitted"


def test_active_within_timeout_waits(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, submitted_min_ago=1)
    d = FakeDispatcher(rows=[_row(status=50)])
    assert process_sheet(db, r, d) == "waiting"
    assert r.status == "submitted"
    assert not d.cancelled


def test_unmatched_row_past_timeout_converges_canceled(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db, submitted_min_ago=5)
    d = FakeDispatcher(rows=[])                    # 柜台查无此单
    action = process_sheet(db, r, d)
    assert action == "canceled_unmatched"
    assert r.status == "canceled"
    assert "人工核对" in (r.note or "")
    assert not d.placed                            # 查无此单不追价，绝不重复报


def test_counter_rejected_status(db):
    from core.chan.chan_order_worker import process_sheet
    r = _make_submitted(db)
    d = FakeDispatcher(rows=[_row(status=57, filled=0)])
    action = process_sheet(db, r, d)
    assert action == "rejected"
    assert r.status == "rejected"
    assert "废单" in (r.note or "")


def test_ths_receipt_rejected_consumed_immediately(db):
    from core.chan.chan_order_worker import process_sheet

    class FakeThs(FakeDispatcher):
        execute_mode = "file_builtin"

        def __init__(self, rows):
            super().__init__(rows=rows)
            self._receipts = [{"order_id": "ENQ1", "status": "rejected",
                               "error": "模拟执行器拒单"}]

        def execution_receipts(self):
            return self._receipts

    r = _make_submitted(db, order_ref="ENQ1", engine="ths_ui")
    d = FakeThs(rows=[])
    action = process_sheet(db, r, d)
    assert action == "rejected"
    assert r.status == "rejected"
    assert "模拟执行器拒单" in (r.note or "")


def test_ths_receipt_accepted_stamps_broker_ref(db):
    from core.chan.chan_order_worker import process_sheet

    class FakeThs(FakeDispatcher):
        execute_mode = "file_builtin"

        def __init__(self, rows):
            super().__init__(rows=rows)
            self._receipts = [{"order_id": "ENQ1", "status": "accepted",
                               "ref": "C12345", "final_qty": 1000}]

        def execution_receipts(self):
            return self._receipts

    r = _make_submitted(db, order_ref="ENQ1", engine="ths_ui")
    d = FakeThs(rows=[_row(status=56, ref="ENQ1", filled=1000, price=10.02)])
    action = process_sheet(db, r, d)
    assert action == "filled"
    assert str(r.broker_order_id) == "C12345"
