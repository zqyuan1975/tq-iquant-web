"""缠论回测成交口径测试：T+1 窗口成交、无未来函数、成本对账、降级链。

vendored 引擎用顶层包名 ``core``/``data``/``strategy``，与平台 ``core`` 冲突，
故与既有 chan 测试一致：所有判据在 vendor 根目录的干净子进程里跑（见
``chan_engine_runner`` 说明），断言结果以 JSON 回传本进程。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.chan.adapter import vendor_path
from core.chan.chan_engine_runner import SUBPROCESS_ENV
from core.chan.subproc import python_command

# ---------------------------------------------------------------- 子进程工具

_LC1_HELPER = '''
import json, os, struct
from pathlib import Path

def lc1_rec(day, hhmm, o, h, l, c, amount, volume):
    y, mo, dd = int(day[:4]), int(day[5:7]), int(day[8:10])
    hh, mi = int(hhmm[:2]), int(hhmm[3:])
    date_code = (y - 2004) * 2048 + mo * 100 + dd
    return struct.pack("<HHfffffII", date_code, hh * 60 + mi,
                       o, h, l, c, amount, int(volume), 0)

def write_lc1(root, code, rows):
    """rows: [(day, 'HH:MM', open, high, low, close, amount, volume)]"""
    market = "sh" if str(code)[0] in ("6", "9") else "sz"
    d = Path(root) / market / "minline"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{market}{code}.lc1"
    p.write_bytes(b"".join(lc1_rec(*r) for r in rows))
    return str(p)

def day_minutes():
    out = []
    for mm in range(9 * 60 + 31, 11 * 60 + 31):
        out.append(mm)
    for mm in range(13 * 60 + 1, 15 * 60 + 1):
        out.append(mm)
    return out
'''


def _run_vendor(script: str, timeout: int = 600) -> dict:
    """在 vendor 根目录的干净子进程里执行脚本，取最后一行 JSON。"""
    root = str(vendor_path())
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "probe.py")
        Path(path).write_text(_LC1_HELPER + "\n" + script, encoding="utf-8")
        proc = subprocess.run(
            python_command([path]), cwd=root, capture_output=True, text=True,
            timeout=timeout, env={**SUBPROCESS_ENV, "PYTHONPATH": root},
            encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            raise AssertionError(f"vendored 子进程失败：{proc.stderr[-3000:]}")
        lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.startswith("{")]
        if not lines:
            raise AssertionError(f"无 JSON 输出：{proc.stdout[-2000:]}{proc.stderr[-2000:]}")
        return json.loads(lines[-1])


# ---------------------------------------------------------------- 分钟取数层

_PROVIDER_PROBE = r'''
import json, shutil, tempfile
from pathlib import Path
from backtest.minute_provider import MinuteProvider

tmp = tempfile.mkdtemp()
mins = day_minutes()
DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]
D1, D2, D3, DC = DAYS[0], DAYS[1], DAYS[2], DAYS[-1]

def build(day, price=10.0, window_price=10.2, skip_window=False, close1500=None,
          window_volume=100):
    rows = []
    for mm in mins:
        hh, mi = f"{mm//60:02d}:{mm%60:02d}".split(":")
        label = f"{hh}:{mi}"
        px = price
        vol = 100
        in_window = 14 * 60 + 31 <= mm <= 14 * 60 + 50
        if in_window and skip_window:
            continue                       # 整个成交窗口的 1 分钟根缺失
        if in_window:
            px, vol = window_price, window_volume
        rows.append((day, label, px, px, px, px, round(px * vol, 2), vol))
    if close1500 is not None:
        rows = [r for r in rows if r[1] != "15:00"]
        rows.append((day, "15:00", close1500, close1500, close1500, close1500,
                     round(close1500 * 200, 2), 200))
    return rows

all_rows = []
for d in DAYS:
    all_rows += build(d, skip_window=(d == D2))
write_lc1(tmp, "600919", all_rows)
p = MinuteProvider(tmp)
cm = p.get("600919")
out = {"errors": p.errors, "root": str(p.root)}

f1 = p.fill("600919", D1)
out["vwap"] = f1["price"]
out["vwap_source"] = f1["source"]
out["vwap_fallback"] = f1["fallback"]
out["window_bars"] = cm.quote(D1).window_bars
out["close_1500"] = cm.quote(D1).close_1500

# first_tick 口径（2026-12-01）：14:31 首分钟开盘价，用于对照实盘「基准价+1 tick」
ft = p.fill("600919", D1, mode="first_tick")
out["first_tick_price"] = ft["price"]
out["first_tick_source"] = ft["source"]
out["first_tick_fallback"] = ft["fallback"]
out["open_1431"] = cm.quote(D1).open_1431
ft_missing = p.fill("600919", D2, mode="first_tick")
out["first_tick_missing_source"] = ft_missing["source"]

# 只改 15:00 根（收盘集合竞价）与 14:30 及以前的根：成交价必须不变
tmp2 = tempfile.mkdtemp()
rows = build(D1)
rows = [r for r in rows if r[1] != "15:00"]
rows.append((D1, "15:00", 99.0, 99.0, 99.0, 99.0, 9900.0, 100))
rows = [(d, t, (9.0 if t == "14:30" else o), (9.0 if t == "14:30" else h),
         (9.0 if t == "14:30" else l), (9.0 if t == "14:30" else c), a, v)
        for (d, t, o, h, l, c, a, v) in rows]
write_lc1(tmp2, "600919", rows)
f2 = MinuteProvider(tmp2).fill("600919", D1)
out["vwap_after_tail_change"] = f2["price"]
out["vwap_after_tail_source"] = f2["source"]

# 降级链：窗口 1 分钟根整体缺失 → 30 分钟下一根开盘
f3 = p.fill("600919", D2)
out["fallback_30m_price"] = f3["price"]
out["fallback_30m_source"] = f3["source"]
out["fallback_30m_fallback"] = f3["fallback"]
# 再缺 → 日线收盘（引擎传入）
f4 = p.fill("600919", "2026-11-10", daily_close=11.11)
out["fallback_daily_price"] = f4["price"]
out["fallback_daily_source"] = f4["source"]
out["fallback_daily_fallback"] = f4["fallback"]
# 完全无分钟数据
empty = tempfile.mkdtemp()
pe = MinuteProvider(empty)
f5 = pe.fill("600919", D1)          # 无分钟数据且无日线兜底价
out["no_data_source"] = f5["source"]
out["no_data_price"] = f5["price"]
out["available"] = pe.available

# 一致性校验：日线收盘/成交量与 1 分钟对不上 → 标注
bad = p.audit_day("600919", D1, 10.5, 200)      # 收盘偏 + 量只有 1 分钟的一小部分
out["audit_kind"] = (bad or {}).get("kind")
out["audit_diff"] = (bad or {}).get("close_diff_pct")
bad2 = p.audit_day("600919", D1, 10.5, 300000)  # 仅收盘偏
out["audit_close_only_kind"] = (bad2 or {}).get("kind")
out["audit_clean"] = p.audit_day("600919", D1, 10.0, 300000)

# 判据只读 ≤14:30：用桩记录收到的最后一根 30 分钟标签
import core.chan as _chan
seen = {}
def _stub(frame):
    seen["last"] = str(frame["date"].iloc[-1])
    seen["n"] = int(len(frame))
    seen["closes"] = round(float(frame["close"].sum()), 4)
    return {"entry_ok": True, "detail": "stub"}
_chan.min30_entry_check = _stub
c1 = p.get("600919").confirm(DC)
out["confirm_last_label"] = seen["last"]
out["confirm_bars"] = seen["n"]
out["confirm_entry_ok"] = c1["entry_ok"]
out["confirm_closes_original"] = seen["closes"]
# 改 14:30 之后的 1 分钟根 → 判据输入完全不变
mutated = []
for d in DAYS:
    if d != DC:
        mutated += build(d, skip_window=(d == D2))
        continue
    mutated += [r for r in build(d) if not ("14:30" < r[1])]
    for mm in range(14 * 60 + 31, 15 * 60 + 1):
        mutated.append((d, f"{mm//60:02d}:{mm%60:02d}", 77.0, 77.0, 77.0, 77.0, 7700.0, 100))
tmp3 = tempfile.mkdtemp()
write_lc1(tmp3, "600919", mutated)
p3 = MinuteProvider(tmp3)
seen.clear()
p3.get("600919").confirm(DC)
out["confirm_last_label_after_tail_change"] = seen["last"]
out["confirm_closes_after_tail_change"] = seen["closes"]
print(json.dumps(out, ensure_ascii=False))
'''


@pytest.fixture(scope="module")
def provider_report():
    return _run_vendor(_PROVIDER_PROBE)


def test_window_vwap_is_1431_to_1450_weighted_average(provider_report):
    """成交价 = 14:31–14:50 的 1 分钟成交量加权均价（20 根）。"""
    assert provider_report["vwap_source"] == "1m_vwap"
    assert provider_report["vwap_fallback"] is False
    assert provider_report["window_bars"] == 20
    assert provider_report["vwap"] == pytest.approx(10.2)


def test_fill_ignores_1430_and_1500_bars(provider_report):
    """15:00（收盘集合竞价）与 14:30 及以前都不参与成交价。"""
    assert provider_report["vwap_after_tail_source"] == "1m_vwap"
    assert provider_report["vwap_after_tail_change"] == pytest.approx(provider_report["vwap"])


def test_signal_frame_never_reads_after_1430(provider_report):
    """30 分钟确认只读标签 ≤ 当日 14:30 的已闭合根。"""
    assert provider_report["confirm_last_label"].endswith(" 14:30")
    assert provider_report["confirm_entry_ok"] is True
    # 涂改 14:30 之后的 1 分钟根：确认输入（根数/收盘合计）必须一字不变
    assert provider_report["confirm_closes_after_tail_change"] == provider_report["confirm_closes_original"]
    assert provider_report["confirm_last_label_after_tail_change"].endswith(" 14:30")


def test_fill_first_tick_uses_1431_open(provider_report):
    """first_tick 口径 = 14:31 首分钟开盘价；缺窗口时按 30 分钟开盘降级。"""
    assert provider_report["first_tick_source"] == "1m_first_tick"
    assert provider_report["first_tick_fallback"] is False
    assert provider_report["first_tick_price"] == pytest.approx(
        provider_report["open_1431"])
    # D2 缺 1 分钟窗口：first_tick 也走同一降级链（30m 开盘），不静默用错价
    assert provider_report["first_tick_missing_source"] == "30m_open"


def test_fill_degrade_chain(provider_report):
    """缺 1 分钟窗口 → 30 分钟下一根开盘 → 日线收盘（打 fallback 标）→ 无数据。"""
    assert provider_report["fallback_30m_source"] == "30m_open"
    assert provider_report["fallback_30m_fallback"] is True
    assert provider_report["fallback_30m_price"] > 0
    assert provider_report["fallback_daily_source"] == "daily_close"
    assert provider_report["fallback_daily_fallback"] is True
    assert provider_report["fallback_daily_price"] == pytest.approx(11.11)
    assert provider_report["no_data_source"] == "none"
    assert provider_report["no_data_price"] is None


def test_daily_close_consistency_check(provider_report):
    """日线收盘/成交量与 1 分钟不一致 → 出 kind 标注；一致则无标注。"""
    assert provider_report["audit_kind"] == "partial_daily_bar"
    assert provider_report["audit_close_only_kind"] == "close_mismatch"
    assert provider_report["audit_diff"] == pytest.approx(-4.762, abs=0.01)
    assert provider_report["audit_clean"] is None


# ---------------------------------------------------------------- 引擎层

_ENGINE_PROBE = r'''
import json, tempfile
import pandas as pd
from pathlib import Path
import backtest.backtest_engine as be

tmp = tempfile.mkdtemp()
mins = day_minutes()
# 120 个交易日的日线（跳过周末），i=95 为信号日
days, d = [], pd.Timestamp("2026-01-05")
while len(days) < 120:
    if d.weekday() < 5:
        days.append(d.strftime("%Y-%m-%d"))
    d += pd.Timedelta(days=1)
SIGNAL_DAY = days[95]
ENTRY_DAY = days[96]
NEXT_DAY = days[97]

daily = pd.DataFrame({
    "date": days, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0,
    "volume": 1_000_000.0, "amount": 10_000_000.0,
})
dfs = {"600919": daily}
index_df = pd.DataFrame({"date": days, "open": 3000.0, "high": 3010.0,
                         "low": 2990.0, "close": 3000.0, "volume": 1e6,
                         "amount": 3e9})

rows = []
for day in days:
    for mm in mins:
        lbl = f"{mm//60:02d}:{mm%60:02d}"
        px = 10.2 if 14*60+31 <= mm <= 14*60+50 else 10.0
        rows.append((day, lbl, px, px, px, px, round(px*100, 2), 100))
write_lc1(tmp, "600919", rows)

# ---- 桩：判据/闸门/止盈止损全部可控（只测成交口径，不测选股） ----
be._precompute_gates = lambda code, df, lo, hi, w, rf, thr=None: {
    "mask": {i: 15 for i in range(max(0, lo), hi + 1)}, "demon": None}
be._ma_score_of = lambda df: (9, "强")

def fake_buy(df, df_week=None, df_30m=None, entry_gates=None):
    last = str(df["date"].iloc[-1])[:10]
    if last == SIGNAL_DAY:
        return {"any_detected": True, "recommendation": {
            "action": "买入", "type": "测试买点", "entry_price": 10.0,
            "initial_stop": 9.5, "stop_loss": 9.5, "atr": 0.2, "atr_pct": 0.02,
            "position_pct": 0.05, "reason": "synthetic"}}
    return {"any_detected": False, "recommendation": {"action": "观望"}}
be.analyze_buy_signals = fake_buy
be.check_take_profit = lambda item, df: {"executed": False}
import core.chan as _chan
_chan.min30_entry_check = lambda frame: {"entry_ok": True, "detail": "stub"}

CONFIG = {"minute_root": tmp, "wyckoff_min": 2, "ma_min": 5}

def run(stop_mode="none"):
    if stop_mode == "none":
        be.check_stop_loss = lambda item, df: {"stop": False, "type": ""}
    else:
        be.check_stop_loss = lambda item, df: {"stop": True, "type": "幅度"}
    return be.run_portfolio_backtest(dfs, index_df=index_df, config=CONFIG)

r = run("none")
out = {"signal_day": SIGNAL_DAY, "entry_day": ENTRY_DAY, "next_day": NEXT_DAY,
       "trades": r["trades"], "gates": r["portfolio_stats"]["gates"],
       "notes": r["notes"], "cost": r["portfolio_stats"]["fill"]["cost"]}

curve = {c["date"]: c for c in r["equity_curve"]}
out["pos_on_signal_day"] = int(curve[SIGNAL_DAY]["n_positions"])
out["pos_on_entry_day"] = int(curve[ENTRY_DAY]["n_positions"])
out["entry_row"] = next((p for p in curve[ENTRY_DAY]["positions"]), None)
out["equity_entry_day"] = curve[ENTRY_DAY]["equity"]
out["cash_entry_day"] = curve[ENTRY_DAY]["cash"]

# T+1：止损必须在买入当日不执行（stop 恒触发 + 买入当日）
r2 = run("amplitude")
out["t1_trades"] = r2["trades"]
out["t1_sell_dates"] = [t["sell_date"] for t in r2["trades"]]
out["t1_exit_sources"] = [t["exit_source"] for t in r2["trades"]]
out["t1_sell_fill"] = [t["sell_fill"] for t in r2["trades"]]

# 成本对账：0 成本口径下 pnl 应等于裸价差
cfg0 = dict(CONFIG, cost={"commission_rate": 0, "commission_min": 0,
                          "stamp_duty_rate": 0, "transfer_fee_rate": 0,
                          "slippage_bps": 0})
r3 = be.run_portfolio_backtest(dfs, index_df=index_df, config=cfg0)
out["zero_cost_trades"] = r3["trades"]

from backtest.backtest_engine import trade_fees, apply_slippage
out["fee_buy_50k"] = trade_fees(50_000, "buy")
out["fee_sell_50k"] = trade_fees(50_000, "sell")
out["fee_small"] = trade_fees(1_000, "buy")
out["slip_buy"] = apply_slippage(10.0, "buy")
out["slip_sell"] = apply_slippage(10.0, "sell")
print(json.dumps(out, ensure_ascii=False, default=str))
'''


@pytest.fixture(scope="module")
def engine_report():
    return _run_vendor(_ENGINE_PROBE)


def test_signal_day_does_not_trade_next_day_fills(engine_report):
    """T 日只出池不成交；T+1 按 14:31–14:50 VWAP 成交。"""
    assert engine_report["pos_on_signal_day"] == 0, "信号当日不得建仓"
    assert engine_report["pos_on_entry_day"] == 1, "次日应建仓"
    assert engine_report["gates"]["pending"] == 1
    assert engine_report["gates"]["fill_1m"] == 1
    entry = engine_report["entry_row"]
    assert entry and entry["code"] == "600919"
    # 持仓成本价 = 窗口 VWAP（10.2），股数 100 股整手
    assert engine_report["entry_row"]["close"] == pytest.approx(10.2)


def test_entry_cash_includes_slippage_and_commission(engine_report):
    """现金扣减 = 股数×VWAP×(1+滑点) + 买入费用（佣金万2.5最低5元+过户费）。"""
    entry = engine_report["entry_row"]
    shares = int(entry["shares"])
    assert shares % 100 == 0 and shares > 0
    px = 10.2 * 1.001
    gross = shares * px
    fee = max(gross * 0.00025, 5.0) + gross * 0.00001
    cash = engine_report["cash_entry_day"]
    assert cash == pytest.approx(1_000_000 - gross - fee, abs=0.02)


def test_no_same_day_sell_and_stop_fills_at_stop_or_next_open(engine_report):
    """T+1 铁律：买入当日不卖；幅度止损按 min(开盘, 止损价) 于次日成交。"""
    trades = engine_report["t1_trades"]
    assert trades, "止损恒触发时至少应有一笔卖出"
    first = trades[0]
    assert first["buy_date"] == engine_report["entry_day"]
    assert first["sell_date"] >= engine_report["next_day"], "买入当日不得卖出"
    assert first["exit_source"] in ("stop_price", "next_open")
    # 次日开盘 10.0 高于止损价 9.5 → 幅度止损取 9.5（不按收盘/开盘虚高）
    assert first["sell_fill"] == pytest.approx(9.5)


def test_cost_reconciliation_and_zero_cost_baseline(engine_report):
    """pnl 必须是费用后净收益；成本全 0 时退化为裸价差。"""
    assert engine_report["fee_buy_50k"] == pytest.approx(50_000 * 0.00025 + 50_000 * 0.00001)
    assert engine_report["fee_sell_50k"] == pytest.approx(
        50_000 * 0.00025 + 50_000 * 0.00001 + 50_000 * 0.0005)
    assert engine_report["fee_small"] == pytest.approx(5.0 + 1_000 * 0.00001)
    assert engine_report["slip_buy"] == pytest.approx(10.01)
    assert engine_report["slip_sell"] == pytest.approx(9.99)

    trade = engine_report["t1_trades"][0]
    shares = int(trade["shares"])
    entry_px = trade["buy_price"] * 1.001
    cost = shares * entry_px + trade["entry_fee"]
    net = shares * (trade["sell_fill"] * 0.999) - trade["sell_fee"]
    assert trade["pnl_pct"] == pytest.approx((net / cost - 1) * 100, abs=0.01)

    zero = engine_report["zero_cost_trades"]
    assert zero, "0 成本口径仍应有成交"
    z = zero[0]
    raw = (z["sell_fill"] / z["buy_price"] - 1) * 100
    assert z["pnl_pct"] == pytest.approx(raw, abs=0.01)


def test_notes_declare_fill_caliber(engine_report):
    """报告口径声明必须写明 T+1 窗口与成本，不再出现「收盘价成交」。"""
    notes = " ".join(engine_report["notes"])
    assert "14:31-14:50" in notes
    assert "30 分钟根收线确认" in notes
    assert "滑点" in notes
    assert "信号日收盘价成交" not in notes
    assert "不再按当日收盘价成交" in notes          # 止损与清仓止盈都是次日开盘


# ---------------------------------------------------------------- 止盈口径

_TP_PROBE = r'''
import json, tempfile
import pandas as pd
import backtest.backtest_engine as be

tmp = tempfile.mkdtemp()
mins = day_minutes()
days, d = [], pd.Timestamp("2026-01-05")
while len(days) < 120:
    if d.weekday() < 5:
        days.append(d.strftime("%Y-%m-%d"))
    d += pd.Timedelta(days=1)
SIGNAL_DAY, ENTRY_DAY, TP_DAY, NEXT_DAY = days[95], days[96], days[97], days[98]

rows = []
for idx, day in enumerate(days):
    o, h, l, c = 10.2, 10.6, 9.9, 10.2
    if idx == 98:                      # 次日开盘故意做成唯一指纹 11.0
        o, h, l = 11.0, 11.2, 10.1
    rows.append({"date": day, "open": o, "high": h, "low": l, "close": c,
                 "volume": 1_000_000.0, "amount": 10_000_000.0})
daily = pd.DataFrame(rows)
dfs = {"600919": daily}
index_df = pd.DataFrame({"date": days, "open": 3000.0, "high": 3010.0,
                         "low": 2990.0, "close": 3000.0, "volume": 1e6,
                         "amount": 3e9})
one = []
for day in days:
    for mm in mins:
        px = 10.2
        one.append((day, f"{mm//60:02d}:{mm%60:02d}", px, px, px, px,
                    round(px*100, 2), 100))
write_lc1(tmp, "600919", one)

be._precompute_gates = lambda code, df, lo, hi, w, rf, thr=None: {
    "mask": {i: 15 for i in range(max(0, lo), hi + 1)}, "demon": None}
be._ma_score_of = lambda df: (9, "强")

def fake_buy(df, df_week=None, df_30m=None, entry_gates=None):
    if str(df["date"].iloc[-1])[:10] == SIGNAL_DAY:
        return {"any_detected": True, "recommendation": {
            "action": "买入", "type": "测试买点", "entry_price": 10.2,
            "initial_stop": 10.0, "stop_loss": 10.0, "atr": 0.1, "atr_pct": 0.01,
            "position_pct": 0.05, "reason": "synthetic"}}
    return {"any_detected": False, "recommendation": {"action": "观望"}}
be.analyze_buy_signals = fake_buy
be.check_stop_loss = lambda item, df: {"stop": False, "type": ""}
import core.chan as _chan
_chan.min30_entry_check = lambda frame: {"entry_ok": True, "detail": "stub"}
CONFIG = {"minute_root": tmp, "wyckoff_min": 2, "ma_min": 5}

def run_tp(action, stage=1):
    be.check_take_profit = lambda item, df: {
        "executed": True, "action": action, "stage": stage, "r_mult": 1.5}
    r = be.run_portfolio_backtest(dfs, index_df=index_df, config=CONFIG)
    return [{k: t.get(k) for k in ("buy_date", "sell_date", "sell_fill", "sell_price",
                                   "exit_source", "sell_reason", "shares", "pnl_pct")}
            for t in r["trades"]]

out = {"signal_day": SIGNAL_DAY, "entry_day": ENTRY_DAY, "tp_day": TP_DAY,
       "next_day": NEXT_DAY, "partial": run_tp("partial"),
       "clear": run_tp("full_clear"),
       "plan": be.D.take_profit_plan(10.2, 10.0, 10.2)}
print(json.dumps(out, ensure_ascii=False, default=str))
'''


@pytest.fixture(scope="module")
def tp_report():
    return _run_vendor(_TP_PROBE)


def test_partial_tp_fills_at_achievable_target(tp_report):
    """R 倍数分批止盈是价格触发：按 max(当日开盘, 目标价) 成交，不用收盘价。"""
    t1 = float(tp_report["plan"]["t1_price"])
    trades = [t for t in tp_report["partial"] if t["exit_source"] == "tp_target"]
    assert trades, tp_report["partial"]
    t = trades[0]
    assert t["sell_date"] == tp_report["tp_day"]
    assert t["sell_fill"] == pytest.approx(t1)
    assert t["sell_fill"] != pytest.approx(10.2), "不得退化为当日收盘价"
    assert t["shares"] == 2450, "1.5R 卖 50% 原建仓股数（4900 → 2450）"


def test_full_clear_tp_fills_at_next_open(tp_report):
    """清仓类止盈收盘才判定 → 次日开盘成交（与止损同口径）。"""
    trades = [t for t in tp_report["clear"] if t["exit_source"] == "next_open"]
    assert trades, tp_report["clear"]
    t = trades[0]
    assert t["sell_date"] == tp_report["next_day"]
    assert t["sell_fill"] == pytest.approx(11.0), "应按次日开盘价成交"
