"""参与率模型卖出侧对称 + 买卖仲裁（2026-12-24）。

买卖两侧共用 ratio、bar_share、bar 级物理上限与 max_days，但：
  * 卖出额度独立——不占买入的当日额度，反过来也不占；
  * 卖出不预留现金（只回款），所以 ``reserved_cash`` 恒为 0；
  * 不可卖（停牌/整日零量）不虚构成交：留痕 ``participation_sell_blocked`` 并把
    残量顺延（停牌日不计入顺延天数，与买入同口径）；
  * 卖出残量同样受 ``participation_max_days`` 约束，到限作废并留痕
    ``participation_sell_expired``。
  * 买卖仲裁：某票当日触发卖出即撤其未成交买单、当日不再接受该票新买单，
    留痕 ``participation_buy_cancelled_by_sell``；同一根 bar 内卖出先于买入执行。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from core.engine.backtest_engine import BacktestEngine
from core.engine.decision import DecisionRecorder
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from tq_iquant_shared.constants import SignalType

from .test_participation import (
    CODE,
    _bar,
    _book,
    _cfg,
    _FillLog,
    _klines_multi,
    _order,
    five_min_rows,
    write_minute_file,
)

MON = date(2026, 7, 27)
TUE = date(2026, 7, 28)
WED = date(2026, 7, 29)
THU = date(2026, 7, 30)
FRI = date(2026, 7, 31)

CODE_A = CODE                  # 000001.SZ
CODE_B = "000002.SZ"
CODE_C = "000003.SZ"


def test_sell_side_slices_carries_and_never_reserves_cash(tmp_path):
    """卖出按同一参与率切片、残量顺延到 max_days、绝不一次卖光。

    夹具：前 5 日均量 10000、ratio 0.10 → 每日额度 1000 股；卖单 2500 股 →
    D2 成交 1000（顺延）、D3 成交 1000（满 2 天作废 500）。
    """
    write_minute_file(tmp_path, CODE,
                      five_min_rows(TUE) + five_min_rows(WED), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, TUE): 10000, (CODE, WED): 10000},
                 recorder=rec, cfg=_cfg(max_days=2))
    order = _order(2500)

    out2 = book.fill(order=order, day=TUE, day_volume=100000, day_open=None,
                     lot=100, fill_fn=_FillLog(),
                     bar_time=datetime(2026, 7, 28), side="SELL")
    assert (out2.status, out2.filled_qty, out2.remaining, out2.days_used) == (
        "deferred", 1000, 1500, 1)
    assert book.reserved_cash() == Decimal("0")          # 卖出不预留现金

    order.quantity = out2.remaining
    order.participation_days_used = out2.days_used
    out3 = book.fill(order=order, day=WED, day_volume=100000, day_open=None,
                     lot=100, fill_fn=_FillLog(),
                     bar_time=datetime(2026, 7, 29), side="SELL")
    assert (out3.status, out3.filled_qty, out3.remaining, out3.days_used) == (
        "expired", 1000, 0, 2)
    assert book.reserved_cash() == Decimal("0")

    res = book.result()
    assert res["sell_filled_qty"] == 2000 and res["sell_fill_days"] == 2
    assert res["sell_expired_signals"] == 1
    # 买入侧统计与预留完全不受卖出影响（额度独立）
    assert res["filled_qty"] == 0 and res["fill_trades"] == 0
    assert res["expired_signals"] == 0 and res["open_reservations"] == 0
    assert res["sell_daily_participation_max"] <= float(_cfg().ratio)

    gates = [e.gate for e in rec.drain()]
    assert "participation_sell_fill" in gates
    assert "participation_sell_defer" in gates
    assert "participation_sell_expired" in gates
    assert "participation_fill" not in gates
    assert "participation_defer" not in gates


def test_sell_blocked_on_suspended_day_is_traced_and_carried(tmp_path):
    """不可卖（整日零量/停牌）不虚构成交：留痕 participation_sell_blocked + 顺延。"""
    write_minute_file(tmp_path, CODE, five_min_rows(TUE, volume=0), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, TUE): 10000}, recorder=rec, cfg=_cfg(max_days=2))

    out = book.fill(order=_order(1000), day=TUE, day_volume=0,
                    day_open=Decimal("10"), lot=100, fill_fn=_FillLog(),
                    bar_time=datetime(2026, 7, 28), side="SELL")
    assert (out.status, out.filled_qty, out.remaining) == ("suspended", 0, 1000)
    assert out.days_used == 0                     # 停牌日不计入顺延天数
    assert book.reserved_cash() == Decimal("0")
    res = book.result()
    assert res["sell_blocked_days"] == 1 and res["sell_filled_qty"] == 0
    assert "participation_sell_blocked" in [e.gate for e in rec.drain()]


# --------------------------------------------------------------------------
# 12. 端到端回归：周二收盘触发风控 → 周三竞价分片卖出
# --------------------------------------------------------------------------

def _make_risk_portfolio(**flags):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"),
                              daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("1000000"),
                     risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.formula_signals = [{"signal_name": "open_sig",
                            "signal_type": SignalType.OPEN, "trigger_value": 1}]
    ctx.strategy_risk = StrategyRiskManager(stop_loss_ratio=Decimal("0.05"),
                                            take_profit_ratio=Decimal("0.9"),
                                            trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    for key, value in flags.items():
        setattr(port, key, value)
    return port, ctx


def _multi_signals(codes, days):
    cache = {}
    for code in codes:
        for i, day in enumerate(days):
            cache[(1, code, datetime(day.year, day.month, day.day))] = [
                {"name": "open_sig", "value": 1 if i == 0 else -1}]
    return cache


def test_sell_after_close_risk_is_sliced_and_precedes_new_buys(tmp_path):
    """周一信号 → 周二竞价分片买入 → 周二收盘两只触发风控 → 周三竞价分片卖出。

    规格：
      * A（日量 20000）/ C（20000）：每日额度 2000 股；B 周一 60000 → 周二额度
        6000（一次性买满），周三额度 = 10% × mean(60000, 48000) = 5400。
      * 周一信号 → 周二分片买入：A 2000（残量 4000）、B 6000、C 2000。
      * 周二收盘 A/B 跌到 9.05（成本 ~10，-9.5%）→ 风控卖单在周二收盘产生、
        周三竞价执行。
      * 周二仲裁：A 的 4000 股未成交买单作废（participation_buy_cancelled_by_sell），
        周三不再有 A/B 的新买入。
      * 周三：先卖后买；A 卖 2000（1 天）、B 卖 5400（额度用尽，残量 600 顺延）；
        C 当日买入仍拿到完整 2000 股额度（卖出不占买入额度）。
    """
    rows_by_code = {
        CODE_A: [
            _bar(MON, Decimal("10"), Decimal("10"), 20000),
            _bar(TUE, Decimal("10"), Decimal("9.05"), 20000),
            _bar(WED, Decimal("9.05"), Decimal("9.0"), 20000),
            _bar(THU, Decimal("9.0"), Decimal("9.0"), 20000),
        ],
        CODE_B: [
            _bar(MON, Decimal("10"), Decimal("10"), 60000),
            _bar(TUE, Decimal("10"), Decimal("9.05"), 48000),
            _bar(WED, Decimal("9.05"), Decimal("9.0"), 48000),
            _bar(THU, Decimal("9.0"), Decimal("9.0"), 48000),
        ],
        CODE_C: [
            _bar(MON, Decimal("10"), Decimal("10"), 20000),
            _bar(TUE, Decimal("10"), Decimal("10.05"), 20000),
            _bar(WED, Decimal("10.05"), Decimal("10.1"), 20000),
            _bar(THU, Decimal("10.1"), Decimal("10.1"), 20000),
        ],
    }
    write_minute_file(tmp_path, CODE_A,
                      five_min_rows(TUE, price=10.0, volume=1000)
                      + five_min_rows(WED, price=9.0, volume=1000), "lc5")
    write_minute_file(tmp_path, CODE_B,
                      five_min_rows(TUE, price=10.0, volume=1000)
                      + five_min_rows(WED, price=9.0, volume=1000)
                      + five_min_rows(THU, price=9.0, volume=1000), "lc5")
    write_minute_file(tmp_path, CODE_C,
                      five_min_rows(TUE, price=10.0, volume=1000)
                      + five_min_rows(WED, price=10.05, volume=1000)
                      + five_min_rows(THU, price=10.1, volume=1000), "lc5")

    port, ctx = _make_risk_portfolio(
        daily_participation_enabled=True,
        daily_participation_ratio=Decimal("0.10"),
        participation_bar_share=Decimal("0.10"),
        intraday_granularity="5m",
        participation_max_days=3,
        participation_min_slice_amount=Decimal("0"),
        minute_root=str(tmp_path),
    )
    res = BacktestEngine().run(
        port, klines=_klines_multi(rows_by_code),
        signal_cache=_multi_signals([CODE_A, CODE_B, CODE_C], [MON, TUE, WED, THU]),
        run_options={"minute_root": str(tmp_path)})

    trades = res["trades"]

    def _day(t):
        return t.trade_time.date()

    def _qty(rows):
        return sum(t.quantity for t in rows)

    # 周二竞价分片建仓
    tue = [t for t in trades if _day(t) == TUE]
    tue_buys = [t for t in tue if t.trade_type.value == "BUY"]
    assert {t.stock_code for t in tue_buys} == {CODE_A, CODE_B, CODE_C}
    assert _qty([t for t in tue_buys if t.stock_code == CODE_A]) == 2000
    assert _qty([t for t in tue_buys if t.stock_code == CODE_B]) == 6000
    assert _qty([t for t in tue_buys if t.stock_code == CODE_C]) == 2000
    assert len([t for t in tue_buys if t.stock_code == CODE_A]) > 1   # 分片，不是一笔

    # 周二收盘浮亏按正确成本计入（快照 positions：cost_value = avg_cost × 数量）
    snap_tue = [s for s in res["snapshots"] if s["snap_date"] == TUE][0]
    pos_a = [p for p in snap_tue["positions"] if p["stock_code"] == CODE_A][0]
    assert pos_a["quantity"] == 2000
    assert pos_a["sellable_quantity"] == 0            # T+1：当日买入不可卖
    a_buys = [t for t in tue_buys if t.stock_code == CODE_A]
    a_cost = (sum(t.amount for t in a_buys)
              + sum(t.commission + t.stamp_duty + t.transfer_fee for t in a_buys))
    cost_value = Decimal(pos_a["cost_value"])
    market_value = Decimal(pos_a["market_value"])
    assert abs(cost_value - a_cost) < Decimal("0.01")     # 成本 = 周二买入切片总额（含费）
    assert market_value < cost_value                      # 浮亏已按正确成本计入
    assert market_value == Decimal(2000) * Decimal("9.05")  # 收盘价估值

    # 周三：先卖后买
    wed = [t for t in trades if _day(t) == WED]
    sell_idx = [i for i, t in enumerate(wed) if t.trade_type.value == "SELL"]
    buy_idx = [i for i, t in enumerate(wed) if t.trade_type.value == "BUY"]
    assert sell_idx and buy_idx and max(sell_idx) < min(buy_idx)
    wed_sells = [t for t in wed if t.trade_type.value == "SELL"]
    wed_buys = [t for t in wed if t.trade_type.value == "BUY"]
    assert _qty([t for t in wed_sells if t.stock_code == CODE_A]) == 2000
    # B 当日卖出席位额度 = 10% × mean(60000, 48000) = 5400，残量 600 顺延
    assert _qty([t for t in wed_sells if t.stock_code == CODE_B]) == 5400
    assert len([t for t in wed_sells if t.stock_code == CODE_B]) > 1        # 分片卖出
    # 周三新买入不含这两票，且 C 拿到完整当日额度（卖出不占买入额度）
    assert {t.stock_code for t in wed_buys} == {CODE_C}
    assert _qty(wed_buys) == 2000

    # 周四：B 卖出残量 600 顺延成交；C 继续自己的第二轮买入 2000
    thu = [t for t in trades if _day(t) == THU]
    assert _qty([t for t in thu
                 if t.trade_type.value == "SELL" and t.stock_code == CODE_B]) == 600
    assert _qty([t for t in thu if t.trade_type.value == "BUY"]) == 2000
    assert ctx.positions[CODE_A].quantity == 0
    assert ctx.positions[CODE_B].quantity == 0

    # 仲裁留痕：A 的 4000 股未成交买单被卖出撤掉
    cancels = [(d["stock_code"], d["requested_qty"]) for d in res["decisions"]
               if d["gate"] == "participation_buy_cancelled_by_sell"]
    assert (CODE_A, 4000) in cancels
    # 卖出侧统计：A 1 天 + B 2 天、残量顺延、无作废
    stats = res["participation"]
    assert stats["sell_filled_qty"] == 2000 + 6000
    assert stats["sell_fill_days"] == 3
    assert stats["sell_avg_fill_days"] == 1.5
    assert stats["sell_daily_participation_samples"] == 3
    assert stats["sell_expired_signals"] == 0

    # 卖出没有一次性卖光：B 的 6000 股分两天成交
    b_days = sorted({_day(t) for t in trades
                     if t.stock_code == CODE_B and t.trade_type.value == "SELL"})
    assert b_days == [WED, THU]


# --------------------------------------------------------------------------
# 13. 卖出当日禁买必须随换日解除（P0 回归，2026-12-24）
# --------------------------------------------------------------------------

MON2 = date(2026, 8, 3)     # T+3
TUE2 = date(2026, 8, 4)     # T+4：新的买入信号日
WED2 = date(2026, 8, 5)     # T+5：该信号应当成交


def _signals_hot(hot_days, days):
    """只在 ``hot_days`` 当天给 1（OPEN 触发），其余日给 -1（不触发）。"""
    cache = {}
    for day in days:
        cache[(1, CODE_A, datetime(day.year, day.month, day.day))] = [
            {"name": "open_sig", "value": 1 if day in hot_days else -1}]
    return cache


def test_sell_ban_cleared_on_next_day_so_later_buy_signal_fills(tmp_path):
    """某票 T 日触发卖出后，T+1~T+3 无任何卖出，T+5 的新买入信号必须正常成交。

    时间轴（T = WED，卖出成交日）：TUE 建仓 2000 股，TUE 收盘跌到 9.05 触发
    -5% 止损 → 卖出信号在 TUE 产生、WED 分片成交完，仓位归零；THU/FRI/MON2
    （T+1~T+3）无任何卖出；TUE2（T+4）重新给出买入信号，T+5（WED2）必须成交。

    旧实现把换日重置写在 ``if _sell_keys:`` 里面，只在「当日又出现卖出」时才
    换日；TUE 之后不再有新的卖出，禁买集合便永久保留 TUE 的键，TUE2 的买单在
    bar 上被当成「该票当日已触发卖出」直接丢弃（留痕
    participation_buy_cancelled_by_sell），该票整段回测再也买不回来。
    """
    days = [MON, TUE, WED, THU, FRI, MON2, TUE2, WED2]
    rows_by_code = {
        CODE_A: [
            _bar(MON, Decimal("10"), Decimal("10"), 20000),
            _bar(TUE, Decimal("10"), Decimal("9.05"), 20000),
            _bar(WED, Decimal("9.05"), Decimal("9.0"), 20000),
            _bar(THU, Decimal("9.0"), Decimal("9.0"), 20000),
            _bar(FRI, Decimal("9.0"), Decimal("9.0"), 20000),
            _bar(MON2, Decimal("9.0"), Decimal("9.0"), 20000),
            _bar(TUE2, Decimal("9.0"), Decimal("9.0"), 20000),
            _bar(WED2, Decimal("9.0"), Decimal("9.0"), 20000),
        ],
    }
    write_minute_file(tmp_path, CODE_A,
                      five_min_rows(TUE, price=10.0, volume=1000)
                      + five_min_rows(WED, price=9.0, volume=1000)
                      + five_min_rows(WED2, price=9.0, volume=1000), "lc5")

    port, ctx = _make_risk_portfolio(
        daily_participation_enabled=True,
        daily_participation_ratio=Decimal("0.10"),
        participation_bar_share=Decimal("0.10"),
        intraday_granularity="5m",
        participation_max_days=3,
        participation_min_slice_amount=Decimal("0"),
        minute_root=str(tmp_path),
    )
    res = BacktestEngine().run(
        port, klines=_klines_multi(rows_by_code),
        signal_cache=_signals_hot({MON, TUE2}, days),
        run_options={"minute_root": str(tmp_path)})

    trades = res["trades"]

    def _day(t):
        return t.trade_time.date()

    def _qty(rows):
        return sum(t.quantity for t in rows)

    # 前置：TUE 建仓 2000 股，T 日（WED）卖出 2000 股，仓位归零
    assert _qty([t for t in trades
                 if _day(t) == TUE and t.trade_type.value == "BUY"]) == 2000
    assert _qty([t for t in trades
                 if _day(t) == WED and t.trade_type.value == "SELL"]) == 2000

    # T+1~T+3 无任何卖出（也无任何成交）：旧实现在这段期间无法解除禁买
    assert [t for t in trades if _day(t) in (THU, FRI, MON2)] == []

    # T+5（WED2）新买入信号必须成交：这是本回归的核心断言
    wed2_buys = [t for t in trades
                 if _day(t) == WED2 and t.trade_type.value == "BUY"]
    assert _qty(wed2_buys) == 2000
    assert len(wed2_buys) > 1                          # 参与率分片，不是单笔假成交
    assert all(t.price == Decimal("9.0") for t in wed2_buys)
    assert ctx.positions[CODE_A].quantity == 2000

    # 唯一一条「被卖出撤单」留痕是 TUE 那笔残量买单；跨日不得再撤单
    cancels = [(d["stock_code"], d["requested_qty"]) for d in res["decisions"]
               if d["gate"] == "participation_buy_cancelled_by_sell"]
    assert cancels == [(CODE_A, 4000)]


# --------------------------------------------------------------------------
# 14. 卖出完成率分母口径（P1，2026-12-24）
# --------------------------------------------------------------------------

def test_sell_completion_denominator_counts_all_created_sell_signals(tmp_path):
    """卖出完成率分母 = **创建过的** SELL 信号数（与买入侧 signals_total 同口径）。

    两个卖出信号、当日额度各 1000 股：CODE 请求 1000 → 当日买满（完成）；
    CODE_B 请求 5000 → 只成交 1000、残量顺延（信号仍 open，未结）。
    旧口径分母只数「已结信号」（_sell_fill_days_per_signal）→ 1/1 = 100%，
    新口径 1/2 = 50%，不再系统性偏高。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(TUE), "lc5")
    write_minute_file(tmp_path, CODE_B, five_min_rows(TUE), "lc5")
    book = _book(tmp_path, ref={(CODE, TUE): 10000, (CODE_B, TUE): 10000},
                 cfg=_cfg(max_days=3))

    done = book.fill(order=_order(1000), day=TUE, day_volume=100000,
                     day_open=None, lot=100, fill_fn=_FillLog(),
                     bar_time=datetime(2026, 7, 28), side="SELL")
    assert (done.status, done.filled_qty) == ("filled", 1000)

    open_order = _order(5000)
    open_order.stock_code = CODE_B
    carried = book.fill(order=open_order, day=TUE, day_volume=100000,
                        day_open=None, lot=100, fill_fn=_FillLog(),
                        bar_time=datetime(2026, 7, 28), side="SELL")
    assert (carried.status, carried.filled_qty) == ("deferred", 1000)

    res = book.result()
    assert res["sell_completed_signals"] == 1
    assert res["sell_signals_total"] == 2      # 未结的顺延信号也计入分母
    assert res["sell_signal_count"] == 1       # 平均成交天数仍只按已结信号取样
    # 买入侧口径不变（不受卖出影响）
    assert res["signals_total"] == 0


# --------------------------------------------------------------------------
# 15. 作废按方向分计（P1，2026-12-24）
# --------------------------------------------------------------------------

def test_cancel_counts_buy_and_sell_signals_separately(tmp_path):
    """``cancelled_signals`` 只数买入侧作废，卖出作废计入 ``sell_cancelled_signals``。"""
    write_minute_file(tmp_path, CODE, five_min_rows(TUE), "lc5")
    write_minute_file(tmp_path, CODE_B, five_min_rows(TUE), "lc5")
    book = _book(tmp_path, ref={(CODE, TUE): 10000, (CODE_B, TUE): 10000},
                 cfg=_cfg(max_days=3))

    buy = book.fill(order=_order(5000), day=TUE, day_volume=100000,
                    day_open=None, lot=100, fill_fn=_FillLog(),
                    bar_time=datetime(2026, 7, 28), side="BUY")
    sell_order = _order(5000)
    sell_order.stock_code = CODE_B
    sell = book.fill(order=sell_order, day=TUE, day_volume=100000,
                     day_open=None, lot=100, fill_fn=_FillLog(),
                     bar_time=datetime(2026, 7, 28), side="SELL")
    assert buy.status == sell.status == "deferred"

    assert book.cancel(1, CODE, bar_time=datetime(2026, 7, 28),
                       reason="卖出信号") is True
    assert book.cancel(1, CODE_B, bar_time=datetime(2026, 7, 28),
                       reason="清仓") is True

    res = book.result()
    assert res["cancelled_signals"] == 1          # 只含买入侧
    assert res["sell_cancelled_signals"] == 1     # 卖出侧独立计数


# --------------------------------------------------------------------------
# 16. 详情页三个「从未写入」字段的真实取值（P1，2026-12-24）
# --------------------------------------------------------------------------

def test_result_exposes_real_expired_qty_and_sell_requested_qty(tmp_path):
    """``expired_qty`` / ``sell_expired_qty`` / ``sell_requested_qty`` 必须有真实值。

    卖出请求 2500 股：TUE 成交 1000（额度）、WED 成交 1000 后达 max_days=2 →
    残量 500 作废。故 expired_qty=0（买入侧未被牵连）、sell_expired_qty=500、
    sell_requested_qty=2500（信号原始请求量），完成率（股数）= 2000/2500。
    """
    write_minute_file(tmp_path, CODE,
                      five_min_rows(TUE) + five_min_rows(WED) + five_min_rows(THU),
                      "lc5")
    book = _book(tmp_path, ref={(CODE, TUE): 10000, (CODE, WED): 10000},
                 cfg=_cfg(max_days=2))
    order = _order(2500)
    order.participation_first_day = TUE       # 引擎在首次尝试时登记信号首日
    o2 = book.fill(order=order, day=TUE, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(),
                   bar_time=datetime(2026, 7, 28), side="SELL")
    order.quantity = o2.remaining
    order.participation_days_used = o2.days_used
    o3 = book.fill(order=order, day=WED, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(),
                   bar_time=datetime(2026, 7, 29), side="SELL")
    assert (o3.status, o3.filled_qty) == ("expired", 1000)

    res = book.result()
    assert res["sell_expired_signals"] == 1
    assert res["sell_expired_qty"] == 500         # 真被作废的残量股数
    assert res["sell_requested_qty"] == 2500      # 信号原始请求量
    assert res["sell_filled_qty"] == 2000         # 完成率（股数）= 2000 / 2500
    assert res["expired_qty"] == 0                # 买入侧计数不被卖出牵连
