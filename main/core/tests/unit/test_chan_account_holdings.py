"""复盘第七节「持仓信号监控」：当前接入账户持仓的结构化视图。

覆盖（2026-12-02 修复）：
  * 账户真空仓 → 显示「当前账户（****7321）无持仓」+ 刷新时间/来源，不再是含糊的
    「当前无持仓」；
  * 外部持仓 → 标注来源/成本/数量/可用；未授权只展示、不产单；授权后进入风控；
  * 平台实盘快照（live_account_position_snapshots）里的旧持仓不串入；
  * 历史日期返回归档口径、不带当日持仓；
  * 缠论持仓的峰值 / tp_stage / 移动止盈线来自日线缓存 + 命令单口径。

全部用桩柜台快照与桩判据，绝不连真实通道、绝不下单。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 10, 5)
YESTERDAY = date(2026, 12, 1)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'acct.db'}")
    from core.models import Base  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """台账落盘隔离 + 账户/行情/判据全部桩化（不触真实通道与 vendored 子进程）。"""
    from core.chan import chan_account_holdings as ah
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs
    from core.chan import chan_position_scope as scope

    monkeypatch.setattr(scope, "_path", lambda: tmp_path / "position_scope.json")
    monkeypatch.setattr(hs, "_state_path", lambda: tmp_path / "holdings_state.json")
    monkeypatch.setattr(hs, "_refresh_risk_flags", lambda positions, asof: None)
    monkeypatch.setattr(ah, "_default_account", lambda: ("tdx_tq", "live"))
    monkeypatch.setattr(ah, "_binding", lambda eng, md: {
        "engine": eng, "mode": md, "channel": "tdx", "label": "****7321",
        "account_type": "stock", "source": "chan", "locked": True,
        "platform_scope": {"state": "different", "label": "已与平台隔离"}})
    monkeypatch.setattr(ah, "_names", lambda codes: {})
    monkeypatch.setattr(ah, "_day_rows", lambda code: [
        {"date": "2026-11-20", "open": 10.0, "high": 11.0, "low": 9.9, "close": 10.2},
        {"date": "2026-12-01", "open": 11.0, "high": 12.5, "low": 10.8, "close": 12.0},
    ])
    monkeypatch.setattr(probe, "default_engine", lambda: "tdx_tq")
    monkeypatch.setattr(probe, "default_mode", lambda: "live")
    return tmp_path


def _snap(rows=None, ok=True, error=None):
    rows = rows or []
    at = "2026-12-02T10:04:30+08:00"
    return {"ok": ok, "rows": rows, "at": at, "last_ok_at": at,
            "age_seconds": 30.0, "count": len(rows) if ok else None,
            "error": error}


def _pos(code="300286", volume=2900, available=2900, cost=10.0):
    return {"code": code, "volume": volume, "available": available, "cost": cost}


def _buy(db, code="000333", qty=1000, price=10.0, day=date(2026, 11, 20),
         stop=9.5, name="美的集团"):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(trade_date=day, code=code, name=name,
                       signal_name="CHAN_B2", signal_type="OPEN", status="filled",
                       filled_qty=qty, filled_price=price, stop_price=stop,
                       snapshot=json.dumps({"quantity": qty, "buy_low": 9.8}))
    db.add(r)
    db.commit()
    return r


# ---------------- ① 账户真空仓 ----------------

def test_empty_account_shows_account_number_and_source(db):
    from core.chan import chan_account_holdings as ah
    out = ah.view(db, TODAY.isoformat(), snapshot=_snap(), now=NOW)
    assert out["is_current"] is True and out["mode"] == "live"
    assert out["positions"] == []
    assert out["note"] == "当前账户（****7321）无持仓"
    assert out["account"]["label"] == "****7321"
    assert out["snapshot"]["ok"] is True
    assert out["snapshot"]["at"] and out["snapshot"]["age_seconds"] == 30.0
    assert "柜台" in out["source"]


def test_account_read_failure_is_unknown_not_empty(db):
    """读失败 ≠ 空仓：给出原因，绝不用 0 行冒充空仓。"""
    from core.chan import chan_account_holdings as ah
    out = ah.view(db, TODAY.isoformat(),
                  snapshot=_snap(ok=False, error="TQ 查询失败"), now=NOW)
    assert out["positions"] == []
    assert "持仓读取失败" in out["note"] and "TQ 查询失败" in out["note"]
    assert out["note"] != "当前账户（****7321）无持仓"


# ---------------- ② 外部持仓：未授权只展示 ----------------

def test_external_position_display_only_without_authorization(db, monkeypatch):
    from core.chan import chan_account_holdings as ah
    from core.chan import chan_holdings_service as hs
    from core.chan import chan_engine_probe as probe

    snap = _snap([_pos("300286", 2900, 2900, 10.0)])
    # monkeypatch：直接赋值会污染模块级函数，后续用例拿到签名不符的 lambda
    monkeypatch.setattr(probe, "position_snapshot", lambda eng, md: snap)
    out = ah.view(db, TODAY.isoformat(), snapshot=snap, now=NOW)
    assert len(out["positions"]) == 1
    row = out["positions"][0]
    assert row["source"] == "external"
    assert "外部持仓" in row["source_text"]
    assert row["quantity"] == 2900 and row["available"] == 2900
    assert row["cost"] == 10.0
    assert row["risk"] == "display_only"
    assert row["scope"]["authorized"] is False
    assert row["judged"] is False and "未授权" in row["judge_note"]
    assert out["summary"]["n_external"] == 1 and out["summary"]["n_unauthorized"] == 1
    # 未授权 → 不进风控、不产单
    assert hs.positions_for_risk(db, TODAY) == []


# ---------------- ③ 授权后进入风控 ----------------

def test_authorized_external_position_enters_risk_control(db, monkeypatch):
    from core.chan import chan_account_holdings as ah
    from core.chan import chan_position_scope as scope
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs

    res = scope.set_enabled(db, "300286", True, operator="tester",
                            reason="纳入缠论风控")
    assert res["ok"] and res["enabled"] is True
    snap = _snap([_pos("300286", 2900, 2900, 10.0)])
    captured = {}

    def _fake_run(positions, asof=None, **kw):
        captured["positions"] = positions
        return {"rows": [{**p, "price": 11.0, "pnl": 0.1,
                          "signal": "持有", "action": "继续持有",
                          "detail": "趋势与量能健康", "stop_line": 10.6}
                         for p in positions]}

    monkeypatch.setattr(hs, "run_holdings", _fake_run)
    monkeypatch.setattr(probe, "position_snapshot", lambda eng, md: snap)

    risk = hs.positions_for_risk(db, TODAY)
    assert len(risk) == 1 and risk[0]["source"] == "external"
    assert risk[0]["scope_authorized"] is True
    assert risk[0]["entry_price"] == 10.0 and risk[0]["initial_stop"] == 0.0

    out = ah.view(db, TODAY.isoformat(), snapshot=snap, now=NOW)
    row = out["positions"][0]
    assert row["scope"]["authorized"] is True and row["risk"] == "in"
    assert row["judged"] is True and row["signal"] == "持有"
    sent = captured["positions"]
    assert [p["code"] for p in sent] == ["300286"]
    assert sent[0]["entry_price"] == 10.0 and sent[0]["initial_stop"] == 0.0


def test_revoke_authorization_removes_from_risk(db, monkeypatch):
    from core.chan import chan_position_scope as scope
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs

    scope.set_enabled(db, "300286", True, operator="tester", reason="先纳入")
    assert scope.active_codes("tdx_tq", "live") == {"300286"}
    scope.set_enabled(db, "300286", False, operator="tester", reason="撤回授权")
    assert scope.active_codes("tdx_tq", "live") == set()
    # 撤回行保留（可见可追溯），但不再生效
    rows = scope.status("tdx_tq", "live")["entries"]
    assert len(rows) == 1 and rows[0]["enabled"] is False
    # 必须用 monkeypatch：直接赋值会永久污染模块级函数，后续用例（如
    # test_chan_engine_probe）拿到签名不符的 lambda 而整片失败。
    monkeypatch.setattr(probe, "position_snapshot",
                        lambda eng, md: _snap([_pos("300286")]))
    assert hs.positions_for_risk(db, TODAY) == []


def test_unauthorized_external_generates_no_sheet(db, monkeypatch):
    """未授权：即便判据给出「止盈 减仓50%」，也不得生成任何命令单。"""
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs

    monkeypatch.setattr(probe, "position_snapshot",
                        lambda eng, md: _snap([_pos("300286", 1000, 1000, 10.0)]))
    out = hs.auto_take_profit_sheets(db, TODAY.isoformat())
    assert out["checked"] == 0 and out["created"] == []


def test_authorized_external_generates_reduce_sheet(db, monkeypatch):
    """授权后进入风控：止盈信号按份额生成 REDUCE/TP1 草稿（仍待人审）。"""
    from core.chan import chan_position_scope as scope
    from core.chan import chan_engine_probe as probe
    from core.chan import chan_holdings_service as hs

    scope.set_enabled(db, "300286", True, operator="tester", reason="纳入缠论风控")
    monkeypatch.setattr(probe, "position_snapshot",
                        lambda eng, md: _snap([_pos("300286", 1000, 1000, 10.0)]))
    monkeypatch.setattr(hs, "run_holdings", lambda positions, asof=None, **kw: {
        "rows": [dict(p, price=11.0, pnl=0.1, signal="止盈", action="减仓50%",
                      detail="浮盈达 1R 减半", tp_stage=0, stop_line=0)
                 for p in positions]})
    out = hs.auto_take_profit_sheets(db, TODAY.isoformat())
    assert out["checked"] == 1
    assert len(out["created"]) == 1
    assert out["created"][0]["code"] == "300286"
    assert out["created"][0]["signal_name"] == "TP1"
    assert out["created"][0]["quantity"] == 500
    assert out["created"][0]["status"] == "draft"    # 人工确认闸照旧


def test_scope_rejects_bad_code_and_short_operator(db):
    from core.chan import chan_position_scope as scope
    with pytest.raises(ValueError):
        scope.set_enabled(db, "3002", True, operator="tester", reason="代码5位")
    with pytest.raises(ValueError):
        scope.set_enabled(db, "300286", True, operator="x", reason="原因太短")
    with pytest.raises(ValueError):
        scope.set_enabled(db, "300286", True, operator="tester", reason="")


# ---------------- ④ 平台实盘快照不得串入 ----------------

def test_platform_live_snapshot_never_used(db):
    """账户真空仓 + 平台实盘快照里有 4 只旧持仓 → 第七节仍为空。"""
    from core.models import LiveAccountSnapshot, LiveAccountPositionSnapshot
    from core.chan import chan_account_holdings as ah

    snap_row = LiveAccountSnapshot(live_session_id=1, engine="tdx_tq",
                                   captured_at=datetime(2026, 11, 28, 15, 0))
    db.add(snap_row)
    db.commit()
    for code, qty in (("300286", 2900), ("002922", 2500),
                      ("002745", 5300), ("002422", 400)):
        db.add(LiveAccountPositionSnapshot(snapshot_id=snap_row.id,
                                           stock_code=code, quantity=qty))
    db.commit()

    out = ah.view(db, TODAY.isoformat(), snapshot=_snap(), now=NOW)
    assert out["positions"] == []
    assert out["note"] == "当前账户（****7321）无持仓"
    assert out["summary"]["n_positions"] == 0


# ---------------- ⑤ 历史日期不混入当日持仓 ----------------

def test_historical_date_is_archive_without_positions(db, monkeypatch):
    from core.chan import chan_account_holdings as ah
    out = ah.view(db, YESTERDAY.isoformat(),
                  snapshot=_snap([_pos("300286")]), now=NOW)
    assert out["is_current"] is False and out["mode"] == "archive"
    assert out["positions"] == []
    assert "归档快照" in out["note"]


def test_weekend_uses_last_trading_day_as_current(db):
    from core.chan import chan_account_holdings as ah
    # 2026-12-05 是周六 → 最近交易日 12-04 视为「当前」
    sat = datetime(2026, 12, 5, 11, 0)
    assert ah.is_current_day(date(2026, 12, 4), sat) is True
    assert ah.is_current_day(date(2026, 12, 3), sat) is False


# ---------------- ⑥ 缠论持仓：峰值/档位/移动止盈线 ----------------

def test_chan_position_carries_peak_stage_and_stop_line(db, monkeypatch):
    from core.chan import chan_account_holdings as ah
    from core.chan import chan_holdings_service as hs

    _buy(db, code="000333", qty=1000, price=10.0, stop=9.5)
    monkeypatch.setattr(hs, "run_holdings", lambda positions, asof=None, **kw: {
        "rows": [{**p, "price": 12.0, "pnl": 0.2, "signal": "持有",
                  "action": "继续持有", "detail": "趋势与量能健康",
                  "tp_stage": 1, "stop_line": 11.2} for p in positions]})
    out = ah.view(db, TODAY.isoformat(),
                  snapshot=_snap([_pos("000333", 1000, 1000, 9.9)]), now=NOW)
    row = out["positions"][0]
    assert row["source"] == "chan" and row["source_text"] == "缠论命令单成交"
    assert row["quantity"] == 1000 and row["available"] == 1000
    assert row["cost"] == 9.9                      # 成本以柜台为准
    assert row["entry_price"] == 10.0              # 判定用命令单建仓价
    assert row["peak"] == 12.5 and row["peak_basis"].startswith("建仓日以来")
    assert row["tp_stage"] == 1 and row["stop_line"] == 11.2
    assert row["risk"] == "in" and row["judged"] is True
    assert out["summary"]["n_chan"] == 1


def test_chan_position_missing_in_broker_is_flagged(db, monkeypatch):
    """命令单有、柜台没返回 → 仍展示但给出对账警告（不静默当成满仓）。"""
    from core.chan import chan_account_holdings as ah
    from core.chan import chan_holdings_service as hs

    _buy(db, code="000333", qty=1000, price=10.0, stop=9.5)
    monkeypatch.setattr(hs, "run_holdings", lambda positions, asof=None, **kw: {
        "rows": [dict(p, price=12.0, signal="持有", action="继续持有")
                 for p in positions]})
    out = ah.view(db, TODAY.isoformat(), snapshot=_snap(), now=NOW)
    assert out["positions"][0]["quantity"] == 1000   # 回落到命令单聚合
    assert any("柜台未返回" in w for w in out["warnings"])
