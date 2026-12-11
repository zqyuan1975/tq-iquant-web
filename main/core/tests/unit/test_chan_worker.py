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
    base = NOW_UTC
    snap = {
        "quantity": qty,
        "entry_price": entry,
        "execution_mode": "live",
        "discipline_computed": {"entry_price": entry},
    }
    r = ChanOrderSheet(
        trade_date=base.date(), code=code, name="平安银行",
        signal_name="CHAN_B2", signal_type=signal_type,
        status="submitted", engine=engine,
        snapshot=json.dumps(snap, ensure_ascii=False),
        order_ref=order_ref,
        submitted_at=base - timedelta(minutes=submitted_min_ago),
        requote_attempts=attempts,
    )
    db.add(r)
    db.commit()
    return r


# 所有用例注入同一 UTC 时刻（上海 10:30）：14:50 放弃时点是墙钟判据，
# 若不注入，用例结果会随运行时刻漂移（收盘后跑必然走撤单分支）。
NOW_UTC = datetime(2026, 5, 18, 2, 30)


def _run(db, r, d):
    """以固定上海时间推进订单生命周期（等价于盘中 10:30 的一次轮询）。"""
    from core.chan.chan_order_worker import process_sheet

    return process_sheet(db, r, d, now=NOW_UTC)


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


def test_existing_ref_miss_never_falls_back_to_same_shape_order(db):
    """有委托号时精确未命中即未匹配，不得误绑同代码/方向/数量的其他单。"""
    from core.chan.chan_order_worker import _match_row

    r = _make_submitted(db, order_ref="BRIDGE123", qty=1000)
    other = _row(status=56, ref="OTHER", filled=1000)
    assert _match_row([other], r, qty_expected=1000) is None


def test_full_fill_backfills_sheet(db):
    r = _make_submitted(db)
    d = FakeDispatcher(rows=[_row(status=56, filled=1000, price=10.05)],
                       deals=[{"order_ref": "BRIDGE123", "volume": 600, "price": 10.04},
                              {"order_ref": "OTHER", "volume": 5000, "price": 88.8},
                              {"order_id": "BRIDGE123", "volume": 400, "price": 10.06}])
    action = _run(db, r, d)
    assert action == "filled"
    assert r.status == "filled" and int(r.filled_qty) == 1000
    assert abs(float(r.filled_price) - 10.048) < 1e-6   # 600×10.04+400×10.06 加权


def test_legacy_sheet_without_ref_uses_limit_price_not_book_average(db):
    """无委托号（legacy 通达信）→ 用委托价回填，不拿全账户成交换算均价。

    回归（2026-12-10 审计）：旧实现 `query_deals()` 不带参返回当日所有成交，
    600股别的票 + 本单成交会被一起加权，污染持仓成本与止盈止损基准。
    """
    r = _make_submitted(db, order_ref="", qty=1000, entry=10.0)
    d = FakeDispatcher(rows=[_row(status=56, filled=1000, price=10.0)],
                       deals=[{"volume": 5000, "price": 88.8},   # 其它标的的成交
                              {"volume": 1000, "price": 10.02}])
    action = _run(db, r, d)
    assert action == "filled"
    assert int(r.filled_qty) == 1000
    assert float(r.filled_price) == pytest.approx(10.0), "混算全账户成交价"


def test_partial_cancel_backfills_filled_part_only(db):
    r = _make_submitted(db, qty=1000)
    d = FakeDispatcher(rows=[_row(status=53, filled=500, price=10.0)])
    action = _run(db, r, d)
    assert action == "filled_partial"
    assert r.status == "filled" and int(r.filled_qty) == 500
    assert "余量 500 股未自动追价" in (r.note or "")
    # 部成后撤不自动追价（安全优先）
    assert not d.placed


def test_cancel_then_requote_updates_ref_and_price(db):
    r = _make_submitted(db, entry=10.0, qty=1000)
    d = FakeDispatcher(rows=[_row(status=54, filled=0, price=10.0)],
                       place_ref="REQUOTE1")
    action = _run(db, r, d)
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
    r = _make_submitted(db, signal_type="CLOSE", entry=10.0)
    d = FakeDispatcher(rows=[_row(status=54, direction=49, filled=0)],
                       place_ref="R2")
    action = _run(db, r, d)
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
    r = _make_submitted(db, entry=10.0, qty=1000)
    snap = json.loads(r.snapshot)
    snap["last_order_price"] = 10.05
    r.snapshot = json.dumps(snap)
    db.commit()
    d = FakeDispatcher(rows=[_row(status=54, filled=0)], place_ref="R3")
    assert _run(db, r, d) == "requote"
    placed_order, _ = d.placed[0]
    assert float(placed_order.price) == pytest.approx(10.06)
    assert json.loads(r.snapshot)["last_order_price"] == pytest.approx(10.06)


def test_requote_exhausted_converges_canceled(db):
    r = _make_submitted(db, attempts=2)
    d = FakeDispatcher(rows=[_row(status=54, filled=0)])
    action = _run(db, r, d)
    assert action == "canceled_exhausted"
    assert r.status == "canceled"
    assert not d.placed


def test_active_past_timeout_sends_cancel(db):
    r = _make_submitted(db, submitted_min_ago=5)   # > 180s
    d = FakeDispatcher(rows=[_row(status=50)], cancel_ok=True)
    action = _run(db, r, d)
    assert action == "cancel_sent"
    assert d.cancelled and d.cancelled[0] == ("BRIDGE123", "000001")
    assert r.status == "submitted"


def test_active_within_timeout_waits(db):
    r = _make_submitted(db, submitted_min_ago=1)
    d = FakeDispatcher(rows=[_row(status=50)])
    assert _run(db, r, d) == "waiting"
    assert r.status == "submitted"
    assert not d.cancelled


def test_unmatched_row_past_timeout_converges_canceled(db):
    r = _make_submitted(db, submitted_min_ago=5)
    d = FakeDispatcher(rows=[])                    # 柜台查无此单
    action = _run(db, r, d)
    assert action == "canceled_unmatched"
    assert r.status == "canceled"
    assert "人工核对" in (r.note or "")
    assert not d.placed                            # 查无此单不追价，绝不重复报


def test_counter_rejected_status(db):
    r = _make_submitted(db)
    d = FakeDispatcher(rows=[_row(status=57, filled=0)])
    action = _run(db, r, d)
    assert action == "rejected"
    assert r.status == "rejected"
    assert "废单" in (r.note or "")


def test_ths_receipt_rejected_consumed_immediately(db):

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
    action = _run(db, r, d)
    assert action == "rejected"
    assert r.status == "rejected"
    assert "模拟执行器拒单" in (r.note or "")


def test_ths_receipt_accepted_stamps_broker_ref(db):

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
    action = _run(db, r, d)
    assert action == "filled"
    assert str(r.broker_order_id) == "C12345"
