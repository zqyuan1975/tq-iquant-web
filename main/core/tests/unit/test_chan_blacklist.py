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


@pytest.fixture(autouse=True)
def _clear_candidate_cache():
    """候选池/闸门缓存是进程级：本模块换掉信号源后必须前后都清，
    否则同批跑 test_chan_scheduler 会读到本模块构造的假候选。"""
    from core.chan import chan_review_service as review
    review._CAND_CACHE.clear()
    review._GATE_CACHE.clear()
    yield
    review._CAND_CACHE.clear()
    review._GATE_CACHE.clear()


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
    bl.block(db, "000333", "利空", "tester")
    assert bl.block(db, "000333", "其他", "tester")["ok"] is False   # 已在名单内


def test_block_accepts_prefixed_and_suffixed_codes(db):
    """代码输入兼容 000001 / 000001.SZ / sh600000，并回显规范化后的 6 位代码。"""
    from core.chan import chan_blacklist_service as bl

    out = bl.block(db, "000001.SZ", "业绩预亏", "tester")
    assert out["ok"] is True and out["code"] == "000001"
    assert out["entry"]["code"] == "000001"
    assert bl.is_blocked("000001") is not None
    assert bl.is_blocked("000001.SZ") is not None

    out2 = bl.block(db, "sh600000", "监管问询", "tester")
    assert out2["ok"] is True and out2["code"] == "600000"
    assert bl.is_blocked("600000.SH") is not None

    # 无法识别/补位不作数的写法仍然拒绝
    assert bl.block(db, "12345", "利空", "tester")["ok"] is False
    assert bl.block(db, "abcdef", "利空", "tester")["ok"] is False
    assert bl.block(db, "000001.SZ.SH", "利空", "tester")["ok"] is False

    # 解除同样接受带后缀写法
    rel = bl.release(db, "000001.SZ", "tester")
    assert rel["ok"] is True and rel["code"] == "000001"


def test_block_and_release_validate_operator_reason_length(db):
    """操作人 2–20 字、原因 2–200 字（前后端同口径）。"""
    from core.chan import chan_blacklist_service as bl

    assert "操作人需 2–20 字" in bl.block(db, "000333", "利空", "a")["error"]
    assert "操作人需 2–20 字" in bl.block(db, "000333", "利空", "x" * 21)["error"]
    assert "利空原因需 2–200 字" in bl.block(db, "000333", "x", "tester")["error"]
    assert "利空原因需 2–200 字" in bl.block(db, "000333", "x" * 201, "tester")["error"]
    assert bl.block(db, "000333", "利空", "ab")["ok"] is True      # 2 字边界通过
    assert "操作人需 2–20 字" in bl.release(db, "000333", "a")["error"]
    assert "原因需 2–200 字" in bl.release(db, "000333", "tester", "x")["error"]
    assert bl.release(db, "000333", "tester", "利空澄清")["ok"] is True
    # 清仓同样校验（未在持仓 → 校验通过后再报无持仓，说明长度校验已放行）
    err = bl.liquidate(db, "000333", "tester", "x", confirm=True)["error"]
    assert "清仓原因需 2–200 字" in err
    err2 = bl.liquidate(db, "000333", "a", "利空升级", confirm=True)["error"]
    assert "操作人需 2–20 字" in err2


def test_expiry_by_date_and_today(db):
    from core.chan import chan_blacklist_service as bl
    from datetime import date, timedelta
    # 到期口径按运行日裁定：今天生效、明天失效，不写死具体日期（跨日会假失败）
    today = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    bl.block(db, "000333", "利空", "tester", until_mode="date", until_date=today)
    assert bl.is_blocked("000333", today) is not None
    assert bl.is_blocked("000333", tomorrow) is None
    st = bl.status(day=tomorrow)
    assert st["entries"][0]["status"] == "expired" and st["n_active"] == 0

    bl.block(db, "600011", "当日利空", "tester", until_mode="today")
    assert bl.is_blocked("600011", today) is not None
    assert bl.is_blocked("600011", tomorrow) is None


# ---------------- 拦截：出池 / 确认 / 建单 ----------------

def test_candidate_pool_excludes_blocked(db, monkeypatch):
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_scheduler as sched
    from core.chan import chan_review_service as review
    # 候选池按 日|链路 进程内缓存：先清掉其它用例留下的同一天结果，避免串味
    review._CAND_CACHE.clear()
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
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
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
           # P0 月度回撤 fail-closed：显式喂「已知且未触发」，与其它用例同口径
           "monthly_dd": 0.0, "monthly_known": True,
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
                        lambda positions, asof=None, **kw: {"rows": [{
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


# ---------------- 落库证据：字段 / 重启读回 / 审计 detail ----------------

def test_block_persists_all_fields_and_reads_back_after_restart(db, _state):
    """阻断写入后：代码/原因/操作人/有效期/创建时间落盘；重新读文件仍一致。"""
    from core.chan import chan_blacklist_service as bl

    # 动态未来到期日：写死日期会在跨年后被「到期日不能早于今天」拒绝
    from datetime import date as _date, timedelta as _timedelta
    until_day = (_date.today() + _timedelta(days=30)).isoformat()
    out = bl.block(db, "000001.SZ", "业绩预亏公告，预亏 3–5 亿", "张三工号8899",
                   until_mode=bl.UNTIL_DATE, until_date=until_day)
    assert out["ok"] is True and out["code"] == "000001"

    # 1) 磁盘原始行（data/chan/blacklist.json → entries[]）
    raw = json.loads(_state.read_text(encoding="utf-8"))["entries"]
    row = [e for e in raw if e["code"] == "000001"][0]
    assert row["reason"] == "业绩预亏公告，预亏 3–5 亿"
    assert row["operator"] == "张三工号8899"
    assert row["until_mode"] == "date" and row["until_date"] == until_day
    assert row["created_at"]
    assert row["released_at"] is None

    # 2) 「重启」后读回：服务层无进程内缓存，status() 是重新读盘的结果
    st = bl.status()
    e = [x for x in st["entries"] if x["code"] == "000001"][0]
    assert e["operator"] == "张三工号8899"
    assert e["reason"] == "业绩预亏公告，预亏 3–5 亿"
    assert e["expires_at"] == until_day
    assert e["until_text"] == f"至 {until_day}"
    assert e["status"] == bl.ST_ACTIVE
    assert st["n_active"] == 1


def test_audit_rows_persist_operator_reason_and_detail_across_sessions(db, _state):
    """chan_audit_log：operator/reason 落列，detail 带完整字段；新 session 可读回。"""
    from core.chan import chan_blacklist_service as bl
    from core.models import ChanAuditLog

    bl.block(db, "000333", "立案调查", "张三", until_mode=bl.UNTIL_TODAY)
    bl.release(db, "000333", "李四", "利空澄清")

    # 同一 engine 另开 session ＝ 重启后读库
    New = sessionmaker(bind=db.get_bind())
    other = New()
    try:
        rows = {r.action: r for r in other.query(ChanAuditLog).all()}
        blocked = rows[bl.ACTION_BLOCK]
        assert blocked.target_type == bl.TARGET_BLACKLIST
        assert blocked.operator == "张三" and blocked.reason == "立案调查"
        det = json.loads(blocked.detail)
        assert det["code"] == "000333" and det["until_mode"] == "today"
        assert det["expires_at"] == det["until_date"]
        assert det["operator"] == "张三" and det["reason"] == "立案调查"
        assert blocked.created_at is not None

        released = rows[bl.ACTION_RELEASE]
        assert released.operator == "李四" and released.reason == "利空澄清"
        det2 = json.loads(released.detail)
        assert det2["code"] == "000333"
        assert det2["blocked_by"] == "张三"
        assert det2["blocked_at"]
        assert det2["released_by"] == "李四"
        assert det2["release_reason"] == "利空澄清"
        assert det2["expires_at"] == det2["until_date"]
    finally:
        other.close()

    # 解除结果也落盘：status() 能读回 released_by / release_reason
    e = [x for x in bl.status()["entries"] if x["code"] == "000333"][0]
    assert e["status"] == bl.ST_RELEASED
    assert e["released_by"] == "李四" and e["release_reason"] == "利空澄清"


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
           # P0 月度回撤 fail-closed：显式喂「已知且未触发」，与其它用例同口径
           "monthly_dd": 0.0, "monthly_known": True,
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
