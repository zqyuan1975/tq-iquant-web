# -*- coding: utf-8 -*-
"""独立批量报单：代码解析、计划使用资金算量、同格式样本导出单测。"""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import runtime
from core.api import live as live_api
from core.db import get_db
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager
from core.engine.strategy_context import StrategyContext
from core.main import app
from core.models import Base, Formula, LiveSession, PortfolioStrategy, Strategy
from core.services import batch_order, live_service as lsvc


def _mem_db():
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.get_bind())
    return db


def test_parse_codes_formats():
    text = "000009\n000021.SZ, 600841.SH;000009\t中国宝安\n001286\t陕西能源\t2026-12-28 13:50\t10.04\t+0.00%\t10040\t批量测试-外部买入\n"
    assert batch_order.parse_codes(text) == ["000009", "000021", "600841", "001286"]
    assert batch_order.parse_codes("") == []


def test_planned_capital_persist_and_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_order, "BUDGET_FILE", tmp_path / "budgets.json")
    ports = [SimpleNamespace(planned_capital=None)]
    eng = SimpleNamespace(set_planned_capital=lambda v: [
        setattr(p, "planned_capital", v) for p in ports])

    assert batch_order.get_planned_capital(3) is None
    got = batch_order.set_planned_capital(3, "500000", {3: eng})
    assert got == Decimal("500000.00")
    assert batch_order.get_planned_capital(3) == Decimal("500000.00")
    assert ports[0].planned_capital == Decimal("500000.00")

    with pytest.raises(ValueError):
        batch_order.set_planned_capital(3, -1)
    assert batch_order.set_planned_capital(3, None, {3: eng}) is None
    assert batch_order.get_planned_capital(3) is None
    assert ports[0].planned_capital is None


def test_strategy_fund_capped_by_planned_capital():
    rm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(1, Decimal("970626.17"), rm)
    ctx = StrategyContext(strategy_id=18, period="1m",
                          formula_name="批量测试-外部买入", role="independent",
                          capital_ratio=Decimal("1"), max_positions=60,
                          single_open_ratio=Decimal("0.0033"))
    port.strategies.append(ctx)
    port._bar_equity = Decimal("970626.17")

    assert port._strategy_fund(ctx) == Decimal("970626.17")
    port.planned_capital = Decimal("500000")
    assert port._strategy_fund(ctx) == Decimal("500000")
    # 50 万基数下 6.10 元的整手股数（0.0033 × 500000 / 6.10 → 200 股）
    assert int(ctx.single_open_ratio * port._strategy_fund(ctx) / Decimal("6.10") / 100) * 100 == 200
    port.planned_capital = None
    assert port._strategy_fund(ctx) == Decimal("970626.17")


def test_build_signal_content_same_layout_as_sample():
    rows = [{"code": "000009", "name": "中国宝安", "price": Decimal("6.10")}]
    content = batch_order.build_signal_content(rows, "批量测试-外部买入")
    line = content.splitlines()[0]
    assert content.endswith("\r\n") and line.endswith("\t")
    cols = line.split("\t")
    assert len(cols) == 8 and cols[-1] == ""  # 7 列 + 行尾 TAB
    assert cols[0] == "000009" and cols[1] == "中国宝安"
    assert cols[3] == "6.10" and cols[6] == "批量测试-外部买入"


def _seed_session(db, sid=3, formula="批量测试-外部买入"):
    ps = PortfolioStrategy(name="p1", stock_pool_id=1, initial_capital=970626.17)
    db.add(ps)
    db.flush()
    f = Formula(name=formula, content="1")
    db.add(f)
    db.flush()
    s = Strategy(portfolio_id=ps.id, name=formula + "-1m", formula_id=f.id,
                 period="1m", role="independent", capital_ratio=1,
                 max_positions=60, single_open_ratio=0.0033)
    db.add(s)
    db.commit()
    sess = lsvc.create_session(
        db, {"name": "03", "engine": "tdx", "execution_mode": "manual",
             "portfolio_ids": [ps.id], "signal_file_path": r"D:\tq_test\batch_signal.txt",
             "capital_pool_mode": "off"}, "live")
    return sess


def test_generate_batch_preview_uses_budget_and_reuses_preview(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_order, "BUDGET_FILE", tmp_path / "b.json")
    db = _mem_db()
    sess = _seed_session(db)
    monkeypatch.setattr(lsvc, "session_external_bindings",
                        lambda *a, **k: [{"formula_name": "批量测试-外部买入",
                                          "period": "1m"}])
    monkeypatch.setattr(batch_order, "fetch_prices", lambda codes: (
        {c: {"symbol": c + ".SZ", "price": Decimal("10.00"), "name": "T" + c}
         for c in codes}, []))
    sid = int(sess["id"])
    # 预算 25000：mock 每只 3300 元，第 8 只起被截断
    batch_order.set_planned_capital(sid, 25000)

    def fake_preview(db_, sid_, engines, content=None):
        lines = [x for x in (content or "").splitlines() if x.strip()]
        rows = []
        for ln in lines:
            c = ln.split("\t")[0]
            rows.append({"code": c, "name": "T" + c, "status": "ok",
                         "price": 10.0, "time": "2026-12-31 08:00",
                         "sizing": [{"buy_quantity": 330, "buy_amount": 3300.0}]})
        return {"date": "2026-12-31 08:00:00", "source": "content",
                "formula_names": ["批量测试-外部买入"], "bindings": [],
                "status": "running", "risk_notice": "", "rows": rows,
                "summary": {"total": len(rows), "ok": len(rows), "rejected": 0}}

    monkeypatch.setattr(lsvc, "preview_external_signals", fake_preview)
    res = batch_order.generate_batch_preview(
        db, sid, {}, {"codes": "\n".join("%06d" % i for i in range(1, 11))})
    assert res["formula_name"] == "批量测试-外部买入"
    assert res["planned_capital"] == 25000.0
    assert len(res["budget_skipped"]) == 3  # 7 只 × 3300 = 23100，第 8~10 只超 25000
    assert len([x for x in res["content"].splitlines() if x.strip()]) == 7
    assert res["summary"]["estimated_amount"] == 23100.0


def test_api_budget_and_export(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_order, "BUDGET_FILE", tmp_path / "b.json")
    db = _mem_db()
    app.dependency_overrides[get_db] = lambda: db
    old = live_api._ENGINES.copy()
    live_api._ENGINES.clear()
    try:
        c = TestClient(app)
        r = c.put("/api/live/sessions/3/batch-order/budget",
                  json={"planned_capital": 500000})
        assert r.status_code == 200
        assert r.json()["data"]["planned_capital"] == 500000.0
        assert c.get("/api/live/sessions/3/batch-order/budget").json()["data"]["planned_capital"] == 500000.0
        bad = c.put("/api/live/sessions/3/batch-order/budget",
                    json={"planned_capital": -5})
        assert bad.json()["code"] == 400

        content = "000009\t中国宝安\t2026-12-31 08:00\t6.10\t+0.00%\t6100\t批量测试-外部买入\t\r\n"
        r = c.post("/api/live/sessions/3/batch-order/export", json={"content": content})
        assert r.status_code == 200
        assert "attachment; filename=" in r.headers["content-disposition"]
        assert r.content == content.encode("gbk")
        assert r.content.endswith(b"\r\n")
        assert c.post("/api/live/sessions/3/batch-order/export",
                      json={"content": ""}).json()["code"] == 400
    finally:
        live_api._ENGINES.clear()
        live_api._ENGINES.update(old)
        app.dependency_overrides.clear()


def _preview_env(tmp_path, monkeypatch, price="10.00", budget=None):
    """构造批量报单预览的最小测试环境（纯内存 DB + mock 取价/预览）。"""
    monkeypatch.setattr(batch_order, "BUDGET_FILE", tmp_path / "b.json")
    db = _mem_db()
    sess = _seed_session(db)
    monkeypatch.setattr(lsvc, "session_external_bindings",
                        lambda *a, **k: [{"formula_name": "批量测试-外部买入",
                                          "period": "1m"}])
    monkeypatch.setattr(batch_order, "fetch_prices", lambda codes: (
        {c: {"symbol": c + ".SZ", "price": Decimal(price), "name": "T" + c}
         for c in codes}, []))

    def fake_preview(db_, sid_, engines, content=None):
        rows = []
        for ln in (content or "").splitlines():
            if not ln.strip():
                continue
            cols = ln.split("\t")
            c = cols[0]
            p = float(cols[3]) if len(cols) > 3 else float(price)
            rows.append({"code": c, "name": "T" + c, "status": "ok",
                         "price": p, "time": "2026-12-31 08:00",
                         "sizing": [{"buy_quantity": 330,
                                     "buy_amount": round(p * 330, 2)}]})
        return {"date": "2026-12-31 08:00:00", "source": "content",
                "formula_names": ["批量测试-外部买入"], "bindings": [],
                "status": "running", "risk_notice": "", "rows": rows,
                "summary": {"total": len(rows), "ok": len(rows), "rejected": 0}}

    monkeypatch.setattr(lsvc, "preview_external_signals", fake_preview)
    sid = int(sess["id"])
    if budget is not None:
        batch_order.set_planned_capital(sid, budget)
    return db, sid


def test_preview_freshness_metadata_and_signature(tmp_path, monkeypatch):
    """G2：预览带 300s 时效元数据与内容指纹，代码/预算/价格变化即变。"""
    db, sid = _preview_env(tmp_path, monkeypatch)
    p1 = batch_order.generate_batch_preview(db, sid, {}, {"codes": "000009"})
    assert p1["freshness_seconds"] == 300
    assert p1["generated_at"] and p1["expires_at"] and p1["generated_epoch"] > 0
    assert p1["signature"]
    assert batch_order.generate_batch_preview(
        db, sid, {}, {"codes": "000009"})["signature"] == p1["signature"]
    assert batch_order.generate_batch_preview(
        db, sid, {}, {"codes": "000021"})["signature"] != p1["signature"]
    batch_order.set_planned_capital(sid, 25000)
    assert batch_order.generate_batch_preview(
        db, sid, {}, {"codes": "000009"})["signature"] != p1["signature"]


def test_submit_batch_order_recalculates_before_import(tmp_path, monkeypatch):
    """G2：提交前按最新现价重构信号并回报价格变动，杜绝旧预览直报。"""
    db, sid = _preview_env(tmp_path, monkeypatch, price="10.00")
    seen = {}

    def fake_import(db_, sid_, engines, content=None):
        seen["content"] = content
        return True, {"summary": {"total": 1, "ok": 1, "rejected": 0},
                      "imported": [{"status": "ok"}]}

    monkeypatch.setattr(lsvc, "import_external_signals", fake_import)
    monkeypatch.setattr(batch_order, "fetch_prices", lambda codes: (
        {c: {"symbol": c + ".SZ", "price": Decimal("10.20"), "name": "T" + c}
         for c in codes}, []))
    ok, res = batch_order.submit_batch_order(
        db, sid, {sid: SimpleNamespace(_clear_buy_halt=False)},
        {"codes": "000009", "previous_prices": {"000009": 10.00}})
    assert ok is True and res["recalculated"] is True
    assert "\t10.20\t" in seen["content"]
    assert res["price_changes"] == [{
        "code": "000009", "old_price": 10.0, "new_price": 10.2,
        "change_pct": 2.0}]


def test_submit_batch_order_blocked_by_clear_halt(tmp_path, monkeypatch):
    """G1+G2：清仓联动停买中拒绝批量报单，不进入导入链。"""
    db, sid = _preview_env(tmp_path, monkeypatch)
    called = []
    monkeypatch.setattr(lsvc, "import_external_signals",
                        lambda *a, **k: (called.append(1), (True, {}))[1])
    ok, res = batch_order.submit_batch_order(
        db, sid, {sid: SimpleNamespace(_clear_buy_halt=True)},
        {"codes": "000009"})
    assert ok is False and res[0] == 409
    assert called == []


def test_liquidate_all_links_clear_halt_before_selling():
    """G1：真清仓先停信号源与 BUY 再下卖单，dry_run 零副作用。"""
    calls = []
    eng = SimpleNamespace(
        _bridge_online=True,
        set_clear_buy_halt=lambda halted, reason=None: calls.append(("halt", halted)),
        emergency_liquidate_all=lambda **kw: (calls.append(("clear", kw)),
                                              {"submitted": 1})[1])
    ok, res = lsvc.liquidate_all(
        _mem_db(), "LIQUIDATE", "清仓测试", {3: eng}, dry_run=False,
        clear_mode="counter_available", session_ids=[3])
    assert ok is True and res["clear_halt_linked"] is True
    assert calls[0] == ("halt", True) and calls[1][0] == "clear"

    calls.clear()
    ok, res = lsvc.liquidate_all(
        _mem_db(), "LIQUIDATE", "清仓测试", {3: eng}, dry_run=True,
        session_ids=[3])
    assert ok is True and res["clear_halt_linked"] is False
    assert all(c[0] != "halt" for c in calls)


def test_engine_clear_halt_stops_signal_loop_and_strips_buys():
    """G1：联动停买时停文件轮询 + 剥所有来源 BUY，SELL 保留。"""
    from tq_iquant_shared.constants import SignalType, TradeType
    from core.engine.event import OrderEvent
    from core.engine.live.timing import now_shanghai
    from core.engine.live_engine import LiveEngine

    eng = SimpleNamespace(_stop_requested=False, _clear_buy_halt=True,
                          execution_mode="manual",
                          _quote_poll_active=lambda now: True)
    assert LiveEngine._signal_tick_active(eng, now_shanghai()) is False
    eng._clear_buy_halt = False
    assert LiveEngine._signal_tick_active(eng, now_shanghai()) is True

    bars = [OrderEvent(strategy_id=1, portfolio_id=1, stock_code="000009",
                       trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
                       quantity=100, price=Decimal("6.10"),
                       bar_time=now_shanghai(), signal_name="t", period="1m"),
            OrderEvent(strategy_id=1, portfolio_id=1, stock_code="000009",
                       trade_type=TradeType.SELL, signal_type=SignalType.CLOSE,
                       quantity=100, price=Decimal("6.10"),
                       bar_time=now_shanghai(), signal_name="t", period="1m")]
    eng2 = SimpleNamespace(_global_halt=False, _clear_buy_halt=True,
                           _account_risk=SimpleNamespace(halted=False),
                           _rec_live=lambda *a, **k: None, session_id=3)
    out = LiveEngine._apply_account_halt(eng2, SimpleNamespace(portfolio_id=1), bars)
    assert [o.trade_type for o in out] == [TradeType.SELL]


def test_api_clear_halt_status_and_resume():
    """G1：前端对应的查询/解除接口可用。"""
    db = _mem_db()
    app.dependency_overrides[get_db] = lambda: db
    old = live_api._ENGINES.copy()
    live_api._ENGINES.clear()
    halted = {"flag": False}
    eng = SimpleNamespace(
        clear_halt_status=lambda: {"halted": halted["flag"],
                                   "reason": "一键清仓联动停买" if halted["flag"] else None,
                                   "halted_at": None},
        set_clear_buy_halt=lambda v, reason=None: halted.__setitem__("flag", bool(v)))
    live_api._ENGINES[3] = eng
    try:
        c = TestClient(app)
        assert c.get("/api/live/sessions/3/clear-halt").json()["data"]["halted"] is False
        halted["flag"] = True
        assert c.get("/api/live/sessions/3/clear-halt").json()["data"]["halted"] is True
        r = c.post("/api/live/sessions/3/clear-halt/resume")
        assert r.status_code == 200 and r.json()["data"]["halted"] is False
        assert c.post("/api/live/sessions/99/clear-halt/resume").json()["code"] == 409
    finally:
        live_api._ENGINES.clear()
        live_api._ENGINES.update(old)
        app.dependency_overrides.clear()
