"""缠论调度器 + 持仓期止盈自动化测试。

调度器纯函数化：信号/刷新/盘中判定全部注入桩；时钟注入；
会话工厂注入（不碰 core.db 全局）。真实判据链（create_sheet 纪律闸）
在自动建单用例中真实运行（vendored 子进程）。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(f"sqlite:///{Path(tmp_path) / 'sched.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session
    engine.dispose()


@pytest.fixture(autouse=True)
def _bypass_three_step_gate(monkeypatch):
    """调度器自动建单走真实纪律闸；三步法闸在候选计算层已拦截，此处旁路。"""
    from core.chan import chan_review_service as review
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, td: {"ok": True, "code": code,
                                          "wyckoff_score": 3, "ma_score": 6})
    review._GATE_CACHE.clear()
    review._WY_WINDOW_CACHE.clear()
    review._DATES_CACHE.clear()
    # 候选层批量窗口预计算旁路（真实实现另有用例覆盖）
    monkeypatch.setattr(review, "wyckoff_window_scores",
                        lambda codes, td, window=None: {
                            str(c).zfill(6): {"score": 3, "window": 5, "window_actual": 5,
                                              "dates": [], "detail": {}, "latest": {}}
                            for c in codes})
    # 月度回撤显式「已测算 0」：本文件测调度/建单，不测净值曲线；未给=未知会
    # 按 fail-closed 暂停开仓（专门用例在 test_chan_v12_alignment 覆盖）。
    from core.chan import chan_discipline_service as disc
    monkeypatch.setattr(disc, "_monthly_drawdown_of",
                        lambda db, trade_date: {"monthly_dd": 0.0,
                                                "month": str(trade_date)[:7],
                                                "source": "test(stub)"})


@pytest.fixture
def db(db_factory):
    yield db_factory()


@pytest.fixture(autouse=True)
def _isolate_judge_archive(tmp_path, monkeypatch):
    """判定留档写到临时目录（2026-12-02）。

    之前本文件的 run_boundary 测试直接写进了
    ``vendor/chan_v12/state/intraday_judge/<日期>.json``，在生产留档里留下
    13:30/14:30/14:40 的假记录（confirm_mode/first_hit_bar 全为 null），
    并且掩盖了「调度器只对有候选的边界写档」这一事实。
    """
    from core.chan import chan_judge_archive as archive
    monkeypatch.setattr(archive, "_dir", lambda: tmp_path / "intraday_judge")


@pytest.fixture(autouse=True)
def _fresh_state():
    from core.chan import chan_scheduler as sched
    sched.state["day"] = None
    sched.state["candidates"] = []
    sched.state["triggers"] = []
    sched.state["sheets_created"] = []
    sched.state["tp_created"] = []
    sched.state["auto_executed"] = []
    sched.state["auto_errors"] = []
    sched.state["errors"] = []
    sched.state["boundaries_done"] = []
    sched._last_boundary_key = None
    sched._pending_buy_key = None
    yield
    sched.state["day"] = None
    sched._last_boundary_key = None
    sched._pending_buy_key = None
    sched.set_auto_trade(False)


def _sig_row(code="000333", name="美的集团", buy="买入", wy=3, ma=6):
    return {"code": code, "name": name, "buy_action": buy, "buy_signal": "二买+LPS",
            "entry_price": 92.99, "stop_loss": 90.0, "close": 92.99,
            "wyckoff_score": wy, "ma_score": ma}


def test_candidates_filter_three_step_gate(monkeypatch):
    """候选池 = 缠论买入 且 威科夫≥2 且 均线≥5（三步法闸同标准）。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_review_service as review
    rows = [
        _sig_row("000333", wy=3, ma=6),            # 通过
        _sig_row("000063", name="中兴通讯", wy=1, ma=6),   # 威科夫不足
        _sig_row("000538", name="云南白药", wy=2, ma=3),   # 均线不可操作
        _sig_row("600011", name="华能国际", buy="观望"),   # 无缠论买点
    ]
    by_code = {r["code"]: r for r in rows}
    monkeypatch.setattr(sched, "_run_signals", lambda codes, day: {"rows": rows})
    # 三步法闸覆盖旁路：按行内 wy/ma 真实判定（与 vendored 三步法同标准）
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, td: {"ok": by_code[code]["wyckoff_score"] >= 2
                                          and by_code[code]["ma_score"] >= 5,
                                          "code": code,
                                          "wyckoff_score": by_code[code]["wyckoff_score"],
                                          "ma_score": by_code[code]["ma_score"]})
    now = datetime(2026, 11, 30, 10, 0, 0)
    cands = sched.compute_candidates(now)
    assert [c["code"] for c in cands] == ["000333"]
    # 当日缓存：第二次调用不重算
    monkeypatch.setattr(sched, "_run_signals",
                        lambda codes, day: (_ for _ in ()).throw(AssertionError("不应重算")))
    assert sched.compute_candidates(now) == cands


def test_boundary_refresh_blocked_skips_detection(monkeypatch, db_factory):
    """TQ 通道闸拒绝刷新 → 本轮不做触发判定（陈旧数据不触发，宁可漏不误）。"""
    from core.chan import chan_scheduler as sched

    def _blocked(codes=None, count=15, full=False, **kw):
        return {"ok": False, "reason_code": "gate_blocked", "message": "实盘优先"}

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr("core.chan.chan_data_service.refresh", _blocked)
    out = sched.run_boundary(datetime(2026, 11, 30, 10, 0, 0),
                             session_factory=db_factory)
    assert out["refresh"]["ok"] is False
    assert out["triggers"] == [] and out["sheets"] == []
    assert any(e.get("reason_code") == "gate_blocked" for e in sched.state["errors"])


def test_boundary_1430_auto_builds_open_sheet(monkeypatch, db_factory):
    """14:30 bar 收盘：触发候选自动生成 OPEN 命令单（真实纪律闸算量）；去重。"""
    from core.chan import chan_scheduler as sched
    from core.models import ChanOrderSheet

    monkeypatch.setattr(sched, "_run_signals",
                        lambda codes, day: {"rows": [_sig_row()]})
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    hit_row = {"code": "000333", "name": "美的集团", "status": "ok",
               "entry_ok": True, "detail": "30分MACD金叉；底分型有"}
    monkeypatch.setattr(sched, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None: {"rows": [hit_row]})

    now = datetime(2026, 11, 30, 14, 30, 5)
    out = sched.run_boundary(now, session_factory=db_factory)
    assert len(out["sheets"]) == 1, out
    sheet = out["sheets"][0]
    assert sheet["signal_name"] == "CHAN_B2" and sheet["status"] == "draft"
    db = db_factory()
    row = db.get(ChanOrderSheet, sheet["sheet_id"])
    # 数量由纪律闸服务端计算（100 股整数倍）；三步法快照已写入
    snap = json.loads(row.snapshot)
    assert int(snap["quantity"]) % 100 == 0 and int(snap["quantity"]) >= 100
    assert snap.get("three_step", {}).get("ok") is True

    # 同日再次触发同 code → 去重不重复建单
    out2 = sched.run_boundary(datetime(2026, 11, 30, 14, 40, 0),
                              session_factory=db_factory)
    created2 = [s for s in out2.get("sheets") or []]
    assert created2 == []
    assert db.query(ChanOrderSheet).count() == 1


def test_boundary_other_bars_do_not_build(monkeypatch, db_factory):
    """10:00/13:30 等 bar 收盘只记录触发，不自动建单（建单只在 14:30 bar）。"""
    from core.chan import chan_scheduler as sched
    from core.models import ChanOrderSheet
    monkeypatch.setattr(sched, "_run_signals",
                        lambda codes, day: {"rows": [_sig_row()]})
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    monkeypatch.setattr(sched, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None: {"rows": [
                            {"code": "000333", "status": "ok", "entry_ok": True}]})
    out = sched.run_boundary(datetime(2026, 11, 30, 13, 30, 0),
                             session_factory=db_factory)
    assert out["triggers"] and out["sheets"] == []
    db = db_factory()
    assert db.query(ChanOrderSheet).count() == 0


def test_no_trigger_no_sheet(monkeypatch, db_factory):
    """0 触发 → 宁可空仓等待：不生成任何命令单。"""
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr(sched, "_run_signals",
                        lambda codes, day: {"rows": [_sig_row()]})
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    monkeypatch.setattr(sched, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None: {"rows": [
                            {"code": "000333", "status": "ok", "entry_ok": False,
                             "detail": "30分MACD未金叉；底分型无"}]})
    out = sched.run_boundary(datetime(2026, 11, 30, 14, 30, 5),
                             session_factory=db_factory)
    assert out["triggers"] == [] and out["sheets"] == []


# ---------------- 持仓期分批止盈自动化 ----------------

def _seed_filled_buy(db, code="000333", qty=2000, entry=90.0, stop=87.0):
    from core.models import ChanOrderSheet
    snap = {"quantity": qty, "entry_price": entry,
            "discipline_computed": {"clipped_stop": stop, "entry_price": entry}}
    r = ChanOrderSheet(
        trade_date=date(2026, 11, 27), code=code, name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="filled",
        engine="tdx_tq", snapshot=json.dumps(snap, ensure_ascii=False),
        filled_qty=qty, filled_price=entry, stop_price=stop,
    )
    db.add(r)
    db.commit()
    return r


def _holdings_rows(rows):
    return {"rows": rows, "market_drop": 0.0}


def test_auto_tp_creates_tp1_reduce_sheet(monkeypatch, db):
    """止盈 stage1 → 自动生成 REDUCE/TP1 单（份额 = 原建仓 × 50% 整手）。"""
    from core.chan.chan_holdings_service import auto_take_profit_sheets
    _seed_filled_buy(db, qty=2000, entry=90.0, stop=87.0)
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None, **kw: _holdings_rows([{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止盈",
                            "action": "减仓50%", "detail": "触及1.5R",
                            "tp_stage": 1, "r_mult": 1.6,
                        }]))
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out["created"]) == 1, out
    s = out["created"][0]
    assert s["signal_name"] == "TP1" and s["signal_type"] == "REDUCE"
    assert s["quantity"] == 1000            # 2000 × 50% 整手
    db_sheet = db.get(type(_seed_filled_buy(db)), s["sheet_id"]) if False else None
    from core.models import ChanOrderSheet
    row = db.get(ChanOrderSheet, s["sheet_id"])
    assert row.status == "draft" and int(row.filled_qty or 0) == 0
    # 去重：同日同档已有未完结单 → 第二次跳过
    out2 = auto_take_profit_sheets(db, asof="2026-11-30")
    assert out2["created"] == [] and any(
        "已有未完结" in x["reason"] for x in out2["skipped"])


def test_auto_tp_stage2_and_full_clear(monkeypatch, db):
    from core.chan.chan_holdings_service import auto_take_profit_sheets
    from core.models import ChanOrderSheet
    _seed_filled_buy(db, qty=2000, entry=90.0, stop=87.0)
    # stage1 已成交（TP1 filled 1000）→ 净持仓 1000、tp_stage=1
    db.add(ChanOrderSheet(
        trade_date=date(2026, 11, 30), code="000333", name="美的集团",
        signal_name="TP1", signal_type="REDUCE", status="filled",
        engine="tdx_tq", snapshot="{}", filled_qty=1000, filled_price=95.0))
    db.commit()
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None, **kw: _holdings_rows([{
                            "code": "000333", "name": "美的集团", "quantity": 1000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止盈",
                            "action": "再减30%", "detail": "触及2.5R", "tp_stage": 2,
                        }]))
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out["created"]) == 1
    s = out["created"][0]
    assert s["signal_name"] == "TP2" and s["quantity"] == 600   # 2000×30% 整手


def test_auto_tp_stop_loss_creates_close_sheet(monkeypatch, db):
    """止损判定 → 自动生成 CLOSE/SL 全清草稿（无条件执行铁律，仍走人工确认）。"""
    from core.chan.chan_holdings_service import auto_take_profit_sheets
    _seed_filled_buy(db, qty=2000)
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None, **kw: _holdings_rows([{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止损",
                            "action": "立即清仓", "detail": "跌破结构止损",
                            "stop_type": "结构止损",
                        }]))
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out["created"]) == 1
    s = out["created"][0]
    assert s["signal_name"] == "SL" and s["signal_type"] == "CLOSE"
    assert s["quantity"] == 2000


def test_auto_tp_caution_not_automated(monkeypatch, db):
    """警惕是观察提示，不自动生成卖单（人工裁量）。"""
    from core.chan.chan_holdings_service import auto_take_profit_sheets
    _seed_filled_buy(db, qty=2000)
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None, **kw: _holdings_rows([{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "警惕",
                            "action": "减仓50%", "detail": "顶分型+放量不涨",
                        }]))
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert out["created"] == [] and out["checked"] == 1


# ---------------- 自动交易开关（默认关；开启后 draft 自动批准+执行） ----------------

def _stub_exec(monkeypatch):
    """拦截 approve/execute，记录调用序列，返回可控结果。"""
    calls = {"approve": [], "execute": []}
    from core.chan import chan_execution_service as ex

    def fake_approve(sheet_id, db, operator="", approved=True, note=""):
        calls["approve"].append((sheet_id, operator))
        return {"id": sheet_id, "status": "approved"}

    def fake_execute(sheet_id, db, engine=None, mode="simulation", price=None):
        calls["execute"].append((sheet_id, engine, mode))
        return {"ok": True, "status": "submitted"}

    monkeypatch.setattr(ex, "approve_sheet", fake_approve)
    monkeypatch.setattr(ex, "execute_sheet", fake_execute)
    return calls


def test_auto_trade_off_keeps_draft(monkeypatch):
    """开关关闭（默认）→ 不自动批准/执行，保持人工确认。"""
    from core.chan import chan_scheduler as sched
    calls = _stub_exec(monkeypatch)
    sched.set_auto_trade(False)
    out = sched.auto_execute_sheets(
        None, [{"sheet_id": 1, "code": "000333", "signal_type": "CLOSE"}],
        datetime(2026, 11, 30, 10, 0))
    assert out == [] and calls == {"approve": [], "execute": []}


def test_auto_trade_sell_executes_any_time(monkeypatch):
    """开启后卖单（止盈/止损）不守买入窗口，生成即批准+执行。"""
    from core.chan import chan_scheduler as sched
    calls = _stub_exec(monkeypatch)
    sched.set_auto_trade(True)
    out = sched.auto_execute_sheets(
        None,
        [{"sheet_id": 7, "code": "000333", "signal_type": "REDUCE"},
         {"sheet_id": 8, "code": "000333", "signal_type": "CLOSE"}],
        datetime(2026, 11, 30, 10, 0))
    assert len(out) == 2
    assert calls["approve"] == [(7, "auto_trade"), (8, "auto_trade")]
    assert [c[0] for c in calls["execute"]] == [7, 8]


def test_auto_trade_buy_only_inside_1430_1450(monkeypatch):
    """开启后买单只在 14:30-14:50 自动执行；窗口外保持 draft。"""
    from core.chan import chan_scheduler as sched
    calls = _stub_exec(monkeypatch)
    sched.set_auto_trade(True)
    item = [{"sheet_id": 9, "code": "000333", "signal_type": "OPEN"}]

    out = sched.auto_execute_sheets(None, item, datetime(2026, 11, 30, 10, 0))
    assert out and out[0].get("skipped") == "out_of_buy_window"
    assert calls["approve"] == []

    out = sched.auto_execute_sheets(None, item, datetime(2026, 11, 30, 14, 30))
    assert out and out[0].get("status") == "submitted"
    assert calls["approve"] == [(9, "auto_trade")]


def test_auto_trade_execute_failure_recorded(monkeypatch):
    """执行失败（如栏目互斥/纪律复核）不抛异常，记入 auto_errors。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_execution_service as ex
    monkeypatch.setattr(ex, "approve_sheet",
                        lambda sid, db, operator="", approved=True, note="": {"id": sid})
    monkeypatch.setattr(ex, "execute_sheet",
                        lambda sid, db, engine=None, mode="simulation", price=None:
                        {"ok": False, "error": "栏目互斥：主链实盘会话运行中"})
    sched.set_auto_trade(True)
    out = sched.auto_execute_sheets(
        None, [{"sheet_id": 11, "code": "000333", "signal_type": "CLOSE"}],
        datetime(2026, 11, 30, 10, 0))
    assert out == []
    assert sched.state["auto_errors"][0]["sheet_id"] == 11
    assert "栏目互斥" in sched.state["auto_errors"][0]["error"]


# ---------------- 14:30 唯一买入窗口：补跑 / 重试 / 放弃 ----------------

def _stub_window_chain(monkeypatch, hit: bool = True):
    """盘中判定链桩：一条买入信号 + 30 分确认（建单走真实纪律闸算量）。"""
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr(sched, "_run_signals",
                        lambda codes, day: {"rows": [_sig_row()]})
    monkeypatch.setattr(sched, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None: {"rows": [
                            {"code": "000333", "name": "美的集团", "status": "ok",
                             "entry_ok": hit, "detail": "30分MACD金叉；底分型有"}]})


def test_buy_window_is_half_open_and_auto_execute_stops_at_1450(monkeypatch):
    """窗口上界 [14:30,14:50)：14:50 整点不自动执行（与纪律闸口径一致）。"""
    from core.chan import chan_scheduler as sched
    assert sched._in_buy_window(datetime(2026, 11, 30, 14, 29, 59)) is False
    assert sched._in_buy_window(datetime(2026, 11, 30, 14, 30, 0)) is True
    assert sched._in_buy_window(datetime(2026, 11, 30, 14, 49, 59)) is True
    assert sched._in_buy_window(datetime(2026, 11, 30, 14, 50, 0)) is False

    calls = _stub_exec(monkeypatch)
    sched.set_auto_trade(True)
    out = sched.auto_execute_sheets(
        None, [{"sheet_id": 12, "code": "000333", "signal_type": "OPEN"}],
        datetime(2026, 11, 30, 14, 50))
    assert out and out[0]["skipped"] == "out_of_buy_window"
    assert calls["approve"] == []


def test_1430_refresh_blocked_retries_inside_window(monkeypatch, db_factory):
    """14:30 刷新被 TQ 闸拒绝 → 不放弃，窗口内下一轮重试并照样建单。"""
    from core.chan import chan_scheduler as sched
    calls = []

    def _refresh(codes=None, count=15, full=False, **kw):
        calls.append(1)
        if len(calls) == 1:
            return {"ok": False, "reason_code": "gate_blocked", "message": "实盘优先"}
        return {"ok": True}

    monkeypatch.setattr("core.chan.chan_data_service.refresh", _refresh)
    _stub_window_chain(monkeypatch)

    out1 = sched._tick(datetime(2026, 11, 30, 14, 30, 5), session_factory=db_factory)
    assert out1["sheets"] == []
    assert sched._pending_buy_key == "2026-11-30|14:30"

    out2 = sched._tick(datetime(2026, 11, 30, 14, 31, 0), session_factory=db_factory)
    assert len(out2["sheets"]) == 1, out2
    assert sched._pending_buy_key is None


def test_1430_stale_bar_does_not_judge_and_retries(monkeypatch, db_factory):
    """14:30 收线根还没落（缓存最后一根仍是 14:00）→ 不判定不建单，窗口内重试。"""
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    calls = {"n": 0}

    def _intra(codes, include_forming=False, expected_bar=None):
        calls["n"] += 1
        assert expected_bar == "14:30"
        if calls["n"] == 1:
            return {"rows": [{"code": "000333", "status": "stale_bar",
                              "entry_ok": False, "stale": True,
                              "last_bar": "2026-11-30 14:00"}]}
        return {"rows": [{"code": "000333", "status": "ok", "entry_ok": True,
                          "detail": "30分MACD金叉；底分型有"}]}

    monkeypatch.setattr(sched, "_run_signals", lambda codes, day: {"rows": [_sig_row()]})
    monkeypatch.setattr(sched, "run_intraday", _intra)

    out1 = sched._tick(datetime(2026, 11, 30, 14, 30, 5), session_factory=db_factory)
    assert out1["bar_ready"] is False and out1["sheets"] == []
    assert sched._pending_buy_key == "2026-11-30|14:30"

    out2 = sched._tick(datetime(2026, 11, 30, 14, 31, 0), session_factory=db_factory)
    assert len(out2["sheets"]) == 1, out2
    assert sched._pending_buy_key is None


def test_1432_catch_up_when_boundary_tick_skipped(monkeypatch, db_factory):
    """整点轮次被跳过（线程忙 / 进程 14:32 才起来）→ 窗口内补跑一次并建单。"""
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    _stub_window_chain(monkeypatch)

    out = sched._tick(datetime(2026, 11, 30, 14, 32, 0), session_factory=db_factory)
    assert len(out["sheets"]) == 1, out
    # 补跑成功后不再重复补跑（同一天只建一次单，另有 _has_open_sheet_today 兜底）
    assert sched._tick(datetime(2026, 11, 30, 14, 33, 0),
                       session_factory=db_factory) is None


def test_retry_gives_up_at_1448_and_records_reason(monkeypatch, db_factory):
    """到补跑时限（14:48）仍未完成 → 停止重试并显式记「当日放弃」。"""
    from core.chan import chan_scheduler as sched
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw:
                        {"ok": False, "reason_code": "gate_blocked", "message": "实盘优先"})
    _stub_window_chain(monkeypatch)

    sched._tick(datetime(2026, 11, 30, 14, 30, 5), session_factory=db_factory)
    assert sched._pending_buy_key == "2026-11-30|14:30"
    assert sched._tick(datetime(2026, 11, 30, 14, 49, 0),
                       session_factory=db_factory) is None
    assert sched._pending_buy_key is None
    assert any("当日放弃" in str(e.get("error")) for e in sched.state["errors"])


# ---------------- 分批止盈去重（跨日）+ 移动止盈线持久化 ----------------

def test_auto_tp_pending_sheet_blocks_across_days(monkeypatch, db):
    """昨日未执行的 TP1 草稿今天仍挡住同档建单（同一档不允许卖两次）。"""
    from core.chan.chan_holdings_service import auto_take_profit_sheets
    from core.models import ChanOrderSheet
    _seed_filled_buy(db, qty=2000, entry=90.0, stop=87.0)
    pending = ChanOrderSheet(
        trade_date=date(2026, 11, 29), code="000333", name="美的集团",
        signal_name="TP1", signal_type="REDUCE", status="draft",
        engine="tdx_tq", snapshot=json.dumps({"quantity": 1000}))
    db.add(pending)
    db.commit()
    monkeypatch.setattr("core.chan.chan_holdings_service.run_holdings",
                        lambda positions, asof=None, **kw: _holdings_rows([{
                            "code": "000333", "name": "美的集团", "quantity": 2000,
                            "orig_quantity": 2000, "entry_price": 90.0,
                            "initial_stop": 87.0, "signal": "止盈",
                            "action": "减仓50%", "detail": "触及1.5R",
                            "tp_stage": 1, "r_mult": 1.6,
                        }]))
    out = auto_take_profit_sheets(db, asof="2026-11-30")
    assert out["created"] == []
    assert out["skipped"] and out["skipped"][0]["pending_sheet_id"] == pending.id

    # 昨日单被撤销 → 不再挡（允许按当轮信号重新建单）
    pending.status = "canceled"
    db.commit()
    out2 = auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out2["created"]) == 1


def test_stop_line_persists_and_never_moves_down(monkeypatch, tmp_path):
    """stage>=2 余仓移动止盈线落盘并在重启后注入；只上不下；换仓后作废。"""
    from core.chan import chan_holdings_service as hs
    state = tmp_path / "holdings_state.json"
    monkeypatch.setattr(hs, "_state_path", lambda: state)

    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, **kw: {"rows": [
                            {"code": "000333", "tp_stage": 2, "stop_line": 95.5,
                             "entry_price": 90.0}]})
    pos = [{"code": "000333", "tp_stage": 2, "stop_line": 0.0,
            "entry_price": 90.0, "quantity": 400}]
    hs.run_holdings_stateful(pos, asof="2026-11-30")
    assert json.loads(state.read_text(encoding="utf-8"))["000333"]["stop_line"] == 95.5

    # 进程重启（重新读文件）：旧线注入，且更低的线不会把它改小
    seen = {}

    def _fake(positions, asof=None, **kw):
        seen["stop_line"] = float(positions[0]["stop_line"] or 0)
        return {"rows": [{"code": "000333", "tp_stage": 2, "stop_line": 95.0,
                          "entry_price": 90.0}]}

    monkeypatch.setattr(hs, "run_holdings", _fake)
    pos2 = [{"code": "000333", "tp_stage": 2, "stop_line": 0.0,
             "entry_price": 90.0, "quantity": 400}]
    hs.run_holdings_stateful(pos2, asof="2026-11-30")
    assert seen["stop_line"] == 95.5
    assert json.loads(state.read_text(encoding="utf-8"))["000333"]["stop_line"] == 95.5

    # 同一代码清仓后重新建仓（均价不同）→ 旧线作废，不误触发移动止损
    seen2 = {}

    def _fake2(positions, asof=None, **kw):
        seen2["stop_line"] = float(positions[0]["stop_line"] or 0)
        return {"rows": [{"code": "000333", "tp_stage": 2, "stop_line": 0}]}

    monkeypatch.setattr(hs, "run_holdings", _fake2)
    pos3 = [{"code": "000333", "tp_stage": 2, "stop_line": 0.0,
             "entry_price": 80.0, "quantity": 400}]
    hs.run_holdings_stateful(pos3, asof="2026-11-30")
    assert seen2["stop_line"] == 0.0


def test_signal_name_of_maps_class2_buy_before_plain_buy():
    """中文买点→命令单信号名：类二买含「二买」子串，必须先匹配类二买。

    后端自动建单与前端「投研→实盘」深链共用同一口径；CHAN_B2C 对应
    chan_holdings_service._BUY_TYPE_CN 的「类二买」，降级成 CHAN_B2 会把
    辅助买点错标为主买点。
    """
    from core.chan.chan_scheduler import _signal_name_of

    assert _signal_name_of("一买+Spring") == "CHAN_B1"
    assert _signal_name_of("二买+LPS") == "CHAN_B2"
    assert _signal_name_of("类二买+SOS") == "CHAN_B2C"
    assert _signal_name_of("三买") == "CHAN_B3"
    assert _signal_name_of("CHAN_B2C") == "CHAN_B2C"
    assert _signal_name_of(None) == "CHAN_B2"
