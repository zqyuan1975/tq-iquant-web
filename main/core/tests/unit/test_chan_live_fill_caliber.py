"""缠论实盘成交价口径 + 弹窗填单（pending_send）单元测试（2026-12-01）。

覆盖用户定稿口径：
  - 基准价 = 14:30 那根 30 分钟 bar 收盘；买 +1 tick / 卖 −1 tick；
  - 涨跌停与价格笼子夹取；基准价缺失 fail-closed；
  - 弹窗填单落 pending_send（不是 submitted）、留 snapshot.popup/fill_caliber；
  - 人工点发送后认领 submitted；14:50 撤残留行后 canceled；撤不掉如实留原因。
"""
import json
import tempfile
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.chan import chan_fill_price
from core.chan.chan_order_worker import process_pending_send


@pytest.fixture()
def chan_db():
    td = tempfile.mkdtemp(prefix="chan_fill_test_")
    engine = create_engine(f"sqlite:///{Path(td) / 'chan.db'}")
    from core.models import (Base, ChanAuditLog, ChanOrderSheet)  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


class FakeDispatcher:
    """行情 + 涨跌停 + 笼子 + 弹窗行状态的桩（不碰真实客户端）。"""

    def __init__(self, bars=None, limit=None, cage=None, state="pending",
                 ref="", cancel_ok=False):
        self.bars = bars or []
        self.limit = limit
        self.cage = cage
        self.state = state
        self.ref = ref
        self.cancel_ok = cancel_ok
        self.cancels = 0

    # ---- 行情 ----
    def query_quote(self, code, period="30m", count=20):
        return self.bars

    def price_limit_info(self, code):
        return self.limit

    def price_cage_info(self, code, direction="buy"):
        return self.cage

    # ---- 弹窗行 ----
    def pending_row_state_of(self, code6, direction, volume, price, sent_at=None):
        return self.state

    def find_submitted_ref(self, detail):
        return self.ref

    def cancel_pending_popup(self, detail):
        self.cancels += 1
        return {"ok": self.cancel_ok, "clicks": 1 if self.cancel_ok else 0,
                "detail": "已点击取消" if self.cancel_ok else "窗口被遮挡"}


def _bar(stime: str, close: float) -> dict:
    return {"stime": stime, "open": close, "high": close, "low": close,
            "close": close, "volume": 100, "amount": close * 100}


# ---------------------------------------------------------------- 定价口径

def test_buy_price_is_1430_close_plus_one_tick():
    d = FakeDispatcher(bars=[_bar("20260701143000", 10.00)])
    out = chan_fill_price.resolve("tdx_tq", "000001", "buy", {},
                                  dispatcher=d, day="2026-07-01")
    assert out["ok"] is True
    assert out["basis_source"] == "bar_1430_close"
    assert out["basis_price"] == pytest.approx(10.00)
    assert out["price"] == pytest.approx(10.01)
    assert out["tick"] == pytest.approx(0.01)
    assert out["tick_offset"] == 1
    assert out["give_up_at"] == "14:50"
    assert out["requote_max_attempts"] == 2


def test_sell_price_is_1430_close_minus_one_tick():
    d = FakeDispatcher(bars=[_bar("20260701143000", 10.00)])
    out = chan_fill_price.resolve("tdx_tq", "000001", "sell", {},
                                  dispatcher=d, day="2026-07-01")
    assert out["ok"] is True
    assert out["price"] == pytest.approx(9.99)


def test_basis_falls_back_to_signal_price_with_source_recorded():
    """14:30 收线根缺失 → 回退 snapshot.signal_price，来源必须如实标注。"""
    d = FakeDispatcher(bars=[])
    out = chan_fill_price.resolve("tdx_tq", "000001", "buy",
                                  {"signal_price": 8.0},
                                  dispatcher=d, day="2026-07-01")
    assert out["ok"] is True
    assert out["basis_source"] == chan_fill_price.BASIS_SIGNAL
    assert out["price"] == pytest.approx(8.01)
    assert any("14:30" in n for n in out["notes"])


def test_missing_basis_rejects_order():
    out = chan_fill_price.resolve("tdx_tq", "000001", "buy", {},
                                  dispatcher=FakeDispatcher(), day="2026-07-01")
    assert out["ok"] is False and out["price"] is None
    assert "基准价" in out["reason"]


def test_buy_price_clamped_by_limit_up():
    d = FakeDispatcher(bars=[_bar("20260701143000", 10.00)],
                       limit={"limit_up": 10.01, "limit_down": 9.00,
                              "source": "quote"})
    out = chan_fill_price.resolve("tdx_tq", "000001", "buy", {},
                                  dispatcher=d, day="2026-07-01")
    assert out["ok"] is True
    # 买价 10.01 已顶到涨停，按 1 跳余量夹回 10.00
    assert out["price"] == pytest.approx(10.00)
    assert out["clamps"] and out["clamps"][0]["kind"] == "limit"


def test_buy_price_clamped_by_cage():
    d = FakeDispatcher(bars=[_bar("20260701143000", 10.00)],
                       cage={"supported": True, "base": 9.00, "base_kind": "ask1",
                             "ratio": 0.02})
    out = chan_fill_price.resolve("tdx_tq", "000001", "buy", {},
                                  dispatcher=d, day="2026-07-01")
    assert out["price"] == pytest.approx(9.18)
    assert out["clamps"] and out["clamps"][0]["kind"] == "cage"


# ---------------------------------------------------------------- pending_send

def _mk_sheet(db, status="approved", trade_date=date(2026, 7, 1), **snap_extra):
    from core.models import ChanOrderSheet
    snap = {"quantity": 1000, "execution_price": 10.01,
            "execution_mode": "live", "signal_price": 10.0}
    snap.update(snap_extra)
    r = ChanOrderSheet(trade_date=trade_date, code="000001",
                       signal_name="CHAN_B2", signal_type="OPEN",
                       status=status, engine="tdx_tq",
                       snapshot=json.dumps(snap, ensure_ascii=False))
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def test_record_pending_send_marks_state_and_audit(chan_db):
    from core.chan.chan_execution_service import _record_pending_send
    r = _mk_sheet(chan_db)
    popup = {"code": "000001", "direction": "buy", "volume": 1000,
             "price": 10.01, "sent_at": "2026-07-01T14:31:05",
             "reason": "已推送「交易信号」窗口，等待人工点『发送』"}
    out = _record_pending_send(chan_db, r, "tdx_tq", "live", "000001", "buy",
                               1000, 10.01, "bar_1430",
                               json.loads(r.snapshot), {"key": "tdx:1"},
                               popup, {"price": 10.01})
    assert out["ok"] is True and out["status"] == "pending_send"
    row = chan_db.get(type(r), r.id)
    assert row.status == "pending_send"
    snap = json.loads(row.snapshot)
    assert snap["popup"]["price"] == 10.01
    assert snap["popup_state"] == "pending_send"
    assert snap["fill_caliber"]["price"] == 10.01
    from core.models import ChanAuditLog
    audit = chan_db.query(ChanAuditLog).one()
    assert audit.action == "tdx_popup_push"


def test_pending_send_waits_when_row_still_unsent(chan_db, monkeypatch):
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="pending")
    action = process_pending_send(chan_db, r, d,
                                  now=datetime(2026, 7, 1, 14, 40))
    assert action == "waiting_manual_send"
    assert chan_db.get(type(r), r.id).status == "pending_send"
    assert "等待人工点『发送』" in (r.note or "")


def test_pending_send_claims_submitted_when_human_sent(chan_db):
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="absent", ref="W123")
    action = process_pending_send(chan_db, r, d,
                                  now=datetime(2026, 7, 1, 14, 40))
    assert action == "popup_sent"
    row = chan_db.get(type(r), r.id)
    assert row.status == "submitted" and row.order_ref == "W123"


def test_pending_send_cancels_residual_row_at_give_up(chan_db):
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="pending", cancel_ok=True)
    action = process_pending_send(chan_db, r, d,
                                  now=datetime(2026, 7, 1, 14, 51))
    assert action == "canceled_give_up"
    assert d.cancels == 1
    assert chan_db.get(type(r), r.id).status == "canceled"


def test_pending_send_cancel_failure_is_reported_not_silent(chan_db):
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="pending", cancel_ok=False)
    action = process_pending_send(chan_db, r, d,
                                  now=datetime(2026, 7, 1, 14, 51))
    assert action == "cancel_failed_manual"
    row = chan_db.get(type(r), r.id)
    assert row.status == "pending_send"
    assert "撤掉待发送行失败" in (row.note or "")


def test_requote_in_popup_mode_goes_back_to_pending_send(chan_db):
    """追价重下：弹窗填单口径下只推待发送行，不能继续按「在途」算。"""
    from core.chan.chan_order_worker import _requote_or_cancel
    r = _mk_sheet(chan_db, status="submitted", trade_date=date(2026, 7, 1))
    r.order_ref = "W-old"
    r.submitted_at = datetime(2026, 7, 1, 6, 30)
    r.requote_attempts = 0
    chan_db.commit()

    class ReqD(FakeDispatcher):
        def place_order(self, order, price_type=None):
            self.last_submit_state = "pending_send"
            self.last_pending_detail = {
                "code": "000001", "direction": "buy", "volume": 1000,
                "price": float(order.price), "sent_at": "2026-07-01T14:40:00",
            }
            return None

    snap = json.loads(r.snapshot)
    action = _requote_or_cancel(chan_db, r, ReqD(), snap,
                                datetime(2026, 7, 1, 14, 40))
    assert action == "requote_pending_send"
    row = chan_db.get(type(r), r.id)
    assert row.status == "pending_send"
    assert row.order_ref == "" and row.submitted_at is None
    assert int(row.requote_attempts) == 1
    assert json.loads(row.snapshot)["popup"]["price"] == pytest.approx(10.02)


def test_retry_refuses_to_click_when_auto_send_off(chan_db):
    from core.chan.chan_execution_service import retry_pending_send
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="pending")
    out = retry_pending_send(r.id, chan_db, dispatcher=d, auto_send=False)
    assert out["ok"] is False
    assert "人工点" in out["error"]


def test_retry_promotes_to_submitted_when_row_absent_and_broker_has_order(chan_db):
    from core.chan.chan_execution_service import retry_pending_send
    r = _mk_sheet(chan_db, status="pending_send",
                  popup={"code": "000001", "direction": "buy",
                         "volume": 1000, "price": 10.01,
                         "sent_at": "2026-07-01T14:31:05"})
    d = FakeDispatcher(state="absent", ref="W999")
    out = retry_pending_send(r.id, chan_db, dispatcher=d, auto_send=False)
    assert out["ok"] is True and out["status"] == "submitted"
    assert chan_db.get(type(r), r.id).order_ref == "W999"
