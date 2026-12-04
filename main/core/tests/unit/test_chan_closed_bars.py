"""缠论持仓判定价「只用闭合根」口径测试（2026-11-30）。

覆盖：
  1. 成型根（未收盘 30 分钟根 / 15:00 前当日日线）穿越止损阈值 → 只产
     「成型根告警」，不产止损执行行；
  2. 同一根闭合后（下一轮判定）按闭合根触发执行行；
  3. 开关 chan.holdings_closed_bar_only=False → 回旧行为（含成型根直接触发）；
  4. 成型根告警节流（同标的同档次当日一次，不同档次不互相吞）；
  5. 14:30-14:50 窗口内成型根告警不建单、不自动执行；
  6. 收盘边界：14:59 仍成型只告警 → 15:00 收盘后按闭合根建单。

前四项直接执行 ``chan_engine_runner._HOLDINGS_RUNNER``（注入假 vendored 模块），
验的是子进程里真实的成型判定/丢弃逻辑；后两项在服务/调度层注入行数据。
"""
from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

POSITION = {
    "code": "000333", "name": "美的集团", "quantity": 2000, "orig_quantity": 2000,
    "entry_price": 90.0, "entry_date": "2026-11-20", "initial_stop": 87.0,
    "buy_low": 0.0, "buy_type": "二买", "tp_stage": 0, "stop_line": 0.0,
    "risk_flags": [], "stop_pct": None,
}


def _day_rows(n=40, last_date="2026-11-27", last_close=92.0, close=92.0):
    start = date(2026, 9, 1)
    rows = []
    for i in range(n - 1):
        rows.append({"date": (start + timedelta(days=i)).isoformat(), "open": close,
                     "high": close + 1, "low": close - 1, "close": close,
                     "volume": 1000.0})
    rows.append({"date": last_date, "open": close, "high": close + 1,
                 "low": close - 1, "close": last_close, "volume": 1000.0})
    return rows


def _min30_rows(n=60, last_date="2026-11-30", last_second="103000",
                last_close=85.0, close=92.0):
    rows = []
    for _ in range(n - 1):
        rows.append({"date": "2026-11-27", "second": "150000", "open": close,
                     "high": close + 1, "low": close - 1, "close": close,
                     "volume": 100.0})
    rows.append({"date": last_date, "second": last_second, "open": close,
                 "high": close + 1, "low": close - 1, "close": last_close,
                 "volume": 100.0})
    return rows


def _install_fakes(monkeypatch, frames, calls):
    """把 vendored data/strategy 换成假模块（只保留 runner 关心的接口）。"""
    data_pkg = types.ModuleType("data")
    tdx = types.ModuleType("data.tdx_client")

    def load_kline_cache(code, period, market=None):
        key = (str(code).zfill(6), period) if market is None else ("INDEX", period)
        return pd.DataFrame(frames.get(key) or [])

    tdx.load_kline_cache = load_kline_cache
    tdx.set_asof_date = lambda *_a, **_k: None
    tdx.ensure_week_from_day = lambda *_a, **_k: None
    data_pkg.tdx_client = tdx

    strat = types.ModuleType("strategy")
    hold = types.ModuleType("strategy.holdings")

    def check_stop_loss(item, df, df_week=None, market_drop=0.0, df30=None,
                        index_df=None):
        stop = float(item.get("initial_stop") or 0)
        cur = float(df["close"].iloc[-1])
        cur30 = (float(df30["close"].iloc[-1])
                 if df30 is not None and len(df30) else None)
        trig = cur < stop or (cur30 is not None and cur30 < stop)
        calls["stop"].append({"n_day": len(df),
                              "n30": 0 if df30 is None else len(df30)})
        return {"stop": trig, "reason": "跌破止损（假判据）", "type": "幅度",
                "checks": [], "executable": True, "block": ""}

    def check_take_profit(item, df):
        calls["tp"].append(len(df))
        return {"action": "hold", "detail": "", "executed": False,
                "stage": 0, "r_mult": None}

    hold.check_stop_loss = check_stop_loss
    hold.check_take_profit = check_take_profit
    hold.check_caution = lambda df: {"caution": False, "signal": "", "detail": ""}
    hold.check_hold = lambda df, df_week=None: {"hold": True, "warnings": []}
    hold.update_stop_line = lambda item, df: 0.0
    # 2026-12-02 文档缺口：runner 新增持仓判据 import
    hold.update_initial_stop = lambda item, df: float(item.get("initial_stop") or 0)
    hold.check_time_stop = lambda item, df: {
        "executed": False, "action": "hold", "days": 0, "limit": 5, "detail": ""}
    hold.check_false_breakout = lambda item, df: {
        "executed": False, "action": "hold", "detail": ""}
    hold.check_target_invalid = lambda item, df: {
        "invalid": False, "known": False, "detail": ""}
    strat.holdings = hold

    monkeypatch.setitem(sys.modules, "data", data_pkg)
    monkeypatch.setitem(sys.modules, "data.tdx_client", tdx)
    monkeypatch.setitem(sys.modules, "strategy", strat)
    monkeypatch.setitem(sys.modules, "strategy.holdings", hold)


def _run_runner(monkeypatch, tmp_path, frames, cfg, calls):
    """进程内执行真实的 _HOLDINGS_RUNNER 脚本（判据被假模块替换）。"""
    from core.chan import chan_engine_runner as runner

    _install_fakes(monkeypatch, frames, calls)
    inp = tmp_path / "in.json"
    out = tmp_path / "out.json"
    payload = {"positions": [POSITION], "asof": "2026-11-30", "out": str(out), **cfg}
    inp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["runner", str(tmp_path), str(inp)])
    paths = list(sys.path)
    try:
        exec(compile(runner._HOLDINGS_RUNNER, "<holdings_runner>", "exec"),
             {"__name__": "holdings_runner_test", "__file__": str(tmp_path / "r.py")})
    finally:
        sys.path[:] = paths
    return json.loads(out.read_text(encoding="utf-8"))


def _frames(day_last="2026-11-27", day_close=92.0, m30_second="103000",
            m30_close=85.0):
    return {
        ("000333", "day"): _day_rows(last_date=day_last, last_close=day_close),
        ("000333", "min30"): _min30_rows(last_second=m30_second,
                                         last_close=m30_close),
        ("INDEX", "day"): _day_rows(last_date="2026-11-27", last_close=3900.0,
                                    close=3900.0),
    }


# ---------------- runner 层：成型判定 / 丢弃 / 告警 ----------------

def test_forming_roots_only_alert(monkeypatch, tmp_path):
    """当日成型日线 + 未收盘 30 分钟根均穿越止损 → 只产成型根告警，不产执行行。"""
    calls = {"stop": [], "tp": []}
    out = _run_runner(monkeypatch, tmp_path,
                      _frames(day_last="2026-11-30", day_close=85.0),
                      {"now_iso": "2026-11-30 10:15:00",
                       "closed_bar_only": True, "asof": "2026-11-30"}, calls)
    assert out["closed_bar_only"] is True
    rows = out["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["signal"] == "成型根告警" and row["forming"] is True
    assert row["action"] == "仅提醒（未执行）"
    assert row["level"] == "止损-幅度"
    assert "日线、30分钟" in row["detail"]      # 两根成型根都标注了
    assert "不生成命令单、不下单" in row["detail"]
    # 闭合根与含成型根各跑一次（成型告警来自两次口径的差异）
    assert len(calls["stop"]) == 2
    # 闭合口径：日线 39 根（丢掉今日成型日线）、30 分钟 59 根
    assert calls["stop"][0]["n_day"] == 39 and calls["stop"][0]["n30"] == 59
    assert calls["stop"][1]["n_day"] == 40 and calls["stop"][1]["n30"] == 60


def test_closed_bar_triggers_after_close(monkeypatch, tmp_path):
    """同一根 30 分钟根闭合后（下一轮判定）按闭合根触发止损执行行。"""
    calls = {"stop": [], "tp": []}
    out = _run_runner(monkeypatch, tmp_path,
                      _frames(day_last="2026-11-30", day_close=85.0),
                      {"now_iso": "2026-11-30 10:35:00",
                       "closed_bar_only": True, "asof": "2026-11-30"}, calls)
    rows = out["rows"]
    assert len(rows) == 1
    assert rows[0]["signal"] == "止损" and not rows[0].get("forming")
    # 10:30 那根已闭合 → 30 分钟不丢；日线仍成型（10:35 < 15:00）→ 丢
    assert calls["stop"][0]["n30"] == 60 and calls["stop"][0]["n_day"] == 39


def test_switch_off_restores_forming_behaviour(monkeypatch, tmp_path):
    """开关显式关闭 → 旧行为：成型根直接参与判定并触发执行行。"""
    calls = {"stop": [], "tp": []}
    out = _run_runner(monkeypatch, tmp_path,
                      _frames(day_last="2026-11-30", day_close=92.0),
                      {"now_iso": "2026-11-30 10:15:00",
                       "closed_bar_only": False, "asof": "2026-11-30"}, calls)
    assert out["closed_bar_only"] is False
    row = out["rows"][0]
    assert row["signal"] == "止损" and not row.get("forming")
    assert len(calls["stop"]) == 1          # 不跑含成型根的第二遍
    assert calls["stop"][0]["n30"] == 60    # 含成型 30 分钟根


def test_close_boundary_forming_then_closed(monkeypatch, tmp_path):
    """收盘边界：14:59 未收盘只告警；15:00 收盘后按闭合根执行。"""
    frames = _frames(day_last="2026-11-30", day_close=92.0, m30_second="150000")
    calls = {"stop": [], "tp": []}
    out = _run_runner(monkeypatch, tmp_path, frames,
                      {"now_iso": "2026-11-30 14:59:00",
                       "closed_bar_only": True, "asof": "2026-11-30"}, calls)
    assert out["rows"][0]["signal"] == "成型根告警"
    assert out["rows"][0]["forming"] is True

    out2 = _run_runner(monkeypatch, tmp_path, frames,
                       {"now_iso": "2026-11-30 15:00:30",
                        "closed_bar_only": True, "asof": "2026-11-30"}, calls)
    row2 = out2["rows"][0]
    assert row2["signal"] == "止损" and not row2.get("forming")
    assert row2["judge_bar"] == "2026-11-30"


def test_run_holdings_payload_carries_switch(monkeypatch):
    """run_holdings 把口径开关与判定时刻传给子进程；默认读 config（闭合根）。"""
    from core.chan import chan_engine_runner as runner

    captured = {}

    class Proc:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(argv, **kw):
        cfg = json.loads(Path(argv[-1]).read_text(encoding="utf-8"))
        captured["cfg"] = cfg
        Path(cfg["out"]).write_text("{}", encoding="utf-8")
        return Proc()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "holdings_closed_bar_only", lambda: True)
    runner.run_holdings([], asof="2026-11-30", now_iso="2026-11-30 10:15:00")
    assert captured["cfg"]["closed_bar_only"] is True
    assert captured["cfg"]["now_iso"] == "2026-11-30 10:15:00"

    runner.run_holdings([], closed_bar_only=False)
    assert captured["cfg"]["closed_bar_only"] is False


def test_closed_bar_only_config_default(monkeypatch):
    from core.chan import chan_engine_runner as runner
    monkeypatch.setattr("core.config.load_config", lambda: {"chan": {}})
    assert runner.holdings_closed_bar_only() is True
    monkeypatch.setattr("core.config.load_config",
                        lambda: {"chan": {"holdings_closed_bar_only": False}})
    assert runner.holdings_closed_bar_only() is False


# ---------------- 服务 / 调度层：节流 + 不建单 + 窗口 ----------------

@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(f"sqlite:///{Path(tmp_path) / 'closed.db'}")
    from core.models import Base, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture
def db(db_factory):
    yield db_factory()


@pytest.fixture(autouse=True)
def _reset_forming_throttle():
    from core.chan import chan_holdings_service as hs
    hs._forming_seen_day = None
    hs._forming_seen = set()
    yield
    hs._forming_seen_day = None
    hs._forming_seen = set()


def _seed_filled_buy(db, code="000333", qty=2000, entry=90.0, stop=87.0):
    from core.models import ChanOrderSheet
    snap = {"quantity": qty, "entry_price": entry,
            "discipline_computed": {"clipped_stop": stop, "entry_price": entry}}
    r = ChanOrderSheet(
        trade_date=date(2026, 11, 20), code=code, name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="filled",
        engine="tdx_tq", snapshot=json.dumps(snap, ensure_ascii=False),
        filled_qty=qty, filled_price=entry, stop_price=stop,
    )
    db.add(r)
    db.commit()
    return r


def _forming_row(level="止损-幅度"):
    return {"code": "000333", "name": "美的集团", "quantity": 2000,
            "orig_quantity": 2000, "entry_price": 90.0, "initial_stop": 87.0,
            "signal": "成型根告警", "action": "仅提醒（未执行）",
            "forming": True, "level": level, "price": 85.0,
            "detail": "未闭合30分钟根穿越阈值：跌破止损（假判据）"}


def _closed_stop_row():
    return {"code": "000333", "name": "美的集团", "quantity": 2000,
            "orig_quantity": 2000, "entry_price": 90.0, "initial_stop": 87.0,
            "signal": "止损", "action": "立即清仓", "stop_type": "幅度",
            "detail": "跌破止损（假判据）"}


def test_forming_alert_no_sheet_and_throttled(monkeypatch, db):
    """成型根告警：不建单；同标的同档次当日只提醒一次，换档次仍需提醒。"""
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet
    _seed_filled_buy(db)
    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, **kw: {"rows": [_forming_row()]})
    out = hs.auto_take_profit_sheets(db, asof="2026-11-30")
    assert out["created"] == [] and out["skipped"] == []
    assert len(out["forming_alerts"]) == 1
    alert = out["forming_alerts"][0]
    assert alert["not_executed"] is True and alert["level"] == "止损-幅度"
    assert db.query(ChanOrderSheet).count() == 1       # 只有建仓那条

    out2 = hs.auto_take_profit_sheets(db, asof="2026-11-30")
    assert out2["created"] == [] and out2["forming_alerts"] == []

    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, **kw: {
                            "rows": [_forming_row("止盈-partial")]})
    out3 = hs.auto_take_profit_sheets(db, asof="2026-11-30")
    assert len(out3["forming_alerts"]) == 1 and out3["created"] == []


def test_scheduler_forming_alert_in_buy_window_no_order(monkeypatch, db_factory):
    """14:30-14:50 窗口内成型根告警：不建单、不自动执行；重复轮次不重复刷。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet

    db = db_factory()
    _seed_filled_buy(db)
    db.close()

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, **kw: {"rows": [_forming_row()]})
    sched.state["forming_alerts"] = []
    sched.set_auto_trade(True)
    try:
        out = sched.run_boundary(datetime(2026, 11, 30, 14, 35, 0),
                                 session_factory=db_factory)
        assert out["tp"]["forming_alerts"] and not out["tp"]["created"]
        assert out["sheets"] == [] and out["triggers"] == []
        assert sched.state["auto_executed"] == []
        assert len(sched.state["forming_alerts"]) == 1
        db2 = db_factory()
        assert db2.query(ChanOrderSheet).count() == 1
        db2.close()

        out2 = sched.run_boundary(datetime(2026, 11, 30, 14, 40, 0),
                                 session_factory=db_factory)
        assert out2["tp"]["forming_alerts"] == []          # 节流
        assert len(sched.state["forming_alerts"]) == 1
    finally:
        sched.set_auto_trade(False)


def test_scheduler_close_boundary_creates_sheet(monkeypatch, db_factory):
    """收盘后（闭合根）触发止损 → 建 CLOSE/SL 草稿；同一轮无成型根告警。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_holdings_service as hs

    db = db_factory()
    _seed_filled_buy(db)
    db.close()

    monkeypatch.setattr(sched, "compute_candidates", lambda now: [])
    monkeypatch.setattr("core.chan.chan_data_service.refresh",
                        lambda codes=None, count=15, full=False, **kw: {"ok": True})
    monkeypatch.setattr(hs, "run_holdings",
                        lambda positions, asof=None, **kw: {"rows": [_closed_stop_row()]})
    monkeypatch.setattr("core.chan.chan_execution_service.create_sheet",
                        lambda db, payload: {
                            "id": 101, "status": "draft",
                            "signal_name": payload["signal_name"],
                            "snapshot": {"quantity": payload["quantity"]}})
    sched.state["forming_alerts"] = []
    out = sched.run_boundary(datetime(2026, 11, 30, 15, 0, 30),
                             session_factory=db_factory)
    assert out["tp"]["forming_alerts"] == []
    assert len(out["tp"]["created"]) == 1
    assert out["tp"]["created"][0]["signal_name"] == "SL"
    assert out["tp"]["created"][0]["signal_type"] == "CLOSE"
    assert sched.state["forming_alerts"] == []


def test_status_exposes_forming_alerts(monkeypatch):
    from core.chan import chan_scheduler as sched
    sched.state["day"] = sched._now().date().isoformat()   # 避免跨日重置清空
    sched.state["forming_alerts"] = [{"code": "000333", "level": "止损-幅度"}]
    try:
        st = sched.status()
        assert st["today"]["forming_alerts"][0]["level"] == "止损-幅度"
        assert st["config"]["holdings_closed_bar_only"] is True
    finally:
        sched.state["forming_alerts"] = []
