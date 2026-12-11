"""P1 执行正确性五项修复回归（2026-12-01）。

覆盖：① 14:50 窗口收口（未提交作废 / 在途停追价 / 收盘冻结）
     ② 停牌与一字涨跌停识别（建单即拒、不进追价循环）
     ③ 15:00 收盘边界建单顺延次日（改 trade_date，不成废单）
     ④ 持仓侧收线根新鲜度闸（逐票 stale、不下结论）
     ⑤ account_gate fail-closed（解析异常/为空即阻断）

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
    engine = create_engine(f"sqlite:///{tmp_path / 'p1.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'p1_sched.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session
    engine.dispose()


@pytest.fixture(autouse=True)
def _bypass_three_step_gate(monkeypatch):
    """调度建单走真实纪律闸；三步法闸在候选层已拦，此处旁路（与调度器用例一致）。"""
    from core.chan import chan_review_service as review
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, td: {"ok": True, "code": code,
                                          "wyckoff_score": 3, "ma_score": 6})
    review._GATE_CACHE.clear()
    review._WY_WINDOW_CACHE.clear()
    review._DATES_CACHE.clear()
    monkeypatch.setattr(review, "wyckoff_window_scores",
                        lambda codes, td, window=None: {
                            str(c).zfill(6): {"score": 3, "window": 5, "window_actual": 5,
                                              "dates": [], "detail": {}, "latest": {}}
                            for c in codes})


@pytest.fixture(autouse=True)
def _known_drawdown(monkeypatch):
    """月度回撤给已知 0：本文件考的是时段/可成交/账户闸，回撤值不该由空库决定。

    空库没有独立线净值样本 → 回撤恒「未知」→ fail-closed 拒绝建单，会把
    建单链路的断言全部带偏（2026-12-02 新增该闸后出现的既有失败）。
    """
    from core.chan import chan_discipline_service as discipline
    monkeypatch.setattr(discipline, "_monthly_drawdown_of",
                        lambda db, trade_date: {"monthly_dd": 0.0,
                                                "month": str(trade_date)[:7]})


@pytest.fixture(autouse=True)
def _fresh_state():
    """调度器/守护的进程内状态复位（跨用例不串味）。"""
    from core.chan import chan_order_worker as worker
    from core.chan import chan_scheduler as sched
    sched.state.update({"day": None, "candidates": [], "triggers": [],
                        "sheets_created": [], "tp_created": [], "auto_executed": [],
                        "auto_errors": [], "errors": [], "boundaries_done": []})
    sched._last_boundary_key = None
    sched._pending_buy_key = None
    worker._WINDOW_STATE.update({"day": None, "at": None, "state": "open",
                                 "n_canceled": 0, "n_frozen": 0,
                                 "n_closed_inflight": 0, "canceled": [],
                                 "frozen": [], "closed_inflight": []})
    yield
    sched.set_auto_trade(False)


def _sheet(db, *, status="draft", stype="OPEN", code="000333", day=None,
           note=None, snap=None, signal_name="CHAN_B2"):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(
        trade_date=day or date(2026, 11, 30), code=code, name="美的集团",
        signal_name=signal_name, signal_type=stype, status=status, engine="tdx_tq",
        snapshot=json.dumps(snap or {"quantity": 1000, "entry_price": 10.0},
                            ensure_ascii=False),
        note=note)
    db.add(r)
    db.commit()
    return r


def _seed_filled_buy(db, qty=2000, entry=90.0, stop=87.0):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(
        trade_date=date(2026, 11, 30), code="000333", name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="filled",
        engine="tdx_tq", filled_qty=qty, filled_price=entry, stop_price=stop,
        snapshot=json.dumps({"quantity": qty, "buy_low": 88.0}))
    db.add(r)
    db.commit()
    return r


# ---------------- ⑤ account_gate fail-closed ----------------

def test_account_gate_blocks_when_binding_empty(monkeypatch):
    """binding 返回空 dict（旧行为会 fail-open 放行）→ 现在必须拒绝。"""
    from core.chan import chan_engine_probe as probe
    monkeypatch.setattr("core.chan.chan_broker.binding", lambda eng, mode="live": {})
    gate = probe.account_gate("tdx_tq", "live")
    assert gate["ok"] is False and gate["rule"] == "account_unknown"
    # 文案面向用户（不再出现 fail-closed 这类内部术语），但仍须说清「拿不到账户 → 已拒绝」
    assert "未配置" in gate["error"] and "已拒绝下单" in gate["error"]


def test_account_gate_blocks_when_binding_raises(monkeypatch):
    """binding 抛异常 → 拒绝并把异常原文写进原因（不再静默按空账户放行）。"""
    from core.chan import chan_engine_probe as probe

    def _boom(eng, mode="live"):
        raise RuntimeError("config 损坏")

    monkeypatch.setattr("core.chan.chan_broker.binding", _boom)
    gate = probe.account_gate("tdx_tq", "live")
    assert gate["ok"] is False and gate["rule"] == "account_unknown"
    assert "config 损坏" in gate["error"]


def test_account_gate_keeps_locked_and_unlocked_rules(monkeypatch):
    """正例：显式锁定 → 放行；未锁定且未允许共用 → account_unlocked（原规则不回归）。"""
    from core.chan import chan_engine_probe as probe
    monkeypatch.setattr(probe, "_allow_shared", lambda: False)
    ok = probe.account_gate("tdx_tq", "live",
                            {"locked": True, "label": "8899", "key": "tdx:8899"})
    assert ok["ok"] is True
    bad = probe.account_gate("tdx_tq", "live", {"locked": False, "label": "平台账户"})
    assert bad["ok"] is False and bad["rule"] == "account_unlocked"


# ---------------- ② 停牌 / 一字涨跌停识别 ----------------

def _bars(day, *, high, low, close, volume, n=8):
    return [{"date": day, "second": f"{10 + i // 2:02d}{(i % 2) * 30:02d}00",
             "open": close, "high": high, "low": low, "close": close,
             "volume": volume} for i in range(n)]


def test_tradability_normal_suspend_and_sealed(monkeypatch):
    from core.chan import chan_data_service as data
    day = "2026-11-30"
    store = {"day": [{"date": "2026-11-27", "close": 10.0}],
             "min30": _bars(day, high=10.2, low=10.0, close=10.1, volume=1000)}
    monkeypatch.setattr(data, "_load_rows",
                        lambda code, market, period="day": store.get(period, []))

    ok = data.tradability("000333", day, "美的集团")
    assert ok["known"] is True and ok["tradable"] is True

    store["min30"] = _bars(day, high=10.0, low=10.0, close=10.0, volume=0)
    sus = data.tradability("000333", day, "美的集团")
    assert sus["known"] and not sus["tradable"] and sus["kind"] == "suspend"
    assert "停牌" in sus["reason"]

    store["min30"] = _bars(day, high=11.0, low=11.0, close=11.0, volume=500)
    up = data.tradability("000333", day, "美的集团")
    assert up["kind"] == "limit_up_sealed" and "涨停" in up["reason"]

    store["min30"] = _bars(day, high=9.0, low=9.0, close=9.0, volume=500)
    dn = data.tradability("000333", day, "美的集团")
    assert dn["kind"] == "limit_down_sealed" and "跌停" in dn["reason"]

    # 当日无 30 分钟根 → 未判定（不放行也不误杀，交给收线根新鲜度闸）
    store["min30"] = _bars("2026-11-27", high=10.2, low=10.0, close=10.1, volume=1000)
    unknown = data.tradability("000333", day, "美的集团")
    assert unknown["known"] is False and unknown["tradable"] is True


def test_scheduler_rejects_untradable_on_build(monkeypatch, db_factory):
    """14:30 建单时当日不可成交 → 建单即 rejected + 原因（不进自动执行）。"""
    from core.chan import chan_scheduler as sched
    from core.models import ChanOrderSheet

    monkeypatch.setattr(sched, "_tradability",
                        lambda code, day, name=None: {
                            "known": True, "tradable": False,
                            "kind": "limit_up_sealed", "reason": "一字涨停封板"})
    triggered = [{"code": "000333", "name": "美的集团", "entry_price": 92.99,
                  "stop_loss": 90.0, "close": 92.99, "buy_signal": "二买"}]
    db = db_factory()
    try:
        created = sched.auto_build_sheets(db, triggered, datetime(2026, 11, 30, 14, 30, 5))
    finally:
        db.close()
    assert created == []
    db2 = db_factory()
    rows = db2.query(ChanOrderSheet).all()
    assert len(rows) == 1 and rows[0].status == "rejected"
    assert "当日不可成交" in (rows[0].note or "")
    assert any("当日不可成交" in str(e.get("error")) for e in sched.state["auto_errors"])
    db2.close()


def test_scheduler_builds_when_tradable(monkeypatch, db_factory):
    """正例：可成交 → 正常建 draft 单。"""
    from core.chan import chan_scheduler as sched
    from core.models import ChanOrderSheet

    monkeypatch.setattr(sched, "_tradability",
                        lambda code, day, name=None: {
                            "known": True, "tradable": True, "kind": None, "reason": ""})
    triggered = [{"code": "000333", "name": "美的集团", "entry_price": 92.99,
                  "stop_loss": 90.0, "close": 92.99, "buy_signal": "二买"}]
    db = db_factory()
    try:
        created = sched.auto_build_sheets(db, triggered, datetime(2026, 11, 30, 14, 30, 5))
    finally:
        db.close()
    assert len(created) == 1 and created[0]["status"] == "draft"


def test_scheduler_rejects_candidate_without_stop(monkeypatch, db_factory):
    """止损缺失/方向不对 → 不建单（拒绝 entry×0.97 兜底造出假止损与假 ATR）。

    回归（2026-12-10 审计）：旧实现把 `stop<=0` 或 `stop>=entry` 静默改成
    `entry×0.97`，再据此推 `atr=(entry-stop)/1.5`，纪律闸算出的单笔风险是编的。
    """
    from core.chan import chan_scheduler as sched
    from core.models import ChanOrderSheet

    monkeypatch.setattr(sched, "_tradability",
                        lambda code, day, name=None: {"known": True, "tradable": True})
    sched.state["errors"] = []
    triggered = [
        {"code": "000333", "name": "美的集团", "entry_price": 92.99,
         "stop_loss": None, "close": 92.99, "buy_signal": "二买"},
        {"code": "000555", "name": "神州数码", "entry_price": 20.0,
         "stop_loss": 21.0, "close": 20.0, "buy_signal": "二买"},
    ]
    db = db_factory()
    try:
        created = sched.auto_build_sheets(db, triggered, datetime(2026, 11, 30, 14, 30, 5))
    finally:
        db.close()
    assert created == []
    db2 = db_factory()
    try:
        assert db2.query(ChanOrderSheet).count() == 0
    finally:
        db2.close()
    errs = [str(e.get("error")) for e in sched.state["errors"]]
    assert any("止损位缺失" in e for e in errs) and len(errs) >= 2


# ---------------- ① 14:50 窗口收口 ----------------

def test_sweep_buy_window_cancel_freeze_and_sell_untouched(db):
    from core.chan import chan_order_worker as worker
    from core.chan import chan_audit

    draft = _sheet(db, status="draft")
    inflight = _sheet(db, status="submitted", code="000001")
    sell = _sheet(db, status="submitted", stype="CLOSE", code="000002")

    # 14:20 窗口内：不收口
    worker.sweep_buy_window(db, datetime(2026, 11, 30, 14, 20))
    db.refresh(draft)
    assert draft.status == "draft" and not draft.note

    # 14:55：未提交作废 + 在途停追价 + 卖单不动
    out = worker.sweep_buy_window(db, datetime(2026, 11, 30, 14, 55))
    db.refresh(draft)
    db.refresh(inflight)
    db.refresh(sell)
    assert draft.status == "canceled" and "14:50 买入窗口收口" in (draft.note or "")
    assert inflight.status == "submitted"
    assert json.loads(inflight.snapshot).get("window_closed") is True
    assert "不再追价" in (inflight.note or "")
    assert sell.status == "submitted" and "窗口" not in (sell.note or "")
    assert out["n_canceled"] == 1 and out["n_closed_inflight"] == 1

    # 收盘后（15:30、非交易时段）：冻结为「窗口外待次日处理」
    out2 = worker.sweep_buy_window(db, datetime(2026, 11, 30, 15, 30))
    db.refresh(inflight)
    assert inflight.status == "frozen"
    assert "窗口外待次日处理" in (inflight.note or "")
    assert out2["n_frozen"] == 1

    # 审计四条口径里的两条留痕可查
    actions = [a["action"] for a in chan_audit.list_recent(db, limit=30)]
    assert "buy_window_cancel" in actions and "buy_window_freeze" in actions


def test_requote_blocked_after_window_close(db):
    """窗口收口后再出现「零成交 + 撤单收敛」→ 收敛 canceled，绝不追价。"""
    from core.chan import chan_order_worker as worker
    r = _sheet(db, status="submitted",
               snap={"quantity": 1000, "entry_price": 10.0, "window_closed": True})
    snap = json.loads(r.snapshot)

    class _NoPlace:
        def place_order(self, *a, **kw):
            raise AssertionError("窗口外不得追价")

    action = worker._requote_or_cancel(db, r, _NoPlace(), snap, datetime(2026, 11, 30, 14, 55))
    assert action == "canceled_window_closed"
    assert r.status == "canceled" and "不再追价" in (r.note or "")


def test_requote_blocked_when_untradable(db):
    """停牌/一字板标记 → 不进追价循环，收敛 canceled 并留原因。"""
    from core.chan import chan_order_worker as worker
    r = _sheet(db, status="submitted",
               snap={"quantity": 1000, "entry_price": 10.0,
                     "not_tradable": "一字涨停封板（当日无振幅）"})
    snap = json.loads(r.snapshot)

    class _NoPlace:
        def place_order(self, *a, **kw):
            raise AssertionError("不可成交不得追价")

    action = worker._requote_or_cancel(db, r, _NoPlace(), snap, datetime(2026, 11, 30, 14, 0))
    assert action == "canceled_untradable"
    assert r.status == "canceled" and "当日不可成交" in (r.note or "")


# ---------------- ④ 持仓侧收线根新鲜度闸 ----------------

def test_holdings_stale_bar_blocks_sheet_and_forwards_expected_bar(monkeypatch, db):
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet

    _seed_filled_buy(db)
    seen = {}

    def _fake(positions, asof=None, expected_bar=None):
        seen["expected_bar"] = expected_bar
        return {"rows": [{
            "code": "000333", "name": "美的集团", "quantity": 2000,
            "orig_quantity": 2000, "entry_price": 90.0, "initial_stop": 87.0,
            "signal": "数据未就绪", "action": "不下结论（stale）", "stale": True,
            "detail": "期望 14:30 收线根，缓存最后一根是 2026-11-30 14:00"}]}

    monkeypatch.setattr(hs, "run_holdings", _fake)
    out = hs.auto_take_profit_sheets(db, asof="2026-11-30", expected_bar="14:30")
    assert seen["expected_bar"] == "14:30"
    assert out["created"] == [] and out["stale"] == ["000333"]
    assert any(s.get("stale") for s in out["skipped"])
    assert db.query(ChanOrderSheet).count() == 1     # 只有建仓那条，没有新卖单


def test_holdings_fresh_bar_creates_sheet(monkeypatch, db):
    """正例：收线根就绪 → 正常按止盈建 TP1 单。"""
    from core.chan import chan_holdings_service as hs

    _seed_filled_buy(db)
    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, expected_bar=None: {"rows": [{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止盈",
                            "action": "减仓50%", "detail": "触及1.5R",
                            "tp_stage": 1, "r_mult": 1.6}]})
    out = hs.auto_take_profit_sheets(db, asof="2026-11-30", expected_bar="14:30")
    assert len(out["created"]) == 1 and out["stale"] == []
    assert out["created"][0]["signal_name"] == "TP1"


def test_scheduler_forwards_boundary_to_holdings_judgement(monkeypatch, db_factory):
    """调度器把当轮边界透传给持仓判定（不再拿上一根的根下结论）。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_holdings_service as hs

    db = db_factory()
    _seed_filled_buy(db)
    db.close()
    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    seen = {}

    def _fake(positions, asof=None, expected_bar=None):
        seen["expected_bar"] = expected_bar
        return {"rows": []}

    monkeypatch.setattr(hs, "run_holdings", _fake)
    sched.run_boundary(datetime(2026, 11, 30, 10, 0, 5), session_factory=db_factory)
    assert seen["expected_bar"] == "10:00"


# ---------------- ③ 15:00 收盘边界顺延 ----------------

def test_1500_boundary_defers_sheet_to_next_day(monkeypatch, db_factory):
    from core.chan import chan_scheduler as sched
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet

    db_seed = db_factory()
    _seed_filled_buy(db_seed)
    db_seed.close()

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, expected_bar=None: {"rows": [{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止损",
                            "action": "立即清仓", "detail": "跌破结构止损",
                            "stop_type": "结构止损"}]})

    def _create(db, payload):
        row = ChanOrderSheet(
            trade_date=date.fromisoformat(str(payload["trade_date"])),
            code=payload["code"], name=payload.get("name"),
            signal_name=payload["signal_name"], signal_type=payload["signal_type"],
            status="draft", engine="tdx_tq",
            snapshot=json.dumps({"quantity": payload["quantity"]}))
        db.add(row)
        db.commit()
        return {"id": row.id, "status": "draft", "signal_name": row.signal_name,
                "snapshot": {"quantity": payload["quantity"]}}

    monkeypatch.setattr("core.chan.chan_execution_service.create_sheet", _create)
    sched.set_auto_trade(True)
    try:
        out = sched.run_boundary(datetime(2026, 11, 30, 15, 0, 30),
                                 session_factory=db_factory)
    finally:
        sched.set_auto_trade(False)

    assert out["tp"]["created"] and out["tp"]["deferred"]
    assert "auto" not in out["tp"]                 # 收盘后不再自动执行
    assert sched.state["auto_executed"] == []
    db = db_factory()
    row = db.query(ChanOrderSheet).filter(ChanOrderSheet.signal_type == "CLOSE").one()
    assert str(row.trade_date) == "2026-12-01"     # 顺延到下一个交易日
    assert row.status == "draft"
    assert "15:00 收盘边界建单" in (row.note or "")
    db.close()


def test_next_trading_day_skips_weekend():
    """顺延工具：周五 → 下周一（跳过周末）。"""
    from core.chan import chan_scheduler as sched
    assert str(sched._next_trading_day(date(2026, 11, 27))) == "2026-11-30"
    assert str(sched._next_trading_day(date(2026, 11, 30))) == "2026-12-01"


# ---------------- 调度脉搏可见性 ----------------

def test_monitor_pulse_exposes_buy_window_state():
    from core.chan import chan_monitor_service as mon
    pulse = mon._pulse_block({
        "today": {}, "next_bar_close": "15:00", "pending_buy_retry": None,
        "buy_window": {"window": "14:30-14:50", "state": "closed",
                       "state_text": "已收口（14:50 后不再建单/追价）",
                       "n_canceled": 1, "n_frozen": 2, "n_closed_inflight": 1},
    })
    assert pulse["buy_window"]["state"] == "closed"
    assert pulse["buy_window"]["n_frozen"] == 2
