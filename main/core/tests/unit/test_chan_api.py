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


def test_chan_account_endpoint_exposes_platform_scope(monkeypatch):
    """GET /api/chan/account 与绑定/执行 preflight 同一口径（三态判定）。"""
    from core.chan import chan_broker
    from core.services import live_service
    monkeypatch.setattr(chan_broker, "_chan_cfg", lambda: {
        "default_engine": "tdx_tq", "execution_mode": "live",
        "account": {"tdx": "6611223344", "allow_shared_platform": True}})
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    from fastapi.testclient import TestClient
    from core.main import app

    r = TestClient(app).get("/api/chan/account",
                            params={"engine": "tdx_tq", "mode": "live"})
    body = r.json()
    assert body["code"] == 0
    d = body["data"]
    assert d["platform_scope"]["state"] == "different"
    assert d["shared_with_platform"] is False
    assert d["platform_scope"]["platform_field"] == "平台账户"
    assert d["platform_scope"]["chan_field"] == "缠论账户"


def test_chan_routes_registered():
    from core.api.chan import router
    paths = {r.path for r in router.routes}
    assert "/api/chan/review/dates" in paths
    assert "/api/chan/backtest/run" in paths
    assert "/api/chan/sheet/build" in paths
    assert "/api/chan/sheet/{sheet_id}/execute" in paths
    # + DELETE /backtest/{run_id}、DELETE /sheet/{sheet_id}、POST /sheet/{sheet_id}/hide
    # + 持仓对账 GET /reconcile、POST /reconcile/run、POST /reconcile/fix
    # + POST /sheet/{sheet_id}/void（approved 作废出口，2026-12-01）
    # + GET /review/intraday（复盘盘中 30 分钟信号复核，2026-12-01）
    # + GET /universe、POST /universe/rebuild（候选票池披露/重建，2026-12-01）
    # + GET /review/caliber（后版口径并列视图，2026-12-01）
    # + POST /review/caliber/job、GET /review/caliber/job/{job_id}
    #   （对照异步任务：提交返回 job_id，轮询排队/计算中/完成/失败，2026-12-02）
    # + GET /review/recalc（报告旁路重算，不改写原报告，2026-12-02）
    # + GET /review/chain、POST /review/chain/run（链路披露/手动跑全市场链路，2026-12-01）
    # + GET /pools（三套口径并列展示，2026-12-01）
    # + GET /account（账户绑定三态判定：same/different/unknown，2026-12-01）
    # + POST /sheet/{sheet_id}/retry（pending_send 待发送重试，2026-12-01）
    # + GET /drill（演练模式只读数据，2026-12-02）
    # + GET /holdings/account、GET /holdings/scope、POST /holdings/scope
    #   （复盘第七节结构化持仓 / 外部持仓授权，2026-12-02）
    # + GET /entry-profile、POST /entry-profile（入场口径档位，2026-12-02）
    # + GET /confirm-mode、POST /confirm-mode（30 分钟确认口径，2026-12-04）
    # 2026-12-08：GET /sheet/{sheet_id}/events 死代码已下线（commit a6ac01d），
    # 路由总数由 58 调整为 57；该端点不应再出现在 paths 中。
    # 2026-12-09：+POST /sheet/{sheet_id}/reconcile-frozen（冻结单核销），总数 58。
    assert len(paths) == 58
    assert "/api/chan/sheet/{sheet_id}/events" not in paths
    assert "/api/chan/sheet/{sheet_id}/reconcile-frozen" in paths
    assert "/api/chan/review/caliber/job" in paths
    assert "/api/chan/review/caliber/job/{job_id}" in paths
    assert "/api/chan/review/recalc" in paths
    assert "/api/chan/entry-profile" in paths
    assert "/api/chan/confirm-mode" in paths
    assert "/api/chan/drill" in paths
    assert "/api/chan/sheet/{sheet_id}/retry" in paths
    assert "/api/chan/holdings/account" in paths
    assert "/api/chan/holdings/scope" in paths
    assert "/api/chan/backtest/{run_id}" in paths
    assert "/api/chan/sheet/{sheet_id}" in paths
    assert "/api/chan/sheet/{sheet_id}/hide" in paths
    assert "/api/chan/holdings" in paths
    assert "/api/chan/reconcile" in paths
    assert "/api/chan/reconcile/run" in paths
    assert "/api/chan/reconcile/fix" in paths
    assert "/api/chan/sheet/{sheet_id}/fill" in paths
    assert "/api/chan/scheduler" in paths
    assert "/api/chan/scheduler/toggle" in paths
    assert "/api/chan/auto-trade/toggle" in paths
    # 交易引擎在线探测（只读台账）+ 显式探测
    assert "/api/chan/engine-status" in paths
    assert "/api/chan/engine-probe" in paths
    # 拉取账户 / 锁定账户
    assert "/api/chan/accounts" in paths
    assert "/api/chan/account/bind" in paths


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
        "monthly_dd": 0.0,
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
        "monthly_dd": 0.0,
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

    # 前端实际调用方式：不带 codes —— 按当前链路口径取池，不截断 200 只
    full = c.get("/api/chan/signals", params={"date": dates[-1]})
    assert full.status_code == 200, full.text[:300]
    full_body = full.json()["data"]
    full_rows = full_body["rows"]
    source = full_body.get("pool_source")
    if source == "tq_full_market":
        # 主线口径：当日全市场筛选池（>=200 只也可能 <200，不再按 200 截断）
        from core.chan import chan_caliber_service as caliber
        pool = caliber.last_run(dates[-1]) or {}
        expected = {str(x).zfill(6) for x in (pool.get("screened_pool") or [])}
        assert expected, "主线口径下当日链路留档应给出非空 screened_pool"
    else:
        # 数据下限：池里有票但当日无日线（缓存未刷新 / 次新 / 长期停牌）不返回行，
        # 但必须显式披露（excluded_no_bar），不得静默丢弃。
        assert source in ("cache_files", "cache_files(no_market_first_pool)")
        expected = set(codes)

    # 与「当日数据覆盖度」解耦的不变式：出行 + 被排除票 == 池大小。
    # 具体出多少行取决于当日有多少票有日线（2026-12-02 实测池 212 只全部出行；
    # 2026-12-01 实测池 372 只、当日有日线 312 只 → 312 行 + 60 只被排除），
    # 因此只校验「池 = 出行 ∪ 排除」，不把任何一天的覆盖度写成固定期望。
    row_codes = [r["code"] for r in full_rows]
    miss = set((full_body.get("excluded_no_bar") or {}).get("codes") or [])
    assert set(row_codes) <= expected, "返回行必须全部属于本次口径的池"
    assert len(row_codes) == len(set(row_codes)), "返回行内 code 不得重复"
    assert miss == expected - set(row_codes), "excluded_no_bar 必须精确等于池中无当日K线票"
    assert len(row_codes) + len(miss) == len(expected), "池 - 无当日K线票 = 返回行数"


def test_signals_endpoint_sanitizes_nan(monkeypatch):
    """接口序列化前净化：服务层漏出 NaN 也不能再整页 500（2026-12-02）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.chan import chan_review_service as review

    monkeypatch.setattr(review, "get_signals", lambda day, codes=None: {
        "date": day, "cached": False,
        "rows": [{"code": "301660", "close": float("inf"),
                  "chg_60_pct": float("nan")}],
    })

    r = TestClient(app).get("/api/chan/signals",
                            params={"date": "2026-12-02", "codes": "301660"})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["code"] == 0
    row = body["data"]["rows"][0]
    assert row["close"] is None and row["chg_60_pct"] is None


def _valid_gate_payload(**overrides):
    """一份按 v1.2 应通过纪律闸的命令单输入。"""
    p = {
        "trade_date": "2025-06-30", "code": "000001",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 10.0, "stop_price": 9.3, "atr": 0.35,
        "account": {"total_asset": 1000000}, "market_state": "震荡",
        "now_iso": "2025-06-30T14:35:00",  # 铁律买入时段内
        # 月度回撤显式给 0（已知）：未给=未知会按 fail-closed 暂停开仓，
        # 本文件测的是其它闸，故显式喂一个「已测算」的值。
        "monthly_dd": 0.0,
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
        "monthly_dd": 0.0,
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


def test_main_startup_starts_chan_order_worker():
    """在途单守护必须随主服务启动。

    此前只在「本进程执行过一笔单」时惰性启动：进程重启后已 submitted 的单无人
    回填/撤单，缠论持仓不更新（止损线跟着丢）。这里做源码级守卫，避免被改回去。
    """
    src = (Path(__file__).resolve().parents[2] / "main.py").read_text(encoding="utf-8")
    assert "chan_order_worker import ensure_started" in src


def test_reconcile_status_endpoint():
    """对账状态端点只读状态文件（不连柜台）：时间/结果/差异条数/清单可查。"""
    from fastapi.testclient import TestClient
    from core.main import app

    r = TestClient(app).get("/api/chan/reconcile")
    assert r.status_code == 200 and r.json()["code"] == 0
    data = r.json()["data"]
    assert {"last_run_at", "last_result", "n_open", "open", "rule"} <= set(data)
    assert data["threshold"] == 100 and data["fix_min_days"] == 2


def test_engine_status_and_probe_endpoints():
    """引擎在线台账只读内存（不含在线判定的网络调用），探测端点校验引擎名。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.chan import chan_engine_probe as probe

    c = TestClient(app)
    # 探测台账是进程内全局：同 session 内先跑过实盘执行链的用例会留下记录，
    # 这里清空后再断言「未探测=未知」，避免用例顺序影响结论。
    probe.reset()
    r = c.get("/api/chan/engine-status", params={"mode": "live"})
    assert r.status_code == 200 and r.json()["code"] == 0
    data = r.json()["data"]
    assert data["mode"] == "live"
    assert {e["engine"] for e in data["engines"]} == {"iquant", "goldminer", "tdx_tq", "ths_ui"}
    assert all("online" in e and "positions" in e for e in data["engines"])
    # 台账未探测 → 未知，不是「离线」（不能把没查过当成有问题）
    assert all(e["online"] is None for e in data["engines"])

    bad = c.post("/api/chan/engine-probe", json={"engine": "no_such_engine"})
    assert bad.status_code == 200 and bad.json()["code"] == 422
    assert "不支持的引擎" in bad.json()["message"]
    probe.reset()


def test_account_endpoints_enumerate_and_bind():
    """拉取账户只读；锁定账户必须带非空 account；引擎名都要校验。"""
    from fastapi.testclient import TestClient
    from core.main import app

    c = TestClient(app)
    bad = c.get("/api/chan/accounts", params={"engine": "nope"})
    assert bad.status_code == 200 and bad.json()["code"] == 422

    empty = c.post("/api/chan/account/bind", json={"engine": "tdx_tq", "account": ""})
    assert empty.status_code == 200 and empty.json()["code"] == 422
    assert "不能为空" in empty.json()["message"]

    bad_engine = c.post("/api/chan/account/bind",
                        json={"engine": "nope", "account": "123"})
    assert bad_engine.json()["code"] == 422


def test_bind_account_422_when_verify_fails(monkeypatch):
    """校验通过才写盘：校验失败 → 422 且不写配置（API 层证据）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.chan import chan_broker

    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda engine, account, mode="live": {
                            "ok": False, "engine": engine, "account": account,
                            "error": "账号未通过柜台校验"})
    called = []
    monkeypatch.setattr(chan_broker, "_write_account_config",
                        lambda k, v: called.append((k, v)) or True)

    c = TestClient(app)
    r = c.post("/api/chan/account/bind",
               json={"engine": "tdx_tq", "account": "6611223344"})
    assert r.json()["code"] == 422
    assert "未写入配置" in r.json()["message"]
    assert called == []                      # 一个字节都没写


def test_no_platform_backtest_record_written(chan_db):
    from core.chan.chan_backtest_service import run_backtest
    from core.models import BacktestRecord, ChanBacktestRun
    db = chan_db
    before = db.query(BacktestRecord).count()
    result = run_backtest(db, "2025-03-01", "2025-09-30", ["NO_SUCH_CODE"], "t")
    assert result["status"] == "failed"
    assert db.query(BacktestRecord).count() == before
    assert db.query(ChanBacktestRun).count() == 1


# ---------------- 删除 / 隐藏归档（2026-12-01） ----------------

def _mk_run(db, **kw):
    """造一条回测记录（不跑引擎）：用于删除/级联用例。"""
    import json as _json
    from datetime import date
    from core.models import ChanBacktestRun

    base = dict(name="删除用例", start_date=date(2025, 3, 1),
                end_date=date(2025, 3, 31), status="completed")
    base.update(kw)
    r = ChanBacktestRun(**base)
    r.detail_json = _json.dumps({
        "trades": [{"code": "000001", "sell_date": "2025-03-10", "pnl_pct": 1.5}],
        "evaluations": {"total_return": 0.015},
    }, ensure_ascii=False)
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def _mk_sheet(db, **kw):
    """直接落一条命令单（绕过纪律闸）：删除/隐藏是状态机用例，不重算数值。"""
    from datetime import date
    from core.models import ChanOrderSheet

    base = dict(trade_date=date(2025, 6, 30), code="000001",
                signal_name="CHAN_B2", signal_type="OPEN", status="draft")
    base.update(kw)
    r = ChanOrderSheet(**base)
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def test_backtest_delete_cascades_artifacts_and_audit(chan_db, tmp_path, monkeypatch):
    """回测删除：行（含 detail_json 里的成交/指标）+ 落盘报告一起清，且落审计。"""
    import json as _json
    from core.chan import chan_backtest_service as bt
    from core.models import ChanAuditLog, ChanBacktestRun

    # 报告目录锚到临时目录：绝不让用例碰到仓库 data/ 下的真实报告
    monkeypatch.setattr(bt, "_REPORT_DIR", tmp_path)
    report = tmp_path / "chan_backtest_report.html"
    report.write_text("<html>report</html>", encoding="utf-8")
    run = _mk_run(chan_db, report_path=str(report))

    out = bt.delete_run(run.id, chan_db, operator="tester", reason="清理旧回测")
    assert out["ok"] is True and out["run_id"] == run.id
    assert chan_db.get(ChanBacktestRun, run.id) is None
    assert not report.exists(), "落盘报告必须一并删除，不能留孤儿文件"
    assert out["deleted"]["files_removed"] == [str(report)]
    assert out["deleted"]["n_trades"] == 1

    audit = chan_db.query(ChanAuditLog).one()
    assert audit.action == "backtest_delete"
    assert audit.target_type == "chan_backtest_run" and audit.target_id == run.id
    assert audit.operator == "tester" and audit.reason == "清理旧回测"
    assert _json.loads(audit.detail)["n_trades"] == 1


def test_backtest_delete_rejects_running_and_missing(chan_db, tmp_path, monkeypatch):
    from core.chan import chan_backtest_service as bt

    monkeypatch.setattr(bt, "_REPORT_DIR", tmp_path)
    running = _mk_run(chan_db, status="running")
    out = bt.delete_run(running.id, chan_db)
    assert out["ok"] is False and out["code"] == 409
    assert "正在运行" in out["error"]
    assert chan_db.get(type(running), running.id) is not None

    missing = bt.delete_run(999999, chan_db)
    assert missing["ok"] is False and missing["code"] == 404


def test_backtest_delete_keeps_row_when_artifact_undeletable(chan_db, tmp_path, monkeypatch):
    """产物删不掉就不删库（否则留下无法定位的孤儿文件），返回可读路径。"""
    from core.chan import chan_backtest_service as bt
    from core.models import ChanBacktestRun

    monkeypatch.setattr(bt, "_REPORT_DIR", tmp_path)
    run = _mk_run(chan_db)
    # 目录无法被 unlink → 模拟「报告文件被占用/占位」的产物删除失败
    occupied = tmp_path / "chan_backtest_report.html"
    occupied.mkdir()
    run.report_path = str(occupied)
    chan_db.commit()

    out = bt.delete_run(run.id, chan_db)
    assert out["ok"] is False and out["code"] == 500
    assert "落盘报告删除失败" in out["error"]
    assert chan_db.get(ChanBacktestRun, run.id) is not None


def test_sheet_delete_only_draft_rejected_canceled(chan_db):
    from core.chan.chan_execution_service import delete_sheet
    from core.models import ChanAuditLog, ChanOrderSheet

    for status in ("draft", "rejected", "canceled"):
        r = _mk_sheet(chan_db, status=status)
        out = delete_sheet(r.id, chan_db, operator="tester", reason="清理")
        assert out["ok"] is True and out["status"] == status
        assert chan_db.get(ChanOrderSheet, r.id) is None
    assert chan_db.query(ChanOrderSheet).count() == 0
    assert chan_db.query(ChanAuditLog).count() == 3

    # 已提交柜台 / 已成交 → 409，且记录必须还在（审计链不断）
    for status in ("submitted", "filled"):
        r = _mk_sheet(chan_db, status=status)
        out = delete_sheet(r.id, chan_db)
        assert out["ok"] is False and out["code"] == 409
        assert "隐藏" in out["error"]
        assert chan_db.get(ChanOrderSheet, r.id) is not None


def test_sheet_approved_in_flight_cannot_delete_or_hide(chan_db):
    from core.chan.chan_execution_service import delete_sheet, set_sheet_hidden

    r = _mk_sheet(chan_db, status="approved")
    out = delete_sheet(r.id, chan_db)
    assert out["ok"] is False and out["code"] == 409 and "在途" in out["error"]
    hid = set_sheet_hidden(r.id, chan_db, True)
    assert hid["ok"] is False and hid["code"] == 409 and "在途" in hid["error"]


def test_sheet_void_approved_then_deletable(chan_db):
    """approved（未提交、无 order_ref）→ 作废为 canceled → 可按 canceled 规则删除。"""
    from core.chan.chan_execution_service import delete_sheet, void_sheet
    from core.models import ChanAuditLog, ChanOrderSheet

    r = _mk_sheet(chan_db, status="approved")
    out = void_sheet(r.id, chan_db, operator="tester", reason="重复建单")
    assert out["ok"] is True and out["status"] == "canceled"
    row = chan_db.get(ChanOrderSheet, r.id)
    assert row.status == "canceled"
    assert "重复建单" in (row.note or "") and "approved→canceled" in (row.note or "")
    audit = chan_db.query(ChanAuditLog).filter(
        ChanAuditLog.action == "sheet_void").one()
    assert audit.operator == "tester" and "重复建单" in (audit.reason or "")
    # 作废后按 canceled 规则可删（死行出口闭环）
    deleted = delete_sheet(r.id, chan_db, operator="tester", reason="清理")
    assert deleted["ok"] is True
    assert chan_db.get(ChanOrderSheet, r.id) is None


def test_sheet_void_rejects_other_status_and_broker_traces(chan_db):
    """已提交/已成交/草稿一律不作废；approved 但已有柜台痕迹同样拒绝。"""
    from core.chan.chan_execution_service import void_sheet
    from core.models import ChanOrderSheet

    for status in ("submitted", "filled", "draft", "canceled"):
        r = _mk_sheet(chan_db, status=status)
        out = void_sheet(r.id, chan_db, operator="tester", reason="作废")
        assert out["ok"] is False and out["code"] == 409
        assert chan_db.get(ChanOrderSheet, r.id).status == status

    r = _mk_sheet(chan_db, status="approved")
    r.order_ref = "TQ0001"
    chan_db.commit()
    out = void_sheet(r.id, chan_db, operator="tester", reason="作废")
    assert out["ok"] is False and "柜台痕迹" in out["error"]
    assert chan_db.get(ChanOrderSheet, r.id).status == "approved"


def test_sheet_void_validates_operator_and_reason(chan_db):
    """操作人 2–20 字、作废原因 2–200 字（与阻断页同口径）。"""
    from core.chan.chan_execution_service import void_sheet
    from core.models import ChanOrderSheet

    r = _mk_sheet(chan_db, status="approved")
    assert "操作人需 2–20 字" in void_sheet(
        r.id, chan_db, operator="a", reason="作废")["error"]
    assert "作废原因需 2–200 字" in void_sheet(
        r.id, chan_db, operator="tester", reason="x")["error"]
    assert "操作人需 2–20 字" in void_sheet(
        r.id, chan_db, operator="x" * 21, reason="作废")["error"]
    assert "作废原因需 2–200 字" in void_sheet(
        r.id, chan_db, operator="tester", reason="x" * 201)["error"]
    assert chan_db.get(ChanOrderSheet, r.id).status == "approved"


def test_sheet_hide_archive_filters_default_list(chan_db):
    """隐藏：默认列表不显示、可切换查看、可恢复；每次动作落审计。"""
    from core.chan.chan_execution_service import list_sheets, set_sheet_hidden
    from core.models import ChanAuditLog

    submitted = _mk_sheet(chan_db, status="submitted")
    filled = _mk_sheet(chan_db, status="filled")
    draft = _mk_sheet(chan_db, status="draft")

    out = set_sheet_hidden(submitted.id, chan_db, True, operator="tester", reason="归档")
    assert out["ok"] is True and out["hidden"] is True

    ids = [s["id"] for s in list_sheets(chan_db)]
    assert submitted.id not in ids
    assert filled.id in ids and draft.id in ids

    rows = list_sheets(chan_db, include_hidden=True)
    row = [s for s in rows if s["id"] == submitted.id][0]
    assert row["hidden"] is True and row["hidden_by"] == "tester"
    assert row["hidden_reason"] == "归档"
    assert row["status"] == "submitted", "隐藏不改 status，守护/持仓聚合照常消费"

    # 幂等：重复隐藏不算失败，也不再写一条审计
    again = set_sheet_hidden(submitted.id, chan_db, True)
    assert again.get("already_hidden") is True
    assert chan_db.query(ChanAuditLog).filter(
        ChanAuditLog.action == "sheet_hide").count() == 1

    back = set_sheet_hidden(submitted.id, chan_db, False, operator="tester")
    assert back["ok"] is True
    assert submitted.id in [s["id"] for s in list_sheets(chan_db)]
    assert chan_db.query(ChanAuditLog).filter(
        ChanAuditLog.action == "sheet_unhide").count() == 1

    # 草稿应直接删除，不提供隐藏
    bad = set_sheet_hidden(draft.id, chan_db, True)
    assert bad["ok"] is False and bad["code"] == 409 and "可直接删除" in bad["error"]
    # 未隐藏的单「恢复」无意义
    noback = set_sheet_hidden(filled.id, chan_db, False)
    assert noback["ok"] is False and noback["code"] == 409


def test_delete_and_hide_api_envelope(chan_db):
    """HTTP 层：状态不满足 → 业务码 409（平台 envelope 约定 HTTP 恒 200）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.api.chan import _db as chan_db_dep
    from core.models import ChanOrderSheet

    submitted = _mk_sheet(chan_db, status="submitted")
    draft = _mk_sheet(chan_db, status="draft")
    app.dependency_overrides[chan_db_dep] = lambda: chan_db
    try:
        c = TestClient(app)
        rejected = c.delete(f"/api/chan/sheet/{submitted.id}")
        assert rejected.status_code == 200
        assert rejected.json()["code"] == 409
        assert "隐藏" in rejected.json()["message"]

        ok_del = c.delete(f"/api/chan/sheet/{draft.id}")
        assert ok_del.json()["code"] == 0
        assert chan_db.get(ChanOrderSheet, draft.id) is None

        hid = c.post(f"/api/chan/sheet/{submitted.id}/hide", json={"hidden": True})
        assert hid.json()["code"] == 0 and hid.json()["data"]["hidden"] is True
        listed = c.get("/api/chan/sheet").json()["data"]
        assert all(s["id"] != submitted.id for s in listed)
        shown = c.get("/api/chan/sheet", params={"include_hidden": True}).json()["data"]
        assert any(s["id"] == submitted.id for s in shown)

        miss = c.delete("/api/chan/backtest/999999")
        assert miss.json()["code"] == 404
    finally:
        app.dependency_overrides.pop(chan_db_dep, None)


def test_review_hint_only_for_stale_archive(monkeypatch):
    """归档已被重算覆盖时不再拼「仍为原归档内容」提示（2026-12-02 就地重算）。

    旧口径归档仍要提示；新口径归档必须原样返回，否则页面顶部会把修前的
    旧笔/中枢数字重新贴回来。
    """
    from core.chan import chan_recalc_service as recalc
    monkeypatch.setattr(recalc, "info", lambda day: {
        "date": "20261201", "url": "/api/chan/review/recalc?date=20261201",
        "original_summary": "向上笔（3610→3585）；中枢[4068-4113]",
        "recalc_summary": "向下笔（3702→3455，截至2026-11-26）；中枢[3574-3702]",
        "original_bi": "向上笔（3610→3585）",
        "original_zhongshu": "[4068-4113]",
        "anomalies": [],
    })
    stale = "**缠论视角：** 日线最近一笔为向上笔（3610→3585）；最近中枢[4068-4113]；MACD无背离"
    assert recalc.prepend_hint(stale, "20261201") != stale
    fixed = "**缠论视角：** 日线最近一笔为向下笔（3702→3455，截至2026-11-26）；最近中枢[3574-3702]（2026-09-01~2026-11-26，现价位于中枢内）"
    assert recalc.prepend_hint(fixed, "20261201") == fixed

