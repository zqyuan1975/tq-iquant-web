"""人工利空阻断名单：出池剔除 / 确认跳过 / 不建单 / 草稿作废 / 在途撤单 /
持仓仍止损 / 解除恢复 / 到期失效 / 审计条数。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'bl.db'}")
    from core.models import Base  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    path = tmp_path / "blacklist.json"
    monkeypatch.setattr(bl, "_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def _bypass_three_step_gate(monkeypatch):
    """建单用例只关心利空阻断闸，三步法闸旁路（真实缓存判据依赖数据）。"""
    from core.chan import chan_review_service as review
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, trade_date: {"ok": True, "wyckoff_score": 3,
                                                  "ma_score": 6})


def _sheet(db, code="000333", sig="CHAN_B2", stype="OPEN", status="draft",
           qty=1000, day=date(2026, 11, 30), price=10.0, name="美的集团"):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(trade_date=day, code=code, name=name, signal_name=sig,
                       signal_type=stype, status=status, filled_qty=qty,
                       filled_price=price, snapshot=json.dumps({"quantity": qty}))
    db.add(r)
    db.commit()
    return r


def _audits(db, action=None):
    from core.chan import chan_audit
    return chan_audit.list_recent(db, limit=100, action=action)


# ---------------- 基本面：阻断/查询/有效期 ----------------

def test_block_then_active_and_status(db):
    from core.chan import chan_blacklist_service as bl
    out = bl.block(db, "000333", "立案调查", "tester", until_mode="forever",
                   name="美的集团")
    assert out["ok"] is True
    assert bl.is_blocked("000333") is not None
    st = bl.status()
    assert st["n_active"] == 1
    assert st["entries"][0]["operator"] == "tester"
    assert st["entries"][0]["until_text"] == "长期有效（手动解除）"


def test_block_validation(db):
    from core.chan import chan_blacklist_service as bl
    assert bl.block(db, "00033", "x", "tester")["ok"] is False
    assert bl.block(db, "000333", "", "tester")["ok"] is False
    assert bl.block(db, "000333", "x", "")["ok"] is False
    assert bl.block(db, "000333", "x", "tester", until_mode="date",
                    until_date="2026-01-01")["ok"] is False
    assert bl.block(db, "000333", "x", "tester", until_mode="bad")["ok"] is False
    bl.block(db, "000333", "x", "tester")
    assert bl.block(db, "000333", "y", "tester")["ok"] is False   # 已在名单内


def test_expiry_by_date_and_today(db):
    from core.chan import chan_blacklist_service as bl
    bl.block(db, "000333", "利空", "tester", until_mode="date", until_date="2026-12-01")
    assert bl.is_blocked("000333", "2026-12-01") is not None
    assert bl.is_blocked("000333", "2026-12-02") is None
    st = bl.status(day="2026-12-02")
    assert st["entries"][0]["status"] == "expired" and st["n_active"] == 0

    bl.block(db, "600011", "当日利空", "tester", until_mode="today")
    assert bl.is_blocked("600011", "2026-12-01") is not None
    assert bl.is_blocked("600011", "2026-12-02") is None


# ---------------- 拦截：出池 / 确认 / 建单 ----------------

def test_candidate_pool_excludes_blocked(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_scheduler as sched
    bl.block(db, "000333", "利空", "tester")
    monkeypatch.setattr(
        sched, "_run_signals",
        lambda codes, day: {"rows": [
            {"code": "000333", "name": "美的集团", "buy_action": "买入",
             "buy_signal": "B2", "entry_price": 10.0, "stop_loss": 9.5, "close": 10.0},
            {"code": "600011", "name": "华能国际", "buy_action": "买入",
             "buy_signal": "B2", "entry_price": 5.0, "stop_loss": 4.8, "close": 5.0}]})
    monkeypatch.setattr("core.chan.chan_review_service.three_step_gate",
                        lambda code, day: {"ok": True, "wyckoff_score": 3})
    monkeypatch.setattr("core.chan.chan_review_service.wyckoff_window_scores",
                        lambda codes, day: {})
    sched.state["candidates"] = []
    sched.state["blocked_candidates"] = []
    out = sched.compute_candidates(datetime(2026, 11, 30, 9, 30))
    codes = [c["code"] for c in out]
    assert "000333" not in codes and "600011" in codes
    assert sched.state["blocked_candidates"] == ["000333"]


def test_boundary_skips_confirm_and_does_not_build_sheet(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_scheduler as sched

    bl.block(db, "000333", "利空", "tester")
    cand = {"code": "000333", "name": "美的集团", "buy_signal": "B2",
            "entry_price": 10.0, "stop_loss": 9.5, "close": 10.0}
    sched.state["day"] = "2026-11-30"
    sched.state["candidates"] = [cand]
    sched.state["blocked_candidates"] = []
    called = {"intraday": []}

    monkeypatch.setattr(sched, "_run_signals", lambda codes, day: {"rows": []})
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False: {"ok": True})
    monkeypatch.setattr(sched, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None:
                        called["intraday"].append(list(codes)) or {"rows": [
                            {"code": "000333", "entry_ok": True, "status": "ok"}]})
    out = sched.run_boundary(datetime(2026, 11, 30, 14, 30, 5),
                             session_factory=lambda: db, boundary="14:30")
    assert out["sheets"] == []
    assert out["blacklist_skipped"] == ["000333"]
    assert called["intraday"] == []          # 连 30 分钟确认都不跑（跳过）
    entry = bl.is_blocked("000333")
    assert entry["skipped_rounds"]           # 记录了被跳过的轮次


def test_create_sheet_rejects_buy_but_allows_sell(db):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_execution_service as ex

    bl.block(db, "000333", "利空", "tester")
    buy = {"trade_date": "2026-11-30", "code": "000333", "signal_name": "CHAN_B2",
           "signal_type": "OPEN", "entry_price": 10.0, "stop_price": 9.5, "atr": 0.3,
           "account": {"total_asset": 1000000}, "now_iso": "2026-11-30T14:31:00",
           "market_state": "震荡"}
    out = ex.create_sheet(db, buy)
    assert out["ok"] is False and "阻断名单" in out["error"]

    sell = {**buy, "signal_type": "CLOSE", "signal_name": "SL", "quantity": 1000}
    out2 = ex.create_sheet(db, sell)
    assert "id" in out2 and "error" not in out2, out2


# ---------------- 存量单：草稿作废 / 在途撤单 ----------------

def test_block_voids_draft_buy_but_keeps_sell_drafts(db):
    from core.chan import chan_blacklist_service as bl
    buy = _sheet(db, sig="CHAN_B2", stype="OPEN", status="draft")
    approved = _sheet(db, sig="CHAN_B3", stype="ADD", status="approved")
    sell = _sheet(db, sig="SL", stype="CLOSE", status="draft")
    out = bl.block(db, "000333", "立案调查", "tester")
    assert out["ok"] is True
    assert sorted(out["voided_sheet_ids"]) == sorted([buy.id, approved.id])
    db.refresh(buy); db.refresh(approved); db.refresh(sell)
    assert buy.status == "canceled" and approved.status == "canceled"
    assert "利空阻断" in buy.note and "立案调查" in buy.note
    assert sell.status == "draft"            # 卖单不动（否则等于默认停止损）
    assert len(_audits(db, bl.ACTION_VOID)) == 1


def test_block_cancels_inflight_or_marks_unable(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_execution_service as ex
    from core.chan import chan_order_worker as worker

    s1 = _sheet(db, sig="CHAN_B2", stype="OPEN", status="submitted")
    s1.order_ref = "R1"
    s2 = _sheet(db, sig="CHAN_B3", stype="ADD", status="submitted")
    s2.order_ref = "R2"
    db.commit()

    monkeypatch.setattr(worker, "in_live_session", lambda now=None: True)

    class D:
        def cancel_order(self, order_ref, code):
            return order_ref == "R1"

    monkeypatch.setattr(ex, "make_dispatcher", lambda eng, mode: D())
    out = bl.block(db, "000333", "利空", "tester")
    assert out["canceled_sheet_ids"] == [s1.id]
    assert out["unable_cancel_sheet_ids"] == [s2.id]
    db.refresh(s1); db.refresh(s2)
    assert "已撤在途买单" in s1.note
    assert "撤单失败" in s2.note


def test_block_off_session_does_not_touch_counter(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_order_worker as worker
    s = _sheet(db, sig="CHAN_B2", stype="OPEN", status="submitted")
    db.commit()
    monkeypatch.setattr(worker, "in_live_session", lambda now=None: False)
    out = bl.block(db, "000333", "利空", "tester")
    assert out["unable_cancel_sheet_ids"] == [s.id]
    db.refresh(s)
    assert "非交易时段" in s.note and s.status == "submitted"


# ---------------- 已持仓：仍止损止盈；清仓需二次确认 ----------------

def test_blocked_holding_still_gets_stop_loss_sheet(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan.chan_holdings_service import auto_take_profit_sheets

    _sheet(db, sig="CHAN_B2", stype="OPEN", status="filled", qty=1000, price=10.0)
    bl.block(db, "000333", "利空", "tester")
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None: {"rows": [{
                            "code": "000333", "name": "美的集团", "quantity": 1000,
                            "orig_quantity": 1000, "entry_price": 10.0,
                            "initial_stop": 9.5, "signal": "止损",
                            "action": "清仓（跌破止损）", "detail": "跌破初始止损",
                            "price": 9.4}]})
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out["created"]) == 1
    assert out["created"][0]["signal_name"] == "SL"


def test_liquidate_requires_confirm_and_block(db):
    from core.chan import chan_blacklist_service as bl
    _sheet(db, sig="CHAN_B2", stype="OPEN", status="filled", qty=1000, price=10.0)
    assert bl.liquidate(db, "000333", "tester", "清仓", confirm=False)["ok"] is False
    bl.block(db, "000333", "利空", "tester")
    assert bl.liquidate(db, "000333", "", "清仓", confirm=True)["ok"] is False
    out = bl.liquidate(db, "000333", "tester", "利空一次性出清", confirm=True)
    assert out["ok"] is True and out["quantity"] == 1000 and out["status"] == "draft"
    again = bl.liquidate(db, "000333", "tester", "再来一次", confirm=True)
    assert again["ok"] is False and "未完结" in again["error"]
    assert len(_audits(db, bl.ACTION_LIQUIDATE)) == 1


# ---------------- 解除 / 审计 ----------------

def test_release_restores_and_logs(db):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_execution_service as ex

    bl.block(db, "000333", "利空", "tester", until_mode="forever")
    assert bl.release(db, "000333", "", "")["ok"] is False
    out = bl.release(db, "000333", "tester", "公告澄清，风险解除")
    assert out["ok"] is True
    assert bl.is_blocked("000333") is None
    st = bl.status()
    assert st["entries"][0]["status"] == "released"
    assert st["entries"][0]["released_by"] == "tester"

    buy = {"trade_date": "2026-11-30", "code": "000333", "signal_name": "CHAN_B2",
           "signal_type": "OPEN", "entry_price": 10.0, "stop_price": 9.5, "atr": 0.3,
           "account": {"total_asset": 1000000}, "now_iso": "2026-11-30T14:31:00",
           "market_state": "震荡"}
    after = ex.create_sheet(db, buy)
    assert "id" in after and "error" not in after, after   # 解除后恢复建单

    assert len(_audits(db, bl.ACTION_BLOCK)) == 1
    assert len(_audits(db, bl.ACTION_RELEASE)) == 1
    rel = _audits(db, bl.ACTION_RELEASE)[0]
    assert rel["operator"] == "tester" and "澄清" in rel["reason"]


def test_release_unknown_code_fails(db):
    from core.chan import chan_blacklist_service as bl
    assert bl.release(db, "000333", "tester")["ok"] is False
