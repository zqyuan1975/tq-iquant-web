"""每日参与率 + 跨日累积成交模型（``core.engine.participation``）单元测试。

覆盖：
  1. 无前视——当日累计上限只认「前 5 个交易日日均量」，当日成交量再大也不抬额度；
  2. 跨日累积——残量逐日顺延，满 ``participation_max_days`` 后作废留痕；
  3. 停牌/零量——volume==0 的 bar 不成交，整日零量不计入顺延天数；
  4. 单位换算——TDX volume 是**股**，ratio×volume 直接得股数（不乘 100）；
  5. 切片过碎保护——单笔金额低于 min_slice_amount **不再丢片**，而是把剩余量
     合并到当前片一次做完（v4）；余量本身不足时同样一次成交；
  6. 现金预留与失效作废——残量占住现金，卖出信号到达即释放并留痕；
  7. 开关默认关闭等价性——同一份数据，开关关/显式 False 结果逐位一致。
"""
from __future__ import annotations

import struct
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import polars as pl
import pytest

from core.engine.backtest_engine import BacktestEngine
from core.engine.decision import DecisionRecorder
from core.engine.market_rules import exchange_dir_for_code
from core.engine.participation import (
    ParticipationBook,
    ParticipationConfig,
    MinuteSliceReader,
)
from core.engine.portfolio import Portfolio
from core.engine.position import lot_size_for
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from tq_iquant_shared.constants import SignalType


# --------------------------------------------------------------------------
# 通达信分钟文件夹具
# --------------------------------------------------------------------------

def _date_code(day: date) -> int:
    return (day.year - 2004) * 2048 + day.month * 100 + day.day


def _lc_rec(day: date, minute: int, o, h, l, c, amount, volume) -> bytes:
    return struct.pack("<HHfffffII", _date_code(day), minute,
                       o, h, l, c, amount, int(volume), 0)


def write_minute_file(root, code: str, rows, ext: str) -> str:
    """rows: [(date, minute, o, h, l, c, amount, volume)]。

    文件名按 6 位数字归一（``000001.SZ`` → ``sz000001.lc5``），与真实 vipdoc 一致。
    """
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    market = exchange_dir_for_code(digits)
    sub = "minline" if ext == "lc1" else "fzline"
    folder = root / market / sub
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("%s%s.%s" % (market, digits, ext))
    path.write_bytes(b"".join(_lc_rec(*r) for r in rows))
    return str(path)


def five_min_rows(day: date, *, price=10.0, volume=1000, bars=48,
                  amount_ratio=1.0):
    """一天 48 根 5 分钟根（标签 09:35 → 15:00）。"""
    rows = []
    for i in range(bars):
        minute = 9 * 60 + 35 + 5 * i          # 575, 580, ...
        rows.append((day, minute, price, price, price, price,
                     price * volume * amount_ratio, volume))
    return rows


D1 = date(2026, 7, 29)
D2 = date(2026, 7, 30)
D3 = date(2026, 7, 31)
D4 = date(2026, 8, 3)
CODE = "000001.SZ"


def _cfg(**kw) -> ParticipationConfig:
    # 夹具沿用「日级额度是唯一总量约束」的口径（bar_share=0.10、物理上限关闭），
    # 使各用例的额度断言保持可比。注意 v4 起 bar_share 是**单根 bar 上限**（不再是
    # 均摊下限）：上限过紧时会按「剩余需要量 ÷ 剩余槽位」提升并计 bar_cap_raised_count，
    # 相关新增行为由文件末尾「12. v4 上限语义与最小切片绕过」一节单独覆盖。
    params = dict(enabled=True, ratio=Decimal("0.10"), granularity="5m",
                  max_days=3, min_slice_amount=Decimal("0"),
                  bar_share=Decimal("0.10"),
                  bar_volume_factor=Decimal("0"))
    params.update(kw)
    return ParticipationConfig(**params)


class _FillLog:
    """假成交：按请求量全额成交，记录 (qty, price, bar_volume)。"""

    def __init__(self):
        self.calls = []
        self.cash = Decimal("1000000")

    def __call__(self, qty, price, bar_volume):
        self.calls.append((qty, price, bar_volume))
        return SimpleNamespace(quantity=qty, price=price)


def _order(qty=5000):
    return SimpleNamespace(
        strategy_id=1, portfolio_id=1, stock_code=CODE, quantity=qty,
        participation_days_used=0, participation_first_day=None,
        participation_origin_qty=0,
    )


def _book(tmp_path, *, ref=None, cfg=None, recorder=None):
    return ParticipationBook(
        cfg or _cfg(), recorder or DecisionRecorder(),
        ref if ref is not None else {(CODE, D2): 10000},
        cost_params={"min_commission": Decimal("5"),
                     "buy_commission_rate": Decimal("0.00025"),
                     "transfer_fee_rate": Decimal("0.00001")},
        reader=MinuteSliceReader(str(tmp_path)),
    )


# --------------------------------------------------------------------------
# 1. 无前视
# --------------------------------------------------------------------------

def test_day_cap_uses_prev5d_avg_not_today_volume(tmp_path):
    """当日累计上限 = ratio × 前5日均量；当日成交量放大到 10 亿也不抬额度。

    夹具：48 根 5m、每根 1000 股、ratio=0.1 → 单 bar 上限 100 股；
    前 5 日均量 10000 股 → 当日上限 1000 股。请求 5000 股。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    book = _book(tmp_path)
    log = _FillLog()
    order = _order(5000)

    out = book.fill(order=order, day=D2, day_volume=2_000_000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    assert out.filled_qty == 1000          # 被前5日均量额度卡住，不是 4800
    assert out.remaining == 4000
    assert out.status == "deferred"
    assert all(q % 100 == 0 for q, _p, _v in log.calls)
    assert sum(q for q, _p, _v in log.calls) == 1000

    # 同一份分钟数据，把「当日成交量」放大 500 倍：额度与成交结果必须不变
    book2 = _book(tmp_path)
    log2 = _FillLog()
    out2 = book2.fill(order=_order(5000), day=D2, day_volume=1_000_000_000,
                      day_open=None, lot=100, fill_fn=log2,
                      bar_time=datetime(2026, 7, 30))
    assert out2.filled_qty == out.filled_qty
    assert sum(q for q, _p, _v in log2.calls) == sum(q for q, _p, _v in log.calls)


def test_no_history_fails_open_with_event(tmp_path):
    """无前 5 日历史（新股/区间首日）：当日额度 fail-open，只受单 bar 限制，且留痕。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={}, recorder=rec)
    out = book.fill(order=_order(5000), day=D2, day_volume=1_000_000,
                    day_open=None, lot=100, fill_fn=_FillLog(),
                    bar_time=datetime(2026, 7, 30))
    # 48 根 × 100 股 = 4800（单 bar 限制），未被当日额度截断
    assert out.filled_qty == 4800
    gates = [e.gate for e in rec.drain()]
    assert "participation_no_history" in gates


# --------------------------------------------------------------------------
# 2. 跨日累积 / 过期
# --------------------------------------------------------------------------

def test_same_day_bar_retries_charge_one_trading_day(tmp_path):
    """分钟周期同一交易日的多根 bar 重试：只扣一天预算，切片量不重复使用。

    分钟策略的残量会回队、当日每根 bar 都再调一次 ``fill``。旧实现每次调用都
    ``days_used += 1`` 并从当日第一根切片重读 → max_days 被当成 bar 数消耗，
    且同一交易日的额度/切片量被重复发放（一天成交远超当日上限）。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2) + five_min_rows(D3), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 10000, (CODE, D3): 10000},
                 cfg=_cfg(max_days=3))
    order = _order(5000)
    order.participation_origin_qty = 5000
    order.participation_first_day = D2
    log = _FillLog()

    o1 = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                   lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30, 9, 35))
    assert (o1.filled_qty, o1.remaining, o1.days_used) == (1000, 4000, 1)
    assert o1.status == "deferred"

    # 同日后续 bar 重试（引擎会把残量与已用天数写回订单）
    order.quantity = o1.remaining
    order.participation_days_used = o1.days_used
    o2 = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                   lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30, 9, 40))
    assert o2.filled_qty == 0              # 当日额度已用尽：切片量不重复发放
    assert o2.days_used == 1               # 同一交易日不重复扣预算
    assert o2.remaining == 4000

    # 再试一次仍然只扣一天（多根 bar 重试不会把 max_days 当 bar 数消耗）
    order.participation_days_used = o2.days_used
    o2b = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30, 9, 45))
    assert (o2b.filled_qty, o2b.days_used) == (0, 1)

    # 次一交易日才继续扣预算（残量仍按交易日顺延）
    order.participation_days_used = o2b.days_used
    o3 = book.fill(order=order, day=D3, day_volume=100000, day_open=None,
                   lot=100, fill_fn=log, bar_time=datetime(2026, 7, 31, 9, 35))
    assert (o3.filled_qty, o3.remaining, o3.days_used) == (1000, 3000, 2)
    # 全天累计成交 = 2000 股 = 2 个交易日 × 当日上限 1000，不因同日重试多成交
    assert book.result()["filled_qty"] == 2000
    assert sum(q for q, _p, _v in log.calls) == 2000


def test_cross_day_accumulation_then_expire(tmp_path):
    """残量逐日顺延：D2/D3 各 1000 股，D4 达 max_days=3 → 作废并留痕。"""
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2) + five_min_rows(D3) + five_min_rows(D4),
                      "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, D2): 10000, (CODE, D3): 10000,
                                (CODE, D4): 10000}, recorder=rec)
    order = _order(5000)
    order.participation_origin_qty = 5000
    order.participation_first_day = D2

    o2 = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 30))
    assert (o2.filled_qty, o2.remaining, o2.days_used) == (1000, 4000, 1)

    order.quantity = o2.remaining
    order.participation_days_used = o2.days_used
    o3 = book.fill(order=order, day=D3, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 31))
    assert (o3.filled_qty, o3.remaining, o3.days_used) == (1000, 3000, 2)

    order.quantity = o3.remaining
    order.participation_days_used = o3.days_used
    o4 = book.fill(order=order, day=D4, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 8, 3))
    assert (o4.filled_qty, o4.remaining, o4.days_used) == (1000, 0, 3)
    assert o4.status == "expired"
    assert book.reserved_cash() == Decimal("0")   # 作废即释放预留

    gates = [e.gate for e in rec.drain()]
    assert "participation_expired" in gates
    res = book.result()
    assert res["expired_signals"] == 1
    # 真正被作废的残量股数（original 5000 − 成交 3000 = 2000），不是请求量与笔数
    assert res["expired_qty"] == 2000
    assert res["filled_qty"] == 3000
    assert res["daily_participation_p50"] is not None
    assert res["price_source"]["vwap"] > 0


# --------------------------------------------------------------------------
# 3. 停牌 / 零量
# --------------------------------------------------------------------------

def test_zero_volume_day_suspends_without_consuming_days(tmp_path):
    """整日零量（停牌假根）→ 不成交、不计顺延天数、预留继续占用。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=0), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    order = _order(3000)
    out = book.fill(order=order, day=D2, day_volume=0, day_open=Decimal("10"),
                    lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 30))
    assert out.status == "suspended"
    assert out.filled_qty == 0
    assert out.days_used == 0            # 停牌日不是可交易日
    assert out.remaining == 3000
    # 预留 = 3000 股 × 10 元 + 佣金/过户费（0.025% + 0.001%），不低于最低佣金 5 元
    assert book.reserved_cash() == Decimal("30000") + Decimal("30000") * Decimal("0.00026")
    assert "participation_defer" in [e.gate for e in rec.drain()]


def test_zero_volume_bars_inside_day_are_skipped(tmp_path):
    """日内部分零量 bar 不成交，其他 bar 照常成交。"""
    rows = five_min_rows(D2, bars=10)
    # 前 5 根零量（无成交分钟），后 5 根有量
    rows = [(d, m, o, h, l, c, 0.0, 0) for (d, m, o, h, l, c, a, v) in rows[:5]] \
        + rows[5:]
    write_minute_file(tmp_path, CODE, rows, "lc5")
    book = _book(tmp_path)
    log = _FillLog()
    out = book.fill(order=_order(500), day=D2, day_volume=5000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 500          # 全额成交（后 5 根有量的 bar 承担）
    assert out.status == "filled"
    # 零量 bar 一根都没成交；有量的 bar 各自只能吃到 bar_share 上限
    # （day_cap 1000 × 0.10 = 100 股/根）。v4 起 bar_share 是**上限**，不再按
    # 「剩余额度 ÷ 剩余 bar 数」（旧口径 1000÷5 = 200）均摊抬高单根量。
    assert [q for q, _p, _v in log.calls] == [100, 100, 100, 100, 100]


def test_missing_granularity_falls_back_to_daily_open(tmp_path):
    """该日无 5m 数据（如 2021-01-04~08 缺 .lc5）→ 退化为当日开盘价单笔成交并留痕。"""
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    log = _FillLog()
    out = book.fill(order=_order(5000), day=D2, day_volume=100000,
                    day_open=Decimal("10.00"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30))
    assert out.status == "deferred"
    assert out.filled_qty == 1000         # 当日上限 10% × 10000 股
    assert len(log.calls) == 1
    assert log.calls[0][1] == Decimal("10.00")
    gates = [e.gate for e in rec.drain()]
    assert "participation_daily_fallback" in gates
    res = book.result()
    assert res["fallback_days_list"] == ["2026-07-30"]
    # 成交价来源必须如实标注：退化路径是「当日开盘价单笔」，不是 (O+H+L+C)/4
    assert res["price_source"]["open"] == 1
    assert res["price_source"]["ohlc4"] == 0


def test_zero_volume_policy_reject_blocks_open_fallback(tmp_path):
    """可选严格档：无分钟切片时拒绝按开盘价单笔成交，留痕并顺延，不占现金。"""
    rec = DecisionRecorder()
    book = _book(tmp_path, cfg=_cfg(zero_volume_policy="reject"), recorder=rec)
    log = _FillLog()
    out = book.fill(order=_order(5000), day=D2, day_volume=100000,
                    day_open=Decimal("10.00"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30))
    assert out.status == "deferred"
    assert out.filled_qty == 0
    assert out.remaining == 5000
    assert log.calls == []
    gates = [e.gate for e in rec.drain()]
    assert "participation_zero_volume_reject" in gates
    assert "participation_daily_fallback" not in gates
    res = book.result()
    assert res["zero_volume_rejected_days"] == 1
    assert res["fallback_days_list"] == []
    assert res["price_source"].get("open", 0) == 0
    assert res["open_reservations"] == 0


def test_zero_volume_policy_from_portfolio_default_and_validation():
    """策略默认 fallback_open（逐位旧行为）；仅显式 reject 生效，非法值回落默认。"""
    class _P:
        participation_zero_volume_policy = None

    assert ParticipationConfig.from_portfolio(_P()).zero_volume_policy == "fallback_open"
    _P.participation_zero_volume_policy = "reject"
    cfg = ParticipationConfig.from_portfolio(_P())
    assert cfg.zero_volume_policy == "reject"
    assert cfg.to_dict()["participation_zero_volume_policy"] == "reject"
    _P.participation_zero_volume_policy = "bogus"
    assert ParticipationConfig.from_portfolio(_P()).zero_volume_policy == "fallback_open"


# --------------------------------------------------------------------------
# 4. 单位换算（股 vs 手）
# --------------------------------------------------------------------------

def test_volume_unit_is_shares_not_lots(tmp_path):
    """前 5 日均量 1000 **股** × 10% = 100 股（1 手）；当成 1000 手会放大 100 倍。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000, bars=1), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 1000})
    log = _FillLog()
    out = book.fill(order=_order(1000), day=D2, day_volume=1000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 100
    assert log.calls[0] == (100, Decimal("10.0"), 1000)


# --------------------------------------------------------------------------
# 4b. v2 分层：日级额度是唯一约束，bar 级只是日内分摊
# --------------------------------------------------------------------------

def test_bar_cap_is_allocation_of_day_quota_not_bar_volume(tmp_path):
    """v2：单 bar 上限 = bar_share × 当日额度，**不再**乘该 bar 自身成交量。

    夹具：48 根 5m、每根 1000 股（全天 48000 股）、前 5 日均量 200000 股、
    ratio=0.1 → 当日额度 20000 股；bar_share=0.1 → 单 bar 上限 2000 股。
    旧口径（ratio × bar 量 = 100 股）会切成 200 片，v2 只需 10 片。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 200000})
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 20000          # 当日额度全部用完
    assert len(log.calls) == 10             # 2000 股/片，10 片
    assert all(q == 2000 for q, _p, _v in log.calls)


def test_bar_share_bounds_single_bar_take(tmp_path):
    """bar_share 越小，单根 bar 吃得越少：0.05 → 单 bar 1000 股（额度 20000）。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 200000},
                 cfg=_cfg(bar_share=Decimal("0.05")))
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 20000
    assert len(log.calls) == 20
    assert all(q == 1000 for q, _p, _v in log.calls)


def test_normal_order_completes_in_one_or_two_slices(tmp_path):
    """正常单量（远小于当日额度）：1~2 片完成，不因 bar 量小而碎成几十片。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 500000})    # 额度 5 万股
    log = _FillLog()
    out = book.fill(order=_order(3000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.status == "filled" and out.filled_qty == 3000
    assert len(log.calls) <= 2


def test_bar_share_is_upper_bound_not_floor(tmp_path):
    """v4：``bar_share`` 是**单根 bar 上限**；可完成时不会被提升。

    夹具：day_cap 20000 股、bar_share 0.05 → 单根上限 1000 股；48 根 bar 足以在上限
    内完成 20000 股，故每片恰好 1000 股（20 片），且 ``bar_cap_raised_count`` = 0
    ——上限没有被当成下限抬高（v3 及更早的 ``max()`` 实现遇到更小的 bar_share 时会
    让单根允许量超过 ``bar_share × 当日额度``）。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 200000},
                 cfg=_cfg(bar_share=Decimal("0.05")))
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    ceiling = 20000 * 5 // 100                    # day_cap(20000) × bar_share(0.05)
    assert out.filled_qty == 20000
    assert len(log.calls) == 20
    assert all(q == ceiling for q, _p, _v in log.calls)   # 每片都吃到上限、但不超过
    assert book.result()["bar_cap_raised_count"] == 0


def test_bar_share_too_tight_raises_cap_and_counts(tmp_path):
    """上限过紧做不完时，按「剩余需要量 ÷ 剩余槽位」提升并计 bar_cap_raised_count。

    夹具：day_cap 20000 股、bar_share 0.001 → 单根上限仅 20 股；4 根 bar 按上限最多
    做 80 股，残量永远做不完。现口径提升为 20000 ÷ 4 = 5000 股/片（按手向下取整），
    4 片做满当日额度，每一次提升都计入 ``bar_cap_raised_count``。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000, bars=4), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 200000},
                 cfg=_cfg(bar_share=Decimal("0.001")))
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=4000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    assert out.status == "filled" and out.filled_qty == 20000
    assert [q for q, _p, _v in log.calls] == [5000, 5000, 5000, 5000]
    assert all(q > 20 for q, _p, _v in log.calls)          # 确实被提升到上限之上
    assert book.result()["bar_cap_raised_count"] == 4


def test_day_cap_exhausted_and_carried_counters(tmp_path):
    """当日额度用尽 → 残量跨日；统计 day_cap_exhausted 与 carried_signals。"""
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2) + five_min_rows(D3), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 10000, (CODE, D3): 10000})
    order = _order(5000)
    order.participation_origin_qty = 5000
    order.participation_first_day = D2
    o2 = book.fill(order=order, day=D2, day_volume=48000, day_open=None, lot=100,
                   fill_fn=_FillLog(), bar_time=datetime(2026, 7, 30))
    assert o2.status == "deferred" and o2.filled_qty == 1000
    res = book.result()
    assert res["day_cap_exhausted"] >= 1
    assert res["carried_signals"] == 1 and res["carried_ratio"] == 1.0
    assert res["participation_bar_share"] == 0.1
    assert res["model_version"] == "daily_participation_v4"


def test_total_cap_limits_parent_order(tmp_path):
    """父订单累计上限：切片不得绕开 max_order_amount（记录 25 的 bug）。

    额度很大（前 5 日均量 200000 → 当日额度 20000 股），不裁剪会一次买满；
    给 total_cap_qty=500 后本日最多 500 股，超出部分直接丢弃、不跨日、不预留。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 200000})
    log = _FillLog()
    order = _order(20000)
    order.participation_origin_qty = 20000
    out = book.fill(order=order, day=D2, day_volume=48000, day_open=None, lot=100,
                    fill_fn=log, bar_time=datetime(2026, 7, 30),
                    total_cap_qty=500)
    assert out.filled_qty == 500
    assert out.remaining == 0                       # 超出上限部分丢弃
    assert sum(q for q, _p, _v in log.calls) == 500
    assert book.reserved_cash() == Decimal("0")     # 被裁掉的量不占现金
    res = book.result()
    assert res["amount_cap_dropped_qty"] == 19500
    assert res["amount_cap_trimmed_signals"] == 1
    assert "participation_amount_capped" in [
        e.gate for e in book.recorder.drain()]



def test_reader_uses_share_volume_and_vwap_price(tmp_path):
    """VWAP = 成交额 / 成交量；缺成交额时回落 (O+H+L+C)/4 并标注 price_source。"""
    rows = [
        (D2, 575, 10.0, 10.2, 9.8, 10.0, 501000.0, 50000),    # vwap = 10.02
        (D2, 580, 11.0, 12.0, 10.0, 11.0, 0.0, 1000),         # 无金额 → ohlc4 = 11.0
    ]
    write_minute_file(tmp_path, CODE, rows, "lc5")
    slices = MinuteSliceReader(str(tmp_path)).slices_for(CODE, D2, "5m")
    assert [s.price_source for s in slices] == ["vwap", "ohlc4"]
    assert slices[0].price == Decimal("10.02")
    assert slices[0].volume == 50000
    assert slices[1].price == Decimal("11.0")


def test_reader_maps_bse_92x_to_bj_dir(tmp_path):
    """北交所 920xxx 走 bj 目录（与 engine.market_rules 同一口径）。"""
    code = "920270"
    write_minute_file(tmp_path, code, five_min_rows(D2), "lc5")
    reader = MinuteSliceReader(str(tmp_path))
    slices = reader.slices_for(code, D2, "5m")
    assert slices and len(slices) == 48
    assert exchange_dir_for_code(code) == "bj"
    assert "bj920270" in str(reader.path_for(reader.root, code, "5m"))


def test_reader_accepts_suffixed_code_form(tmp_path):
    """回测里 stock_code 是 ``000006.SZ`` 形态：文件名必须归一成 6 位数字。

    回归：此前直接把 ``000006.SZ`` 拼进文件名 → ``sz000006.SZ.lc5``（不存在），
    首次全量回测因此 14671 次全走「退化成交」路径。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    reader = MinuteSliceReader(str(tmp_path))
    for code in ("000001.SZ", "000001", "000001.XSHE"):
        sl = reader.slices_for(code, D2, "5m")
        assert sl is not None and len(sl) == 48, code
        assert reader.path_for(reader.root, code, "5m").name == "sz000001.lc5"


# --------------------------------------------------------------------------
# 5. 切片过碎保护
# --------------------------------------------------------------------------

def test_min_slice_amount_is_bypassed_instead_of_dropped(tmp_path):
    """单笔金额低于 min_slice_amount 时**不再丢片**，而是把剩余量合并到本片一次做完。

    夹具：day_cap 1000 股、bar_share 0.10 → 单根上限 100 股（100 × 10 元 = 1000 元
    < 2 万元下限）。旧实现（v3 及更早）对该片直接 ``continue``：48 根 bar 一根都不
    成交，残量在 max_days 到期后静默作废、``expired_qty`` 虚增。现口径不丢片：
    把当日剩余额度 1000 股合并到当前片一次做完（无法一次做完时按物理上限切）。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    book = _book(tmp_path, cfg=_cfg(min_slice_amount=Decimal("20000")))
    log = _FillLog()
    out = book.fill(order=_order(5000), day=D2, day_volume=100000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 1000
    assert out.status == "deferred"
    assert [q for q, _p, _v in log.calls] == [1000]     # 合并成一片，不是逐 bar 丢弃
    res = book.result()
    assert res["min_slice_amount_bypassed_count"] == 1
    assert res["min_slice_amount_bypassed_qty"] == 900  # 由 100 股合并到 1000 股
    assert res["expired_qty"] == 0


def test_low_price_small_qty_residual_is_not_expired(tmp_path):
    """低价小量股：残量不再被 min_slice_amount 静默作废，``expired_qty`` 不虚增。

    夹具：单价 2.00 元、day_cap 10000 股、bar_share 0.05 → 单根上限 500 股
    （500 × 2 元 = 1000 元 < 2 万元下限），物理上限 k=1.0 → 该 bar 自身量 1000 股。
    订单 1200 股、max_days=1：旧实现 48 根 bar 全部因金额不足跳过 → 当日 0 成交、
    1200 股全部过期作废（expired_qty=1200）。现口径：第 1 片合并到物理上限
    1000 股一次成交，第 2 片把剩余 200 股做完（余量本身不足最小金额，直接成交）。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, price=2.0, volume=1000), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 100000},
                 cfg=_cfg(min_slice_amount=Decimal("20000"),
                          bar_share=Decimal("0.05"),
                          bar_volume_factor=Decimal("1.0"), max_days=1))
    log = _FillLog()
    out = book.fill(order=_order(1200), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    assert out.status == "filled" and out.filled_qty == 1200
    assert [q for q, _p, _v in log.calls] == [1000, 200]
    res = book.result()
    assert res["expired_qty"] == 0 and res["expired_signals"] == 0
    assert res["min_slice_amount_bypassed_count"] == 1
    assert res["min_slice_amount_bypassed_qty"] == 500  # 由 500 股合并到 1000 股


def test_remaining_below_min_slice_amount_fills_in_one_shot(tmp_path):
    """剩余量本身不足最小金额 → 一次性成交（无可再分）。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000, bars=1), "lc5")
    book = _book(tmp_path, cfg=_cfg(min_slice_amount=Decimal("20000")))
    log = _FillLog()
    out = book.fill(order=_order(100), day=D2, day_volume=1000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))
    assert out.filled_qty == 100
    assert out.status == "filled"
    assert len(log.calls) == 1


# --------------------------------------------------------------------------
# 6. 现金预留与失效作废
# --------------------------------------------------------------------------

def test_residual_reserves_cash_and_cancel_releases_it(tmp_path):
    """残量必须显式占住现金；卖出信号到达 → 立即作废并释放预留。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    out = book.fill(order=_order(5000), day=D2, day_volume=100000,
                    day_open=None, lot=100, fill_fn=_FillLog(),
                    bar_time=datetime(2026, 7, 30))
    assert out.remaining > 0
    reserved = book.reserved_cash()
    assert reserved > 0
    # 排除自身后为 0（本单成交时可用「现金 − 他人预留」）
    assert book.reserved_cash(exclude=(1, CODE)) == Decimal("0")

    rec.drain()
    assert book.cancel(1, CODE, bar_time=datetime(2026, 7, 30), reason="卖出信号")
    assert book.reserved_cash() == Decimal("0")
    gates = [e.gate for e in rec.drain()]
    assert "participation_cancelled" in gates
    assert book.result()["cancelled_signals"] == 1


# --------------------------------------------------------------------------
# 7. 开关关闭等价性（引擎级）
# --------------------------------------------------------------------------

def _klines(rows):
    df = pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "Open": [r[1] for r in rows],
        "High": [r[2] for r in rows],
        "Low": [r[3] for r in rows],
        "Close": [r[4] for r in rows],
        "Volume": [r[5] for r in rows],
    })
    return {CODE: {"1d": df}}


def _make_portfolio(**flags):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"),
                              daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.formula_signals = [{"signal_name": "open_sig",
                            "signal_type": SignalType.OPEN, "trigger_value": 1}]
    ctx.strategy_risk = StrategyRiskManager(stop_loss_ratio=Decimal("0.9"),
                                            take_profit_ratio=Decimal("0.9"),
                                            trailing_stop_ratio=Decimal("0"))
    port.strategies.append(ctx)
    for key, value in flags.items():
        setattr(port, key, value)
    return port, ctx


def _signals(days):
    cache = {}
    for i, day in enumerate(days):
        cache[(1, CODE, datetime(day.year, day.month, day.day))] = [
            {"name": "open_sig", "value": 1 if i == 0 else -1}]
    return cache


KLINES = [
    (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"),
     Decimal("10.2"), 20000),
    (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.4"), Decimal("10.0"),
     Decimal("10.1"), 20000),
    (datetime(2026, 7, 31), Decimal("10.1"), Decimal("10.3"), Decimal("10.0"),
     Decimal("10.2"), 20000),
]


def _run(port, tmp_path, enabled_flag):
    return BacktestEngine().run(
        port, klines=_klines(KLINES), signal_cache=_signals([D1, D2, D3]),
        run_options={"minute_root": str(tmp_path)})


def test_default_off_is_bit_identical(tmp_path):
    """开关关闭（默认）= 显式 False：成交/快照/决策事件逐位一致。"""
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2) + five_min_rows(D3), "lc5")

    port_a, _ = _make_portfolio()
    res_a = _run(port_a, tmp_path, False)
    port_b, _ = _make_portfolio(daily_participation_enabled=False)
    res_b = _run(port_b, tmp_path, False)

    assert res_a["participation"] is None and res_b["participation"] is None
    assert len(res_a["trades"]) == len(res_b["trades"]) == 1
    assert [x.price for x in res_a["trades"]] == [x.price for x in res_b["trades"]]
    assert res_a["snapshots"] == res_b["snapshots"]
    assert res_a["decisions"] == res_b["decisions"]
    # 关闭时成交价 = 日线 open（10.2），不是任何 5m 切片价
    assert res_a["trades"][0].price == Decimal("10.2")


def test_enabled_splits_buy_into_minute_slices(tmp_path):
    """开启后同一笔 BUY 被切成多笔 5m 成交，价格=切片均价，且带参与率统计。"""
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2, volume=1000) + five_min_rows(D3, volume=1000),
                      "lc5")

    port, ctx = _make_portfolio(
        daily_participation_enabled=True,
        daily_participation_ratio=Decimal("0.10"),
        participation_bar_share=Decimal("0.10"),
        intraday_granularity="5m",
        participation_max_days=3,
        participation_min_slice_amount=Decimal("0"),
        minute_root=str(tmp_path),
    )
    res = _run(port, tmp_path, True)

    buys = [t for t in res["trades"] if t.trade_type.value == "BUY"]
    assert len(buys) > 1                      # 切片成交（不是单笔）
    assert all(t.price == Decimal("10.0") for t in buys)
    stats = res["participation"]
    assert stats is not None and stats["fill_trades"] == len(buys)
    # 每日上限 = 10% × 前一日量(20000) = 2000 股
    assert sum(t.quantity for t in buys) <= 2000
    assert stats["daily_participation_max"] is not None


# --------------------------------------------------------------------------
# 8. v3：bar 级物理上限 + 默认值
# --------------------------------------------------------------------------

def test_bar_volume_cap_limits_slice_to_own_bar_volume(tmp_path):
    """v3 物理上限：单切片 ≤ k × 该 bar 自身成交量（k=1.0，记录 27 的缺陷）。

    夹具：48 根 5m、每根 1000 股、前 5 日均量 200000 股、ratio=0.1 →
    当日额度 20000 股；bar_share=0.10 → 单 bar 名义上限 2000 股。没有物理上限时
    一根 bar 会吃掉自身 2 倍量（记录 27 实测 4.8 倍），有上限后每片 ≤ 1000 股。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, D2): 200000}, recorder=rec,
                 cfg=_cfg(bar_volume_factor=Decimal("1.0")))
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    assert out.filled_qty == 20000                 # 当日额度仍全部用完
    assert all(q == 1000 for q, _p, _v in log.calls)   # 每片 = k × bar 量
    assert len(log.calls) == 20
    res = book.result()
    # 第 20 片时当日额度只剩 1000 股，已等于 k×bar 量，无需再裁 → 19 次留痕
    assert res["bar_volume_capped_slices"] == 19
    assert res["bar_volume_capped_qty"] == 19000   # 每片被裁 2000-1000
    assert "participation_bar_volume_capped" in [e.gate for e in rec.drain()]


def test_bar_volume_factor_zero_restores_unbounded_slices(tmp_path):
    """k=0 → 关闭物理上限，退回 v2 行为（单 bar 可吃多倍自身量）。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, volume=1000), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, D2): 200000}, recorder=rec,
                 cfg=_cfg(bar_volume_factor=Decimal("0")))
    log = _FillLog()
    out = book.fill(order=_order(20000), day=D2, day_volume=48000, day_open=None,
                    lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30))

    assert out.filled_qty == 20000
    assert all(q == 2000 for q, _p, _v in log.calls)   # 2 倍自身 bar 量
    assert len(log.calls) == 10
    res = book.result()
    assert res["bar_volume_capped_slices"] == 0
    assert res["bar_volume_capped_qty"] == 0
    assert "participation_bar_volume_capped" not in [e.gate for e in rec.drain()]


def test_max_days_one_expires_partial_fill_on_first_day(tmp_path):
    """max_days=1：残量不跨日，当日没做完即作废并释放预留现金。"""
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2) + five_min_rows(D3), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, D2): 10000, (CODE, D3): 10000},
                 recorder=rec, cfg=_cfg(max_days=1))
    order = _order(5000)
    order.participation_origin_qty = 5000
    order.participation_first_day = D2

    out = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                    lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 30))
    assert out.status == "expired"
    assert out.filled_qty == 1000 and out.remaining == 0
    assert out.days_used == 1
    assert book.reserved_cash() == Decimal("0")        # 作废即释放，不再占现金
    res = book.result()
    assert res["expired_signals"] == 1
    assert res["fill_days"] == 1                       # 次日不再成交
    assert "participation_expired" in [e.gate for e in rec.drain()]


def test_max_days_two_allows_one_extra_day(tmp_path):
    """max_days=2（默认）：信号次日 + 再顺延一个交易日，第三日仍未完成才作废。

    夹具：D2/D3 各 1000 股额度 → D2 成交 1000（defer）→ D3 成交 1000（满 2 天作废）。
    """
    write_minute_file(tmp_path, CODE,
                      five_min_rows(D2) + five_min_rows(D3), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, ref={(CODE, D2): 10000, (CODE, D3): 10000},
                 recorder=rec, cfg=_cfg(max_days=2))
    order = _order(5000)
    order.participation_origin_qty = 5000
    order.participation_first_day = D2

    o2 = book.fill(order=order, day=D2, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 30))
    assert (o2.status, o2.filled_qty, o2.days_used) == ("deferred", 1000, 1)
    assert book.reserved_cash() > 0                    # 残量继续占住现金

    order.quantity = o2.remaining
    order.participation_days_used = o2.days_used
    o3 = book.fill(order=order, day=D3, day_volume=100000, day_open=None,
                   lot=100, fill_fn=_FillLog(), bar_time=datetime(2026, 7, 31))
    assert o3.status == "expired"
    assert (o3.filled_qty, o3.remaining, o3.days_used) == (1000, 0, 2)
    assert book.reserved_cash() == Decimal("0")
    res = book.result()
    assert (res["expired_signals"], res["fill_days"]) == (1, 2)
    assert res["participation_max_days"] == 2


def test_defaults_consistent_across_layers():
    """v3 默认值四处一致：模型、服务层常量、内存组合、ORM 列。"""
    from core.engine import participation as P
    from core.models.portfolio_strategy import PortfolioStrategy as PS
    from core.services import backtest_service as S

    port, _ctx = _make_portfolio()
    assert float(P.DEFAULT_BAR_SHARE) == 0.004
    assert S.PARTICIPATION_DEFAULT_BAR_SHARE == 0.004
    assert float(port.participation_bar_share) == 0.004
    assert float(str(PS.__table__.c.participation_bar_share.server_default.arg)) == 0.004

    assert float(P.DEFAULT_BAR_VOLUME_FACTOR) == 1.0
    assert S.PARTICIPATION_DEFAULT_BAR_VOLUME_FACTOR == 1.0
    assert float(port.participation_bar_volume_factor) == 1.0
    assert float(str(
        PS.__table__.c.participation_bar_volume_factor.server_default.arg)) == 1.0

    assert P.DEFAULT_MAX_DAYS == 2
    assert S.PARTICIPATION_DEFAULT_MAX_DAYS == 2
    assert port.participation_max_days == 2
    assert int(str(PS.__table__.c.participation_max_days.server_default.arg)) == 2


# --------------------------------------------------------------------------
# 9. 成本口径审计：多切片 / 跨日成交下的 avg_cost
# --------------------------------------------------------------------------

def _bar(day, open_, close, volume):
    """一根日线 OHLC（high/low 取 open/close 包络，避免越板诊断噪声）。"""
    return (datetime(day.year, day.month, day.day), open_,
            max(open_, close), min(open_, close), close, volume)


def _klines_multi(rows_by_code):
    out = {}
    for code, rows in rows_by_code.items():
        out[code] = {"1d": pl.DataFrame({
            "datetime": [r[0] for r in rows],
            "Open": [r[1] for r in rows],
            "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows],
            "Close": [r[4] for r in rows],
            "Volume": [r[5] for r in rows],
        })}
    return out


def test_cost_is_share_weighted_across_three_days_five_slices(tmp_path):
    """一个信号 3 天 5 片成交：avg_cost == (Σ成交额 + Σ买入费用) / Σ股数。

    审计结论（2026-12-24）：成本路径为
    ``ParticipationBook.fill → fill_fn → ExecutionEngine.execute →
    Position.apply_trade → Position.buy``（position.py: avg_cost = 累计成本/累计股数），
    切片共用同一个 ``ctx.positions[code]``，既不是「每片当新仓」，也不是「最后一片
    覆盖成本」。本用例把该结论钉在跨日多切片上：

    夹具：每日 2 根 5m（各 100 股）→ 物理上限 k=1.0 使每片 = 100 股：
    周二 2 片 @10.0、周三 2 片 @10.5、周四 1 片 @11.0，共 500 股（订单量
    0.1 × 0.6 × 100000 / 10.2 = 500 股）。
    """
    mon, tue, wed, thu = D1, D2, D3, D4
    rows_by_code = {
        CODE: [
            _bar(mon, Decimal("10.2"), Decimal("10.2"), 20000),
            _bar(tue, Decimal("10.2"), Decimal("10.1"), 20000),
            _bar(wed, Decimal("10.1"), Decimal("10.5"), 20000),
            _bar(thu, Decimal("10.5"), Decimal("11.0"), 20000),
        ],
    }
    write_minute_file(tmp_path, CODE,
                      five_min_rows(tue, price=10.0, volume=100, bars=2)
                      + five_min_rows(wed, price=10.5, volume=100, bars=2)
                      + five_min_rows(thu, price=11.0, volume=100, bars=2),
                      "lc5")

    port, ctx = _make_portfolio(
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
        signal_cache=_signals([mon, tue, wed, thu]),
        run_options={"minute_root": str(tmp_path)})

    buys = [t for t in res["trades"] if t.trade_type.value == "BUY"]
    assert len(buys) == 5
    assert sorted({t.trade_time.date() for t in buys}) == [tue, wed, thu]
    assert sum(t.quantity for t in buys) == 500
    assert len({t.price for t in buys}) == 3      # 三档价格：成本必须是加权结果

    gross = sum(t.amount for t in buys)
    fees = sum(t.commission + t.stamp_duty + t.transfer_fee for t in buys)
    expected = (gross + fees) / Decimal(sum(t.quantity for t in buys))
    pos = ctx.positions[CODE]
    assert pos.quantity == 500
    # 费用口径沿用现有约定（买入佣金/过户费摊入成本，见 Position.buy）
    assert abs(pos.avg_cost - expected) < Decimal("0.000001")
    # 任一片价格都不得单独覆盖成本（不是最后一片，也不是第一片）
    assert pos.avg_cost != buys[-1].price
    assert pos.avg_cost != buys[0].price
    assert min(t.price for t in buys) < pos.avg_cost < max(t.price for t in buys)
    # 成交时点 = 实际成交日：周二买的当日不可卖（T+1），周三/周四按日累加
    assert pos.available_shares_on(tue) == 0
    assert pos.available_shares_on(wed) == 200
    assert pos.available_shares_on(thu) == 400


# --------------------------------------------------------------------------
# 10. 分钟脏根过滤（参考价低于合理下限整根跳过）
# --------------------------------------------------------------------------

def _rows_with_bad_bar(day, *, bad_price=0.002, bad_volume=66400):
    """正常 48 根 @10.00，把第一根替换成 0.002 元的脏根（模拟 .lc5 尾部残留）。"""
    rows = five_min_rows(day)
    rows[0] = (day, rows[0][1], bad_price, bad_price, bad_price, bad_price,
               bad_price * bad_volume, bad_volume)
    return rows


def test_dirty_minute_bar_is_skipped_and_counted_once_per_order_day(tmp_path):
    """脏根（参考价 0.002）整根跳过：成交只用正常 bar，统计按订单·日计一次。

    阈值 = max(前收 10.00 × 0.5, 0.01) = 5.00；0.002 元的根被剔除，
    剩下的正常根各成交 100 股（bar_share=0.10 → 单 bar 上限 100，日额度 1000）。
    """
    write_minute_file(tmp_path, CODE, _rows_with_bad_bar(D2), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    log = _FillLog()

    out = book.fill(order=_order(5000), day=D2, day_volume=200_000,
                    day_open=Decimal("10"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30), prev_close=Decimal("10"))

    assert len(log.calls) == 10                       # 日额度 1000 / 单 bar 100
    assert all(price == Decimal("10.0") for _, price, _ in log.calls)
    assert all(vol != 66400 for _, _, vol in log.calls)   # 脏根的量未参与
    assert (out.status, out.filled_qty, out.remaining) == ("deferred", 1000, 4000)

    assert book.reader.last_rejected_bars == 1
    assert book.reader.rejected_bars == 1
    res = book.result()
    assert res["minute_slice_rejected_days"] == 1     # 订单·日计一次，不逐根刷
    assert res["minute_slice_rejected_bars"] == 1
    assert res["minute_slice_rejected_all_days"] == 0
    gates = [e.gate for e in rec.drain()]
    assert gates.count("minute_slice_rejected") == 1


def test_all_dirty_minute_bars_defer_without_fill(tmp_path):
    """极端情形：当日有量的 bar 全是脏根 → 当日不成交、不退化为开盘价、正常顺延。"""
    write_minute_file(tmp_path, CODE, [
        (D2, 9 * 60 + 35 + 5 * i, 0.002, 0.002, 0.002, 0.002,
         0.002 * 66400, 66400) for i in range(48)], "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    log = _FillLog()

    out = book.fill(order=_order(5000), day=D2, day_volume=200_000,
                    day_open=Decimal("10"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30), prev_close=Decimal("10"))

    assert log.calls == []                            # 一枪未发
    assert (out.status, out.filled_qty, out.remaining, out.days_used) == (
        "deferred", 0, 5000, 1)                       # 正常顺延：消耗一天
    assert book.reserved_cash() > 0                   # 买入残量仍占现金
    res = book.result()
    assert res["minute_slice_rejected_all_days"] == 1
    assert res["suspended_days"] == 0                 # 不当停牌
    assert res["no_data_days"] == 0 and res["fallback_days"] == 0
    assert [e.gate for e in rec.drain()].count("minute_slice_rejected") == 1


def test_sell_side_uses_the_same_dirty_bar_filter(tmp_path):
    """卖出与买入同一条路径（ParticipationBook.fill → reader.slices_for）。"""
    write_minute_file(tmp_path, CODE, _rows_with_bad_bar(D2), "lc5")
    book = _book(tmp_path)
    log = _FillLog()

    out = book.fill(order=_order(2500), day=D2, day_volume=100_000,
                    day_open=Decimal("10"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30), side="SELL",
                    prev_close=Decimal("10"))

    assert out.status == "deferred" and out.filled_qty == 1000   # 日额度 1000
    assert all(price == Decimal("10.0") for _, price, _ in log.calls)
    assert len(log.calls) == 10
    assert book.reader.rejected_bars == 1
    assert book.result()["minute_slice_rejected_days"] == 1


# --------------------------------------------------------------------------
# 11. 分钟脏根**上侧**上限（前收 × (1 + 板块涨跌停幅度) + 容差）
# --------------------------------------------------------------------------

def _rows_with_high_bar(day, *, high_price=13.0, volume=200):
    """正常 48 根 @10.00，把第一根换成价格离谱的小额根（模拟北交所残留/错价）。"""
    rows = five_min_rows(day)
    rows[0] = (day, rows[0][1], high_price, high_price, high_price, high_price,
               high_price * volume, volume)
    return rows


def test_bar_above_upper_limit_is_rejected(tmp_path):
    """上侧越界（主板前收 10 → 上限 11 + 容差）的小额根整根丢弃，不参与成交。

    改前只有下侧 ``前收 × 0.5`` 判据，13.00 元这根（偏离前收 30%）会被当成
    正常成交价采用；改后按板块涨跌停判上侧，整根剔除并计入既有 rejected 计数。
    """
    write_minute_file(tmp_path, CODE, _rows_with_high_bar(D2), "lc5")
    rec = DecisionRecorder()
    book = _book(tmp_path, recorder=rec)
    log = _FillLog()

    out = book.fill(order=_order(5000), day=D2, day_volume=200_000,
                    day_open=Decimal("10"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30), prev_close=Decimal("10"))

    assert all(price == Decimal("10.0") for _, price, _ in log.calls)
    assert all(vol != 200 for _, _, vol in log.calls)      # 越界根的量未参与
    assert len(log.calls) == 10                            # 日额度 1000 / 单 bar 100
    assert book.reader.last_rejected_bars == 1
    assert book.reader.last_rejected_above == 1
    res = book.result()
    assert res["minute_slice_rejected_days"] == 1
    assert res["minute_slice_rejected_bars"] == 1
    events = [e for e in rec.drain() if e.gate == "minute_slice_rejected"]
    assert len(events) == 1 and "高于合理上限" in events[0].message


def test_bar_at_limit_up_is_not_rejected(tmp_path):
    """正常涨跌停内不得误杀：主板一字涨停（前收 10 → 11.00）仍照常成交。"""
    write_minute_file(tmp_path, CODE, five_min_rows(D2, price=11.0), "lc5")
    book = _book(tmp_path)
    log = _FillLog()

    out = book.fill(order=_order(5000), day=D2, day_volume=200_000,
                    day_open=Decimal("11"), lot=100, fill_fn=log,
                    bar_time=datetime(2026, 7, 30), prev_close=Decimal("10"))

    assert book.reader.last_rejected_bars == 0
    assert book.reader.last_rejected_above == 0
    assert out.filled_qty == 1000
    assert all(price == Decimal("11.0") for _, price, _ in log.calls)


def test_bse_upper_limit_follows_board_ratio(tmp_path):
    """北交所按 30% 判（前收 10 → 上限 13.00 + 容差）：13.00 保留、15.00 丢弃。"""
    code = "830799.BJ"
    rows = five_min_rows(D2, price=13.0)
    rows[0] = (D2, rows[0][1], 15.0, 15.0, 15.0, 15.0, 15.0 * 200, 200)
    write_minute_file(tmp_path, code, rows, "lc5")
    book = _book(tmp_path, ref={(code, D2): 10000})
    log = _FillLog()

    order = _order(5000)
    order.stock_code = code
    book.fill(order=order, day=D2, day_volume=200_000,
              day_open=Decimal("13"), lot=100, fill_fn=log,
              bar_time=datetime(2026, 7, 30), prev_close=Decimal("10"))

    assert book.reader.last_rejected_bars == 1
    assert book.reader.last_rejected_above == 1
    assert log.calls and all(price == Decimal("13.0") for _, price, _ in log.calls)


def test_upper_limit_skipped_without_prev_close(tmp_path):
    """无前收（新股/区间首日）→ 不做上侧过滤（fail-open，只保留下侧兜底）。"""
    write_minute_file(tmp_path, CODE, _rows_with_high_bar(D2), "lc5")
    book = _book(tmp_path)
    log = _FillLog()

    book.fill(order=_order(5000), day=D2, day_volume=200_000,
              day_open=Decimal("10"), lot=100, fill_fn=log,
              bar_time=datetime(2026, 7, 30))

    assert book.reader.last_rejected_bars == 0
    assert book.reader.last_rejected_above == 0


# --------------------------------------------------------------------------
# 11. 成交天数口径（2026-12-25）：按交易日去重，不按 fill() 调用次数
# --------------------------------------------------------------------------

def test_same_day_multi_fill_counts_one_day_for_minute_strategy(tmp_path):
    """5m 策略同一交易日多次成交只计 1 天（成交天数/平均成交天数同口径）。

    背景：此前 ``fill_days`` 每调用一次 fill() 就 +1，分钟周期下同一交易日会被
    多根 bar 反复驱动（残量回队后逐 bar 重试），「成交天数」被当成 bar 数放大，
    「平均成交天数」随之虚高。现改为按交易日去重，与 ``days_used``（顺延天数
    一天只扣一天）同口径。

    夹具：同日 48 根 5m、前 5 日均量 10000 → 当日额度 1000 股；同一信号（同策略
    + 同代码 + 同首日 + 同方向）分两笔单在**同一交易日**各成交 500 股。
    """
    write_minute_file(tmp_path, CODE, five_min_rows(D2), "lc5")
    book = _book(tmp_path, ref={(CODE, D2): 10000})
    log = _FillLog()

    first = _order(500)
    first.participation_first_day = D2
    out1 = book.fill(order=first, day=D2, day_volume=48000, day_open=None,
                     lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30, 9, 40))
    assert out1.filled_qty == 500

    second = _order(500)
    second.participation_first_day = D2
    out2 = book.fill(order=second, day=D2, day_volume=48000, day_open=None,
                     lot=100, fill_fn=log, bar_time=datetime(2026, 7, 30, 9, 45))
    assert out2.filled_qty == 500

    res = book.result()
    assert res["filled_qty"] == 1000
    assert res["fill_trades"] >= 2
    # 同一天成交两次 → 成交天数仍是 1、平均成交天数 1.0（旧口径会是 2）
    assert res["fill_days"] == 1
    assert res["avg_fill_days"] == 1.0

