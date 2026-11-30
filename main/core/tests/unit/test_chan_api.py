"""缠论线 API 与服务的隔离测试（不碰生产 DB、不下真实订单、不污染全局 db 模块）。"""
from __future__ import annotations

import tempfile
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import pytest


@pytest.fixture
def chan_db():
    """独立 SQLite engine + session，完全不碰 core.db 的全局状态。"""
    td = tempfile.mkdtemp(prefix="chan_test_")
    engine = create_engine(f"sqlite:///{Path(td) / 'chan.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401 注册模型
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _bypass_three_step_gate(monkeypatch):
    """既有用例针对纪律闸/执行链，不针对三步法闸（真实缓存判据依赖数据）——
    默认旁路并保留原函数供专项用例取回；三步法闸自身用例见下方两个。"""
    from core.chan import chan_review_service as review
    original = review.three_step_gate
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, trade_date: {"ok": True, "code": code,
                                                  "wyckoff_score": 3, "ma_score": 6})
    yield original


def test_chan_routes_registered():
    from core.api.chan import router
    paths = {r.path for r in router.routes}
    assert "/api/chan/review/dates" in paths
    assert "/api/chan/backtest/run" in paths
    assert "/api/chan/sheet/build" in paths
    assert "/api/chan/sheet/{sheet_id}/execute" in paths
    assert len(paths) == 25
    assert "/api/chan/holdings" in paths
    assert "/api/chan/sheet/{sheet_id}/fill" in paths
    assert "/api/chan/scheduler" in paths
    assert "/api/chan/scheduler/toggle" in paths
    assert "/api/chan/auto-trade/toggle" in paths


def test_three_step_gate_real_judgement_from_vendored_cache(_bypass_three_step_gate):
    """闸的真实判据：run_signals 子进程按缓存复算（威科夫/均线结构化结论）。"""
    gate = _bypass_three_step_gate("000001", "2025-06-30")
    assert "ok" in gate and "wyckoff_score" in gate and "ma_score" in gate
    assert isinstance(gate["ok"], bool)


def test_three_step_gate_blocks_open_sheet(chan_db, monkeypatch):
    """威科夫不足 → OPEN 命令单被闸拦截、不落库（REDUCE/CLOSE 豁免）。"""
    from core.chan import chan_review_service as review
    from core.chan.chan_execution_service import create_sheet
    from core.models import ChanOrderSheet

    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, td: {"ok": False, "code": code,
                                          "error": "三步法闸未通过：威科夫 0/4（须≥2）",
                                          "wyckoff_score": 0, "ma_score": 5})
    payload = {
        "trade_date": "2025-06-30", "code": "000001",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 10.0, "stop_price": 9.3, "atr": 0.35,
        "account": {"total_asset": 1000000}, "market_state": "震荡",
        "now_iso": "2025-06-30T14:35:00",
    }
    out = create_sheet(chan_db, payload)
    assert out["ok"] is False and "三步法闸" in out["error"]
    assert chan_db.query(ChanOrderSheet).count() == 0
    # 卖出/止损豁免三步法闸（铁律：止损无条件执行）
    sell_payload = dict(payload, signal_type="CLOSE", signal_name="SL",
                        quantity=500)
    out2 = create_sheet(chan_db, sell_payload)
    assert out2.get("ok", True) is not False or "三步法" not in str(out2.get("error"))
    assert int(out2["snapshot"]["quantity"]) == 500


def test_discipline_endpoint_reads_vendored_only():
    from core.chan.chan_review_service import get_discipline
    d = get_discipline()
    assert d["version"] == "1.2"
    assert d["risk_per_trade"] == 0.006
    assert d["frozen"]["position_cap"]["强势"] == 0.30
    assert isinstance(d["sync_ok"], bool)


def test_sheet_requires_manual_approval_before_execute(chan_db):
    from core.chan.chan_execution_service import (
        create_sheet, approve_sheet, execute_sheet,
    )
    db = chan_db
    sheet = create_sheet(db, {
        "trade_date": "2026-11-27", "code": "600519",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 1500.0, "stop_price": 1420.0, "atr": 30.0,
        "account": {"total_asset": 100000000}, "market_state": "震荡",
        "now_iso": "2026-11-27T14:35:00",  # 铁律买入时段内
    })
    assert sheet["status"] == "draft"

    blocked = execute_sheet(sheet["id"], db, engine="iquant")
    assert blocked["ok"] is False and "人工确认" in blocked["error"]

    approved = approve_sheet(sheet["id"], db, operator="tester", approved=True)
    assert approved["status"] == "approved" and approved["operator"] == "tester"

    # 无桥在线时执行应明确失败，但绝不会把状态推到 submitted/下单
    result = execute_sheet(sheet["id"], db, engine="iquant", mode="simulation")
    assert result["ok"] is False


def test_signals_endpoint_no_core_package_collision():
    """信号明细曾因 import core.indicators 解析到平台同名包而 500。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.chan.chan_review_service import get_codes, list_dates
    codes, dates = get_codes(), list_dates()
    assert codes and dates, "vendored 缓存应至少含一只标的与一个日期"

    c = TestClient(app)
    r = c.get("/api/chan/signals", params={"date": dates[-1], "codes": codes[0]})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["code"] == 0
    rows = body["data"]["rows"]
    assert rows and rows[0]["code"] == codes[0]
    assert "ma_score" in rows[0] and "ma_level" in rows[0]
    # 第 8 项缺口：买点与威科夫评分必须来自 vendored 判据，且取值合法
    assert "buy_action" in rows[0] and "buy_signal" in rows[0]
    assert "wyckoff_score" in rows[0] and "wyckoff_passed" in rows[0]
    assert 0 <= rows[0]["wyckoff_score"] <= 4
    # 名称必须来自 TQ 股票列表缓存的个股名，而非 market_name_of 的板块标签
    assert rows[0]["name"] not in ("主板", "创业板", "科创板", "其他")
    assert rows[0]["name"] == "平安银行"

    # 前端实际调用方式：不带 codes，覆盖全部缓存标的（不截断 200 只）
    full = c.get("/api/chan/signals", params={"date": dates[-1]})
    assert full.status_code == 200, full.text[:300]
    full_rows = full.json()["data"]["rows"]
    assert len(full_rows) == len(codes), "不应再截断到 200 只"


def _valid_gate_payload(**overrides):
    """一份按 v1.2 应通过纪律闸的命令单输入。"""
    p = {
        "trade_date": "2025-06-30", "code": "000001",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 10.0, "stop_price": 9.3, "atr": 0.35,
        "account": {"total_asset": 1000000}, "market_state": "震荡",
        "now_iso": "2025-06-30T14:35:00",  # 铁律买入时段内
    }
    p.update(overrides)
    return p


def test_sheet_quantity_comes_from_v12_and_ignores_caller_values(chan_db):
    """数量/仓位/止损必须由服务端按 vendored v1.2 计算，调用方传值不采信。"""
    from core.chan.chan_execution_service import create_sheet
    sheet = create_sheet(chan_db, _valid_gate_payload(
        target_ratio=0.99, stop_price=1.0, tier="④",
        snapshot={"quantity": 999999},
    ))
    assert "error" not in sheet, sheet
    snap = sheet["snapshot"]
    # 100 万 × 5%（档①上限）÷ 10 元 = 5000 股，且为 100 股整数倍
    assert snap["quantity"] == 5000
    assert abs(float(sheet["target_ratio"]) - 0.05) < 1e-9
    assert abs(float(sheet["stop_price"]) - 9.47) < 1e-6
    assert sheet["tier"] == "①"
    computed = snap["discipline_computed"]
    assert computed["discipline_version"] == "1.2"
    assert computed["trade_risk"] <= computed["risk_per_trade"]


def test_discipline_gate_blocks_risky_sheets(chan_db):
    """④档不做 / 资金不足 100 股 / 空头 0 仓 / 月回撤警戒必须被拦截。"""
    from core.chan.chan_execution_service import create_sheet
    from core.models import ChanOrderSheet
    cases = [
        _valid_gate_payload(atr=0.9),
        _valid_gate_payload(account={"total_asset": 15000}),
        _valid_gate_payload(market_state="空头"),
        _valid_gate_payload(monthly_dd=0.06),
    ]
    for payload in cases:
        result = create_sheet(chan_db, payload)
        assert result["ok"] is False
        assert result["error"]
        assert result["detail"]["ok"] is False
    assert chan_db.query(ChanOrderSheet).count() == 0


def test_dynamic_market_cap_auto_from_vendored_index_cache(chan_db):
    """大盘总仓位自动取数：不传指数/状态时按交易日 PIT 读 vendored 上证缓存。"""
    from core.chan.chan_discipline_service import evaluate
    # 2025-06-30 上证收盘 3444.43 < 破位线 → 破位档 10% 上限
    gate = evaluate(chan_db, _valid_gate_payload(
        trade_date="2025-06-30", signal_type="CLOSE", now_iso="2025-06-30T10:00:00",
        index_close=None, market_state=None,
    ))
    assert gate["ok"] is True, gate
    assert gate["computed"]["market_source"] == "auto"
    assert gate["computed"]["market_state"] == "破位"
    assert abs(gate["computed"]["market_cap"] - 0.10) < 1e-9
    assert gate["market"]["index_close"] > 0

    # 调用方显式数值优先于缓存
    explicit = evaluate(chan_db, _valid_gate_payload(
        trade_date="2025-06-30", signal_type="CLOSE", now_iso="2025-06-30T10:00:00",
        index_close=3700.0, index_ma20=3600.0, market_state=None,
    ))
    assert explicit["computed"]["market_source"] == "payload"
    assert explicit["computed"]["market_state"] == "强势"


def test_buy_time_window_from_vendored_iron_rules(chan_db):
    """买入时段闸从 vendored 铁律文本解析；卖出/止损不受时段限制。"""
    from core.chan.chan_discipline_service import evaluate
    at_open = evaluate(chan_db, _valid_gate_payload(
        signal_type="OPEN", now_iso="2025-06-30T14:35:00", market_state="震荡"))
    assert at_open["ok"] is True, at_open
    tw = at_open["time_window"]
    assert tw["window"] == "14:30-14:50" and tw["ok"] is True
    assert "买入只在14:30-14:50" in str(tw["rule"])

    off_window = evaluate(chan_db, _valid_gate_payload(
        signal_type="ADD", now_iso="2025-06-30T10:15:00", market_state="震荡"))
    assert off_window["ok"] is False
    assert any("买入时段" in v or "不在买入时段" in v for v in off_window["violations"])

    # 止损/卖出是无条件铁律，时段外仍允许
    sell = evaluate(chan_db, _valid_gate_payload(
        signal_type="CLOSE", now_iso="2025-06-30T10:15:00", market_state="震荡"))
    assert sell["ok"] is True
    assert sell["time_window"]["required"] is False


def test_execute_rejects_forged_sheet_without_discipline_input(chan_db):
    """绕过生成端手工写入的命令单不得执行（无 v1.2 数量即拒绝）。"""
    from datetime import date
    from core.models import ChanOrderSheet
    from core.chan.chan_execution_service import execute_sheet
    forged = ChanOrderSheet(
        trade_date=date(2025, 6, 30), code="600519",
        signal_name="CHAN_B2", signal_type="OPEN",
        status="approved", snapshot='{}',
    )
    chan_db.add(forged)
    chan_db.commit()
    result = execute_sheet(forged.id, chan_db, engine="iquant")
    assert result["ok"] is False
    assert "100 股" in result["error"]


def test_sheet_build_api_rejects_risky_payload():
    """HTTP 层：违规单返回业务码 422（平台 envelope 约定 HTTP 恒 200）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    c = TestClient(app)
    body = _valid_gate_payload(atr=0.9)
    resp = c.post("/api/chan/sheet/build", json=body)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["code"] == 422
    assert payload["data"]["ok"] is False
    assert payload["data"]["computed"]["quantity"] == 0


def test_fill_sheet_and_holdings_monitor(chan_db):
    """成交回执 submitted→filled 后，持仓监控按 vendored 判据产出信号。"""
    from datetime import date
    from core.chan.chan_execution_service import create_sheet, approve_sheet
    from core.chan.chan_holdings_service import fill_sheet, evaluate
    from core.models import ChanOrderSheet

    sheet = create_sheet(chan_db, {
        "trade_date": "2025-06-30", "code": "000001", "name": "平安银行",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 12.0, "stop_price": 11.2, "atr": 0.35,
        "account": {"total_asset": 1000000}, "market_state": "震荡",
        "now_iso": "2025-06-30T14:35:00",
    })
    assert "error" not in sheet
    approve_sheet(sheet["id"], chan_db, operator="tester")

    # 未 submitted 时不可回执
    assert fill_sheet(sheet["id"], chan_db, 1000, 12.0)["ok"] is False
    # 超量回执被拒
    chan_db.get(ChanOrderSheet, sheet["id"]).status = "submitted"
    chan_db.commit()
    assert fill_sheet(sheet["id"], chan_db, 999999, 12.0)["ok"] is False
    r = fill_sheet(sheet["id"], chan_db, 1000, 12.0, broker_order_id="B123")
    assert r["ok"] is True
    assert fill_sheet(sheet["id"], chan_db, 1000, 12.0)["ok"] is False  # 幂等：不可重复回执

    out = evaluate(chan_db, "2026-11-25")
    assert out["asof"] == "2026-11-25" and out["position_count"] == 1
    row = out["rows"][0]
    assert row["code"] == "000001" and row["signal"] in ("持有", "止损", "止盈", "警惕")
    assert row["price"] > 0 and "action" in row


def test_holdings_endpoint_and_fill_endpoint():
    from fastapi.testclient import TestClient
    from core.main import app
    c = TestClient(app)
    r = c.get("/api/chan/holdings", params={"asof": "2026-11-25"})
    assert r.status_code == 200 and r.json()["code"] == 0
    assert "rows" in r.json()["data"]
    bad = c.post("/api/chan/sheet/999999/fill", json={"filled_qty": 100, "filled_price": 10})
    assert bad.status_code == 200 and bad.json()["code"] == 422


def test_no_platform_backtest_record_written(chan_db):
    from core.chan.chan_backtest_service import run_backtest
    from core.models import BacktestRecord, ChanBacktestRun
    db = chan_db
    before = db.query(BacktestRecord).count()
    result = run_backtest(db, "2025-03-01", "2025-09-30", ["NO_SUCH_CODE"], "t")
    assert result["status"] == "failed"
    assert db.query(BacktestRecord).count() == before
    assert db.query(ChanBacktestRun).count() == 1
