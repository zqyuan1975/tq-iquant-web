"""参与率模型卖出侧对称（2026-12-24）：切片 / 独立额度 / 顺延 / 不可卖留痕。

买卖两侧共用 ratio、bar_share、bar 级物理上限与 max_days，但：
  * 卖出额度独立——不占买入的当日额度，反过来也不占；
  * 卖出不预留现金（只回款），所以 ``reserved_cash`` 恒为 0；
  * 不可卖（停牌/整日零量）不虚构成交：留痕 ``participation_sell_blocked`` 并把
    残量顺延（停牌日不计入顺延天数，与买入同口径）；
  * 卖出残量同样受 ``participation_max_days`` 约束，到限作废并留痕
    ``participation_sell_expired``。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from core.engine.decision import DecisionRecorder

from .test_participation import (
    CODE,
    _book,
    _cfg,
    _FillLog,
    _order,
    five_min_rows,
    write_minute_file,
)

TUE = date(2026, 7, 28)
WED = date(2026, 7, 29)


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
