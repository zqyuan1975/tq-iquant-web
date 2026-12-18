"""缠论独立线 v1.2 对齐的聚焦测试（2026-12-02）。

覆盖本轮修复的六条链路（全部只读配置里的 FROZEN_V12 阈值，测试不复制数值）：
  1. 卖单豁免：REDUCE/CLOSE 不受买入类纪律闸约束，原因写入 snapshot；
  2. 月度回撤：用独立线净值曲线按 YYYY-MM 算 monthly_dd 喂 check_drawdown，
     样本不足写「未知」不当 0；
  3. buy_low / risk_flags 真实进入建单快照与持仓判定（结构低点、突发利空）；
  4. 止损幅度闭合：持仓端 stop_pct 由「成本 − 真实止损价」反推；
  5. 连 3 笔止损按「连续」语义（中间盈利归零）+ 交易日计数；
  6. 利空阻断在自动链路（auto_build_sheets / auto_execute_sheets / 追价 /
     待发送）同样生效，被阻断的买单到不了 make_dispatcher。
"""
from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.chan.chan_codes import norm_code


@pytest.fixture
def chan_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chan.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """隔离外部状态：利空名单落临时目录；三步法/妖股闸走桩（本文件不测选股）。"""
    from core.chan import chan_blacklist_service as bl
    from core.chan import chan_review_service as review
    from core.chan import chan_caliber_service as caliber

    monkeypatch.setattr(bl, "_path", lambda: tmp_path / "blacklist.json")
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, trade_date: {"ok": True, "code": code,
                                                  "wyckoff_score": 3, "ma_score": 6})
    monkeypatch.setattr(caliber, "risk_gate",
                        lambda *a, **k: {"blocked": False, "reasons": []})


def _fill(db, **kw):
    from core.models import ChanOrderSheet
    row = ChanOrderSheet(**kw)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _buy_payload(**over):
    p = {
        "trade_date": "2025-06-30", "code": "000001", "name": "平安银行",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 10.0, "stop_price": 9.3, "atr": 0.35,
        "account": {"total_asset": 1000000}, "market_state": "震荡",
        # 显式给「已测算的 0」：未给=未知会 fail-closed（单独用例覆盖未知语义）
        "monthly_dd": 0.0,
        "now_iso": "2025-06-30T14:35:00",
    }
    p.update(over)
    return p


# ---------------- 1. 卖单豁免 ----------------

def test_sell_exempt_ignores_buy_gates(chan_db):
    """连 3 笔止损时：OPEN 被拦；同一票的 CLOSE 放行且写清「卖出豁免」。"""
    from core.chan.chan_execution_service import create_sheet

    for d in ("2025-06-24", "2025-06-25", "2025-06-26"):
        _fill(chan_db, trade_date=date.fromisoformat(d), code="000001",
              name="平安银行", signal_name="SL", signal_type="CLOSE",
              status="filled", filled_qty=1000, filled_price=9.5)

    buy = create_sheet(chan_db, _buy_payload())
    assert buy["ok"] is False
    assert "连续" in buy["error"], buy["error"]

    sell = create_sheet(chan_db, {
        "trade_date": "2025-06-30", "code": "000001", "name": "平安银行",
        "signal_name": "SL", "signal_type": "CLOSE", "quantity": 1000,
        # 卖出不要求 entry/stop/atr/账户，也不受买入时段限制
        "now_iso": "2025-06-30T10:00:00",
    })
    assert "error" not in sell, sell
    snap = sell["snapshot"]
    assert snap["quantity"] == 1000
    assert snap["sell_exempt"]["exempt"] is True
    assert "frequency" in snap["sell_exempt"]["skipped_gates"]
    assert "止损无条件执行" in snap["sell_exempt"]["reason"]
    # 未提供止损价时不得落 0（0 会被下游当成「无止损」）
    assert sell["stop_price"] is None


@pytest.mark.parametrize("mode", ["last_bar", "any_bar", "state_bar", "alive_bar"])
def test_sheet_snapshot_keeps_four_confirm_modes(chan_db, mode):
    """建单快照 confirm_mode 必须留真值四档（2026-12-16），不再降级 last_bar。"""
    from core.chan.chan_execution_service import create_sheet
    sheet = create_sheet(chan_db, _buy_payload(confirm_mode=mode))
    assert "error" not in sheet, sheet
    assert sheet["snapshot"]["confirm_mode"] == mode


# ---------------- 2. 月度回撤 ----------------

def _patch_equity(monkeypatch, prices, total=100000.0):
    from core.chan import chan_holdings_service as hs

    def _close_of(code, day):
        # 缺当日价 → 回退该票最近已知价（与真实实现同口径）
        hit = [d for d in sorted(prices) if d <= day]
        return prices[max(hit)] if hit else 0.0

    monkeypatch.setattr(hs, "_account_total_asset", lambda: total)
    monkeypatch.setattr(hs, "_close_lookup", lambda: _close_of)


def test_monthly_drawdown_known_triggers_gate(chan_db, monkeypatch):
    """净值 100,000 → 95,000（-5%）→ check_drawdown 触发月度回撤拦截。"""
    _fill(chan_db, trade_date=date(2025, 6, 3), code="000001", name="平安银行",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=5000, filled_price=10.0)
    _patch_equity(monkeypatch, {"2025-06-03": 10.0, "2025-06-04": 9.5,
                                "2025-06-05": 9.0})

    from core.chan.chan_holdings_service import monthly_drawdown
    md = monthly_drawdown(chan_db, asof="2025-06-05")
    assert md["monthly_dd"] is not None and abs(md["monthly_dd"] - 0.05) < 1e-9, md
    assert md["samples"] >= 3 and md["month"] == "2025-06"

    from core.chan.chan_discipline_service import evaluate
    gate = evaluate(chan_db, _buy_payload(trade_date="2025-06-05",
                                          now_iso="2025-06-05T14:35:00",
                                          monthly_dd=None))
    assert gate["ok"] is False
    assert any("月度回撤" in v for v in gate["violations"]), gate["violations"]
    assert gate["monthly_drawdown"]["monthly_dd"] is not None


def test_monthly_drawdown_unknown_not_zero(chan_db, monkeypatch):
    """样本不足/无成交 → monthly_dd=None + reason，闸门标注「未知」按不触发。"""
    from core.chan.chan_holdings_service import monthly_drawdown
    md = monthly_drawdown(chan_db, asof="2025-06-05")
    assert md["monthly_dd"] is None
    assert "reason" in md and md["reason"]

    _fill(chan_db, trade_date=date(2025, 6, 3), code="000001", name="平安银行",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=5000, filled_price=10.0)
    _patch_equity(monkeypatch, {"2025-06-03": 10.0})
    # 7/01 是当月第一个交易日 → 只有 1 个样本 → 未知
    md1 = monthly_drawdown(chan_db, asof="2025-07-01")
    assert md1["monthly_dd"] is None and "样本不足" in md1["reason"]

    from core.chan.chan_discipline_service import evaluate
    gate = evaluate(chan_db, _buy_payload(trade_date="2025-07-01",
                                          now_iso="2025-07-01T14:35:00",
                                          monthly_dd=None))
    # 未知 = fail-closed：暂停开新仓并标注，但不得凭未知清仓
    assert gate["ok"] is False
    assert any("月度回撤未知" in v for v in gate["violations"]), gate["violations"]
    assert gate["monthly_drawdown"]["monthly_dd"] is None
    assert gate["drawdown"].get("monthly_unknown") is True
    assert gate["drawdown"].get("clear_positions") is False


# ---------------- 3/4. buy_low、risk_flags、stop_pct ----------------

def test_create_sheet_snapshot_has_buy_low_and_risk_flags(chan_db):
    """建单快照写入 buy_low / risk_flags（唯一来源=人工利空名单），取不到写原因。"""
    from core.chan.chan_execution_service import create_sheet

    sheet = create_sheet(chan_db, _buy_payload(snapshot={"buy_low": 9.6}))
    assert "error" not in sheet, sheet
    snap = sheet["snapshot"]
    assert snap["buy_low"] == 9.6
    assert snap["buy_low_source"] == "signal_runner(买点判定)"
    assert snap["risk_flags"] == []
    assert snap["risk_flags_source"] == "chan_blacklist(active)"

    no_low = create_sheet(chan_db, _buy_payload())
    assert "error" not in no_low, no_low
    snap2 = no_low["snapshot"]
    assert snap2["buy_low"] is None
    assert "未提供结构低点" in snap2["buy_low_source"]


def test_positions_carry_buy_low_stop_pct_and_blacklist_flags(chan_db):
    """持仓聚合：买点结构低点来自快照、止损幅度由真实止损价反推、
    利空标记读生效名单（不是恒空）。"""
    from core.chan import chan_blacklist_service as bl
    from core.chan.chan_holdings_service import _positions_from_filled

    blk = bl.block(chan_db, "000333", "公司被立案调查", "tester", name="美的集团")
    assert blk["ok"] is True, blk

    _fill(chan_db, trade_date=date(2025, 6, 20), code="000333", name="美的集团",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=2000, filled_price=90.0, stop_price=87.0,
          snapshot=json.dumps({"buy_low": 88.5}))

    pos = {p["code"]: p for p in _positions_from_filled(chan_db, date(2025, 6, 30))}
    p = pos["000333"]
    assert p["buy_low"] == 88.5
    assert p["buy_type"] == "二买(CHAN_B2)"          # signal_name → 中文买点映射
    assert p["stop_pct"] == round((90.0 - 87.0) / 90.0, 6)
    assert p["risk_flags"] == ["公司被立案调查"]
    assert "chan_blacklist(active)" in p["risk_flags_source"]


def _install_runner_fakes(monkeypatch, day_close, items):
    """替换 vendored data/strategy 模块，捕获 runner 传给判据的持仓项。"""
    data_pkg = types.ModuleType("data")
    tdx = types.ModuleType("data.tdx_client")

    def load_kline_cache(code, period, market=None):
        key = "INDEX" if market is not None else "A"
        n = 40
        rows = [{"date": f"2026-11-{i:02d}" if i >= 10 else f"2026-10-{i:02d}",
                 "open": day_close, "high": day_close + 1, "low": day_close - 1,
                 "close": day_close, "volume": 1000.0}
                for i in range(1, n + 1)]
        return pd.DataFrame(rows if period == "day" and key in ("A", "INDEX") else [])

    tdx.load_kline_cache = load_kline_cache
    tdx.set_asof_date = lambda *a, **k: None
    tdx.ensure_week_from_day = lambda *a, **k: None
    data_pkg.tdx_client = tdx

    strat = types.ModuleType("strategy")
    hold = types.ModuleType("strategy.holdings")

    def check_stop_loss(item, df, df_week=None, market_drop=0.0, df30=None,
                        index_df=None):
        items.append(dict(item))
        return {"stop": False, "reason": "", "type": "", "checks": [],
                "executable": True, "block": ""}

    hold.check_stop_loss = check_stop_loss
    hold.check_take_profit = lambda item, df: {
        "action": "hold", "detail": "", "executed": False, "stage": 0,
        "r_mult": None}
    hold.check_caution = lambda df: {"caution": False, "signal": "", "detail": ""}
    hold.check_hold = lambda df, df_week=None: {"hold": True, "warnings": []}
    hold.update_stop_line = lambda item, df: 0.0
    # 2026-12-02 文档缺口：持仓侧新增判据（runner 会 import）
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


def test_holdings_runner_passes_buy_low_risk_flags_stop_pct(monkeypatch, tmp_path):
    """runner 把 buy_low / risk_flags / stop_pct 原样交给 vendored 判据。"""
    from core.chan import chan_engine_runner as runner

    items = []
    _install_runner_fakes(monkeypatch, 92.0, items)
    pos = {
        "code": "000333", "name": "美的集团", "quantity": 2000, "orig_quantity": 2000,
        "entry_price": 90.0, "entry_date": "2026-11-20", "initial_stop": 87.0,
        "buy_low": 88.5, "buy_type": "二买(CHAN_B2)", "tp_stage": 0,
        "stop_line": 0.0, "risk_flags": ["公司被立案调查"],
        "stop_pct": round(3.0 / 90.0, 6),
    }
    inp = tmp_path / "in.json"
    out = tmp_path / "out.json"
    inp.write_text(json.dumps({"positions": [pos], "asof": "2026-11-27",
                               "now_iso": "2026-11-27 15:30:00",
                               "closed_bar_only": True, "out": str(out)}),
                   encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["runner", str(tmp_path), str(inp)])
    paths = list(sys.path)
    try:
        exec(compile(runner._HOLDINGS_RUNNER, "<holdings_runner>", "exec"),
             {"__name__": "holdings_runner_test",
              "__file__": str(tmp_path / "r.py")})
    finally:
        sys.path[:] = paths

    assert items, "止损判据未被调用"
    item = items[0]
    assert item["buy_low"] == 88.5
    assert item["risk_flags"] == ["公司被立案调查"]
    assert item["stop_pct"] == round(3.0 / 90.0, 6)
    assert item["buy_type"] == "二买(CHAN_B2)"


# ---------------- 5. 连 3 笔止损：连续语义 + 交易日 ----------------

def _gate_cfg(trades):
    return {
        "trade_date": "2025-06-30", "code": "000001",
        "entry_price": 10.0, "stop_price": 9.3, "atr": 0.35,
        "account": {"total_asset": 1000000, "available_cash": 1000000},
        "signal_type": "OPEN", "now_iso": "2025-06-30T14:35:00",
        "trades": trades, "equity_curve": [], "monthly_dd": None,
        "monthly_dd_known": False, "yearly_dd": 0,
        "enforce_buy_gates": True,
        "index_close": 3700.0, "index_ma20": 3600.0, "index_change_pct": 0.5,
    }


def test_stop_streak_blocks_and_resets_on_profit():
    """连续 3 笔止损（最近一笔在 3 个交易日内）→ 停新仓；中间出现盈利 → 归零。"""
    from core.chan.chan_engine_runner import run_discipline
    stops = [{"type": "stop", "date": d, "code": "000001",
              "quantity": 1000} for d in ("2025-06-25", "2025-06-26",
                                           "2025-06-27")]
    hit = run_discipline(_gate_cfg(stops))
    assert hit["frequency"]["stop_streak"] == 3
    assert hit["frequency"]["stop_streak_trading_days"] <= 3
    assert any("连续3笔止损" in v for v in hit["violations"]), hit["violations"]

    sold = stops + [{"type": "sell", "date": "2025-06-27", "code": "600000",
                     "quantity": 1000}]
    reset = run_discipline(_gate_cfg(sold))
    assert reset["frequency"]["stop_streak"] == 0
    assert not any("连续3笔止损" in v for v in reset["violations"])


# ---------------- P0-1 空头 3% 阈值（比例口径 + 边界 + 单调） ----------------

def test_short_threshold_ratio_boundary():
    """-0.5%/-1.5% 不触发、-3.2% 触发、-3.00% 边界不触发（跌幅必须「超过」3%）。"""
    from core.chan.adapter import chan_module
    D = chan_module("strategy.discipline_config").D

    def state(chg):
        return D.position_cap_by_price(3600.0, 3700.0, None, chg)[0]

    assert state(-0.005) == "震荡"
    assert state(-0.015) == "震荡"
    assert state(-0.032) == "空头"
    assert state(-0.030) == "震荡"     # 边界 3.00% 明确不触发


# ---------------- ATR 不可用：三层一致 fail-closed ----------------

def test_clip_stop_and_position_by_tier_fail_closed_on_invalid_atr():
    """ATR 缺失/0/NaN：不返回未夹取止损、不落①档给仓位；正常 ATR 行为不变。"""
    from core.chan.adapter import chan_module
    mod = chan_module("strategy.discipline_config")
    D, F = mod.D, mod.FROZEN_V12

    assert D.clip_stop(10.0, 9.0, 0) is None
    assert D.clip_stop(10.0, 9.0, 0.0) is None
    assert D.clip_stop(10.0, 9.0, float("nan")) is None
    assert D.clip_stop(10.0, 9.0, None) is None
    assert D.position_by_tier(0) == 0.0
    assert D.position_by_tier(float("nan")) == 0.0
    assert D.position_by_tier(None) == 0.0

    # 回归：ATR 正常时仍按 clamp 公式出同一个价，仓位仍 >0
    cap = D.stop_cap(0.02)
    expect = round(10.0 - min(max(10.0 - 9.9, float(F["stop_atr_mult"]) * 0.2),
                              cap * 10.0), 4)
    assert D.clip_stop(10.0, 9.9, 0.2) == expect
    assert D.position_by_tier(0.02) > 0


def test_runner_atr_missing_message_matches_state():
    """实盘闸：ATR=0 时文案是「ATR 无法计算」，不得再说「落入①档」。"""
    from core.chan.chan_engine_runner import run_discipline

    cfg = _gate_cfg([])
    cfg.update({"atr": 0.0, "portfolio": {"known": True}})
    out = run_discipline(cfg)
    text = "；".join(out["violations"])
    assert "ATR 无法计算" in text, text
    assert "落入①档" not in text, text


def test_runner_market_change_pct_monotonic():
    """实盘 runner：payload 的百分点只换算一次，-1.5% 不得被当成 -1.5 直接触发。"""
    from core.chan.chan_engine_runner import run_discipline
    cases = [(-0.5, "震荡"), (-1.5, "震荡"), (-3.2, "空头"), (-3.0, "震荡")]
    for pct, expect in cases:
        cfg = _gate_cfg([])
        cfg.update({"index_close": 3600.0, "index_ma20": 3700.0,
                    "index_change_pct": pct, "portfolio": {"known": True}})
        out = run_discipline(cfg)
        assert out["market"]["state"] == expect, (pct, out["market"])


# ---------------- P0-2 频率闸：达到上限即拦 ----------------

def test_frequency_rejects_at_limit():
    from core.chan.chan_engine_runner import run_discipline

    day_cfg = _gate_cfg([{"type": "buy", "date": "2025-06-30", "code": "000001"},
                         {"type": "buy", "date": "2025-06-30", "code": "600000"}])
    day_cfg["portfolio"] = {"known": True}
    day = run_discipline(day_cfg)
    assert any("今日买入2只≥2只上限" in v for v in day["violations"]), day["violations"]

    week_cfg = _gate_cfg([{"type": "buy", "date": "2025-06-23", "code": "000001"},
                          {"type": "buy", "date": "2025-06-24", "code": "600000"}])
    week_cfg.update({"trade_date": "2025-06-25", "now_iso": "2025-06-25T14:35:00",
                     "portfolio": {"known": True}})
    week = run_discipline(week_cfg)
    assert any("本周买入2次≥2次上限" in v for v in week["violations"]), week["violations"]

    month_trades = [{"type": "buy", "date": f"2025-06-{d:02d}", "code": "000001"}
                    for d in range(2, 10)]
    month_cfg = _gate_cfg(month_trades)
    month_cfg["portfolio"] = {"known": True}
    month = run_discipline(month_cfg)
    assert any("本月买入8次≥8次上限" in v for v in month["violations"]), month["violations"]


# ---------------- P0-3 组合级约束 ----------------

def test_portfolio_limits_fail_closed_and_enforced():
    from core.chan.chan_engine_runner import run_discipline

    cfg = _gate_cfg([])
    cfg.update({"index_close": 3700.0, "index_ma20": 3600.0,
                "portfolio": {"known": True, "held_ratio": 0.28,
                              "n_positions": 6, "entry_cost_ratio_today": 0.04,
                              "max_positions": 6}})
    out = run_discipline(cfg)
    text = "；".join(out["violations"])
    assert "组合总仓" in text and "持仓6只已达上限6只" in text and "今日新开合计" in text, text
    assert out["portfolio"]["ok"] is False

    missing = _gate_cfg([])
    missing["portfolio"] = {"known": False, "reason": "无上下文"}
    out2 = run_discipline(missing)
    assert any("组合上下文缺失" in v for v in out2["violations"]), out2["violations"]


# ---------------- P0-4 月度回撤：未知暂停 / 达标真清仓 ----------------

def test_monthly_liquidation_creates_sell_then_balances(chan_db, monkeypatch):
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet
    _fill(chan_db, trade_date=date(2025, 6, 3), code="000001", name="平安银行",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=5000, filled_price=10.0, stop_price=9.5)
    _patch_equity(monkeypatch, {"2025-06-03": 10.0, "2025-06-04": 9.5,
                                "2025-06-05": 9.0})
    out = hs.monthly_liquidation(chan_db, asof="2025-06-05",
                                 now_iso="2025-06-05T10:00:00")
    assert out["triggered"] is True and out["monthly_drawdown"]["monthly_dd"] >= 0.05
    assert [c["code"] for c in out["created"]] == ["000001"]
    sheet = chan_db.get(ChanOrderSheet, out["created"][0]["sheet_id"])
    assert sheet.signal_type == "CLOSE" and sheet.status == "draft"
    assert json.loads(sheet.snapshot)["quantity"] == 5000
    assert out["balanced"] is False      # 未成交前仍持仓，不得当成清仓完成
    assert out["remaining"][0]["quantity"] == 5000


def test_monthly_liquidation_t1_and_unauthorized(chan_db, monkeypatch):
    from core.chan import chan_holdings_service as hs
    from core.chan import chan_scheduler as sched

    # T+1：当日买入 → 不卖，明确记录原因
    _fill(chan_db, trade_date=date(2025, 6, 4), code="000002", name="万科A",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=5000, filled_price=10.0, stop_price=9.5)
    _patch_equity(monkeypatch, {"2025-06-03": 10.0, "2025-06-04": 9.0})
    t1 = hs.monthly_liquidation(chan_db, asof="2025-06-04",
                                now_iso="2025-06-04T10:00:00")
    assert t1["triggered"] is True and not t1["created"]
    assert any("T+1" in s["reason"] for s in t1["skipped"]), t1

    # 授权不足（未知 sell_scope）→ 逐只列出 + 不生成卖出
    monkeypatch.setattr(sched, "_chan_cfg", lambda: {"sell_scope": "manual_only"})
    out = hs.monthly_liquidation(chan_db, asof="2025-06-05",
                                 now_iso="2025-06-05T10:00:00")
    assert out["triggered"] is True
    assert out["unauthorized"] and out["unauthorized"][0]["code"] == "000002"
    assert not out["created"]


def test_monthly_liquidation_fill_back_converges(chan_db, monkeypatch):
    """端到端：触发 → 建 CLOSE → 成交回填 → 剩余持仓核对为 0 且不重复建单。"""
    from core.chan import chan_holdings_service as hs
    from core.models import ChanOrderSheet

    _fill(chan_db, trade_date=date(2025, 6, 3), code="000001", name="平安银行",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=5000, filled_price=10.0, stop_price=9.5)
    _patch_equity(monkeypatch, {"2025-06-03": 10.0, "2025-06-04": 9.5,
                                "2025-06-05": 9.0})

    out = hs.monthly_liquidation(chan_db, asof="2025-06-05",
                                 now_iso="2025-06-05T10:00:00")
    assert out["triggered"] is True and len(out["created"]) == 1
    assert out["remaining"] == [{"code": "000001", "quantity": 5000}]
    assert out["balanced"] is False

    # 未成交前再跑：不得重复建第二张 MDD 单
    again = hs.monthly_liquidation(chan_db, asof="2025-06-05",
                                   now_iso="2025-06-05T10:05:00")
    assert again["triggered"] is True and again["created"] == []
    assert any("已有未完结 MDD 清仓单" in s["reason"] for s in again["skipped"]), again
    mdd_count = (chan_db.query(ChanOrderSheet)
                 .filter(ChanOrderSheet.signal_name == "MDD").count())
    assert mdd_count == 1

    # 成交回填（执行链把 CLOSE 落成 filled）
    sheet = chan_db.get(ChanOrderSheet, out["created"][0]["sheet_id"])
    sheet.status = "filled"
    sheet.filled_qty = 5000
    sheet.filled_price = 9.0
    chan_db.commit()

    # 回填后重算：净持仓为 0 → remaining 空、balanced=True，且不再新建单
    closed = hs.monthly_liquidation(chan_db, asof="2025-06-05",
                                    now_iso="2025-06-05T10:10:00")
    assert closed["triggered"] is True
    assert closed["created"] == []
    assert closed["remaining"] == []
    assert closed["balanced"] is True
    assert hs._positions_from_filled(chan_db, date(2025, 6, 5)) == []
    assert (chan_db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.signal_name == "MDD").count()) == 1


# ---------------- P0-5 盘中止损（T+1 生效） ----------------

def test_intraday_stop_triggers_and_respects_t1(chan_db, monkeypatch):
    from core.chan import chan_holdings_service as hs
    monkeypatch.setattr(hs, "_last_closed_min30_close",
                        lambda code, day, bar: 9.0)
    _fill(chan_db, trade_date=date(2025, 6, 3), code="000001", name="平安银行",
          signal_name="CHAN_B2", signal_type="OPEN", status="filled",
          filled_qty=1000, filled_price=10.0, stop_price=9.5)

    hit = hs.intraday_stop_sheets(chan_db, asof="2025-06-04",
                                  expected_bar="10:00",
                                  now_iso="2025-06-04T10:00:00")
    assert [c["code"] for c in hit["created"]] == ["000001"]
    assert hit["created"][0]["stop_ref"] == 9.5

    # 当日买入（T+1）→ 不得当日卖出
    t1 = hs.intraday_stop_sheets(chan_db, asof="2025-06-03",
                                 expected_bar="10:00",
                                 now_iso="2025-06-03T10:00:00")
    assert not t1["created"]
    assert any("T+1" in s["reason"] for s in t1["skipped"]), t1


# ---------------- 6. 利空阻断在自动链路 ----------------

def _block(chan_db, code="000333", reason="公司被立案调查"):
    from core.chan import chan_blacklist_service as bl
    assert bl.block(chan_db, code, reason, "tester", name="美的集团")["ok"] is True


def test_auto_build_sheets_blocks_blacklisted_buy(chan_db, monkeypatch):
    """auto_build_sheets 在建单前读同一份名单，命中即拒且不调用 create_sheet。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_execution_service as ex
    _block(chan_db)
    monkeypatch.setattr(ex, "create_sheet",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("利空票不应进入建单")))
    sched.state["errors"] = []
    sched.state["blocked_candidates"] = []
    created = sched.auto_build_sheets(
        chan_db, [{"code": "000333", "name": "美的集团", "entry_price": 90.0,
                   "stop_loss": 87.0, "buy_signal": "二买"}],
        datetime(2026, 12, 2, 14, 35))
    assert created == []
    assert "000333" in sched.state["blocked_candidates"]
    assert any("人工利空阻断" in e.get("error", "") for e in sched.state["errors"])

    from core.chan import chan_audit
    rows = chan_audit.list_recent(chan_db, limit=20, action=chan_audit.ACTION_RISK_BLOCK)
    assert any((r["detail"] or {}).get("stage") == "auto_build_sheets"
               for r in rows)


@pytest.mark.parametrize("auto_on", [False, True])
def test_auto_execute_never_reaches_dispatcher(chan_db, monkeypatch, auto_on):
    """auto_trade_enabled=False/True 两种配置下，被阻断的买单都到不了 dispatcher。"""
    from core.chan import chan_scheduler as sched
    from core.chan import chan_execution_service as ex
    _block(chan_db)
    monkeypatch.setattr(sched, "auto_trade_enabled", lambda: auto_on)
    monkeypatch.setattr(ex, "approve_sheet",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("利空票不应被自动批准")))
    monkeypatch.setattr(ex, "execute_sheet",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("利空票不应被执行")))
    monkeypatch.setattr(ex, "make_dispatcher",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("利空票不应建连下单")))
    sched.state["auto_errors"] = []
    sched.state["blocked_candidates"] = []
    out = sched.auto_execute_sheets(
        chan_db, [{"sheet_id": 1, "code": "000333", "signal_name": "CHAN_B2",
                   "signal_type": "OPEN"}],
        datetime(2026, 12, 2, 14, 35))
    if auto_on:
        assert out and out[0]["skipped"] == "blacklist_block"
        assert any("人工利空阻断" in e.get("error", "")
                   for e in sched.state["auto_errors"])
    else:
        assert out == []     # 开关关闭：连批准都不进，更到不了下单


def test_worker_requote_blocked_by_blacklist(chan_db, monkeypatch):
    """追价（自动链路的重下）命中名单 → 收敛 canceled，不调用 place_order。"""
    from core.chan import chan_order_worker as worker
    from core.chan import chan_audit
    _block(chan_db)
    row = _fill(chan_db, trade_date=date(2026, 12, 2), code="000333",
                name="美的集团", signal_name="CHAN_B2", signal_type="OPEN",
                status="submitted", snapshot=json.dumps({"quantity": 1000}))

    class _Disp:
        placed = 0

        def place_order(self, *a, **k):
            _Disp.placed += 1
            return "X"

    out = worker._requote_or_cancel(chan_db, row, _Disp(),
                                    {"quantity": 1000},
                                    datetime(2026, 12, 2, 14, 35))
    assert out == "canceled_blacklist"
    assert row.status == "canceled"
    assert _Disp.placed == 0
    rows = chan_audit.list_recent(chan_db, limit=20,
                                  action=chan_audit.ACTION_RISK_BLOCK)
    assert any((r["detail"] or {}).get("stage") == "requote" for r in rows)


def test_worker_pending_send_blocked_by_blacklist(chan_db, monkeypatch):
    """待发送（重推前）命中名单 → 撤行并收敛 canceled，不调用 place_order。"""
    from core.chan import chan_order_worker as worker
    _block(chan_db)
    row = _fill(chan_db, trade_date=date(2026, 12, 2), code="000333",
                name="美的集团", signal_name="CHAN_B2", signal_type="OPEN",
                status="pending_send",
                snapshot=json.dumps({"quantity": 1000, "popup": {
                    "code": "000333", "direction": "buy", "volume": 1000,
                    "price": 90.0}}))

    class _Disp:
        placed = 0

        def pending_row_state_of(self, *a, **k):
            return "pending"

        def cancel_pending_popup(self, popup):
            return {"ok": True, "detail": "removed"}

        def place_order(self, *a, **k):
            _Disp.placed += 1
            return "X"

    out = worker.process_pending_send(chan_db, row, _Disp(),
                                      datetime(2026, 12, 2, 14, 40))
    assert out == "canceled_blacklist"
    assert row.status == "canceled"
    assert _Disp.placed == 0


# ---------------- 旧入口 / 假开关 ----------------

def test_legacy_backtest_entry_rejected():
    """旧单票回放入口直接拒绝，提示改用组合级 PIT 回测。"""
    from core.chan.chan_engine_runner import run_engine
    with pytest.raises(RuntimeError) as exc:
        run_engine({})
    assert "run_portfolio_engine" in str(exc.value)


# ============================================================
# 第二批：文档写了但引擎没做的纪律项（2026-12-02）
# ============================================================

def _day_df(n=80, start=10.0, step=0.02, amount=1.2e8):
    rows, px = [], start
    for i in range(n):
        o = px
        c = px + step
        rows.append({"date": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
                     "open": o, "high": max(o, c) * 1.01,
                     "low": min(o, c) * 0.99, "close": c,
                     "volume": 1_000_000, "amount": amount})
        px = c
    return pd.DataFrame(rows)


def _eg():
    from core.chan.adapter import chan_module
    return chan_module("strategy.entry_gates")


def test_week_trend_gate_missing_data_rejects():
    eg = _eg()
    g = eg.week_trend_gate(None)
    assert g["ok"] is False and g["known"] is False
    assert "周线" in g["detail"]


def test_amount_gate_strict_08100m():
    eg = _eg()
    df = _day_df()
    df.loc[df.index[-1], "amount"] = 1.0e8
    assert eg.amount_gate(df)["ok"] is True
    df.loc[df.index[-1], "amount"] = 0.8e8          # 边界：恰好 0.8 亿不通过（>）
    assert eg.amount_gate(df)["ok"] is False
    df.loc[df.index[-1], "amount"] = 0.5e8
    assert eg.amount_gate(df)["ok"] is False


def test_structure_targets_from_levels_and_15r():
    eg = _eg()
    n = 70
    df = pd.DataFrame({
        "date": [f"2026-01-{i+1:02d}" for i in range(n)],
        "open": [9.5] * n, "high": [9.6] * n, "low": [9.4] * n,
        "close": [9.5] * n, "volume": [1_000_000] * n, "amount": [1.2e8] * n,
    })
    df.loc[40, "high"] = 12.6                      # 前高（60 日高）
    df.loc[50:, "high"] = 11.6                     # 20 日高
    df.loc[n - 1, "close"] = 10.0
    out = eg.structure_targets(df, 10.0, 9.0, 0.05)
    assert out["target_source"].startswith("结构位")
    assert out["ok"] is True, out
    assert out["r1"] == 1.6 and out["r2"] == 2.6
    # 结构位离得太近 → 不足 1.5R，拒绝建仓
    flat = _day_df(n=80, start=10.0, step=0.0)
    flat["high"] = 10.1
    bad = eg.structure_targets(flat, 10.0, 9.0, 0.05)
    assert bad["ok"] is False and "结构目标不足 1.5R" in bad["reason"]
    assert bad["r1"] == 0.1                       # 实际倍数要如实记录
    # 满足门槛的候选中取「最近」的一个，不跳到最远的结构位
    df2 = df.copy()
    df2.loc[45, "high"] = 11.0                     # 1.0R（不达标）
    df2.loc[46, "high"] = 11.6                     # 1.6R（达标且最近）
    df2.loc[47, "high"] = 13.0                     # 3.0R（更远）
    near = eg.structure_targets(df2, 10.0, 9.0, 0.05)
    assert near["ok"] is True and near["target1"] == 11.6 and near["r1"] == 1.6
    assert near["target2"] == 13.0 and near["r2"] == 3.0


def test_breadth_gate_states_and_unknown_conservative():
    eg = _eg()
    assert eg.breadth_gate(70, 100)["state"] == "强势"
    mid = eg.breadth_gate(45, 100)
    assert mid["state"] == "震荡" and mid["allow_breakout"] is False
    weak = eg.breadth_gate(20, 100)
    assert weak["state"] == "弱势" and weak["allow_pullback"] is False
    unk = eg.breadth_gate(0, 5)
    assert unk["known"] is False and "未知" in unk["state"]
    assert unk["allow_breakout"] is False and unk["allow_pullback"] is True


def test_sector_gate_uses_platform_pit_mapping():
    eg = _eg()
    sm = {"000001": "881001", "000002": ["881001", "881002"], "000003": "881001"}
    # 多板块归属全部保留：任一行业相同即同板块
    one = eg.sector_gate("000002", ["000001"], sm)
    assert one["known"] is True and one["ok"] is True
    assert one["held_same"] == 1 and one["multi_sector"] is True
    two = eg.sector_gate("000002", ["000001", "000003"], sm)
    assert two["ok"] is False and two["held_same"] == 2
    # 映射里没有的票 → 未知，不误拦，单独计数
    unk = eg.sector_gate("000004", [], sm)
    assert unk["known"] is False and unk["ok"] is True


def test_index_cache_never_enters_stock_pool():
    """399006 指数只供判据读取：池构建只 glob A_*_day.json。"""
    import os
    from core.chan.chan_review_service import get_codes, _cache_dir
    p = _cache_dir() / "INDEX_399006_day.json"
    if not p.exists():
        pytest.skip("399006 指数缓存尚未落盘")
    codes = set(get_codes())
    assert "399006" not in codes
    # 000001 是 A 股平安银行，与 INDEX_000001 上证指数同名不同市场，不能混为一谈
    assert os.path.basename(str(p)).startswith("INDEX_")


def test_growth_gate_blocks_below_line():
    eg = _eg()
    below = eg.growth_gate("300750", 2443.96)
    assert below["applicable"] and below["known"] and below["ok"] is False
    above = eg.growth_gate("300750", 2542.18)
    assert above["ok"] is True
    assert eg.growth_gate("600000", 2443.96)["applicable"] is False


def test_holdings_gap_functions_in_vendor_context():
    """持仓侧四条补口在 vendored 上下文（core 包不被平台遮蔽）中验证。"""
    import subprocess
    from core.chan.adapter import vendor_path
    script = r'''
import json
import pandas as pd
from strategy import holdings as H

df = pd.DataFrame({
    "date": [f"2026-11-{d:02d}" for d in range(20, 27)],
    "open": [10.0] * 7, "high": [10.6] * 7, "low": [9.0] * 7,
    "close": [10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 11.5],
    "volume": [1_000_000] * 7, "amount": [1.2e8] * 7,
})
item = {"entry_price": 10.1, "initial_stop": 9.0, "entry_date": "2026-11-20"}
out = {}
out["stop_up"] = H.update_initial_stop(item, df) >= 9.0
d2 = df.copy(); d2.loc[d2.index[-1], "high"] = 14.0
tight = H.update_initial_stop(item, d2)
out["shadow_tight"] = 9.0 < tight < 11.5
d3 = d2.copy(); d3.loc[d3.index[-1], "close"] = 9.2
out["never_down"] = H.update_initial_stop(item, d3) >= 9.0

down = pd.DataFrame({
    "date": [f"2026-11-{d:02d}" for d in range(20, 27)],
    "open": [10.0] * 7, "high": [10.05] * 7, "low": [9.3] * 7,
    "close": [9.9, 9.8, 9.7, 9.6, 9.5, 9.4, 9.3],
    "volume": [1_000_000] * 7, "amount": [1.2e8] * 7,
})
ts = H.check_time_stop({"entry_price": 10.0, "entry_date": "2026-11-20", "tier": "②"}, down)
out["time_stop_half"] = bool(ts["executed"] and ts["action"] == "half" and ts["limit"] == 5)
out["tier3_days"] = H.check_time_stop(
    {"entry_price": 10.0, "entry_date": "2026-11-20", "tier": "③"}, down)["limit"] == 3

n = 40
rows, px = [], 10.0
for i in range(n):
    rows.append({"date": f"2026-01-{i+1:02d}", "open": px, "high": px + 0.2,
                 "low": px - 0.2, "close": px + 0.02,
                 "volume": 1_000_000, "amount": 1.2e8})
    px += 0.02
fb = pd.DataFrame(rows)
ph = float(fb["high"].iloc[:-1].max())
fb.loc[fb.index[-1], ["high", "close", "volume", "amount"]] = [ph + 0.01, ph - 0.05, 100000, 0.2e8]
fbo = H.check_false_breakout({"entry_price": 10.0}, fb)
out["false_breakout_half"] = bool(fbo["executed"] and fbo["action"] == "half")
out["target_invalid"] = bool(H.check_target_invalid(
    {"target_invalid_below": float(fb["close"].iloc[-1]) + 1.0}, fb)["invalid"])
out["target_unknown"] = H.check_target_invalid({}, fb)["known"] is False
print(json.dumps(out))
assert all(out.values()), out
'''
    r = subprocess.run([sys.executable, "-c", script], cwd=vendor_path(),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]


def test_tier3_enable_requires_index_above_ma20():
    from core.chan.adapter import chan_module
    D = chan_module("strategy.discipline_config").D
    assert D.tier3_enabled(3300, 3200) is True
    assert D.tier3_enabled(3100, 3200) is False
    assert D.tier3_enabled(None, 3200) is False
    assert D.time_stop_days("③") == 3 and D.time_stop_days("②") == 5



def test_require_manual_approval_key_removed():
    """代码不读的假开关已从默认配置与发布模板删除。"""
    from core.config import _defaults
    assert "require_manual_approval" not in _defaults()["chan"]
    tpl = (Path(__file__).resolve().parents[4]
           / "packaging" / "config.template.yaml").read_text(encoding="utf-8")
    assert "require_manual_approval" not in tpl
