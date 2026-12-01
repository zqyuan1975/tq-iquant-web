"""放行价涨跌停硬闸（2026-12-01，002011/601100/002130/002422/300019 事故）。

覆盖用户口径：
- 放行前按**当日**涨跌停重算，把价夹进区间（买 ≤ 涨停−2 跳 / 卖 ≥ 跌停+2 跳）；
- 区间主路径用行情直给的涨停价/跌停价（source=quote），缺失才用配置兜底幅度
  （source=fallback_config，事件里标注「使用了兜底幅度」）；
- 区间不可得（缺当日参考价/涨跌停价）→ 不报单、落 price_unavailable 事件并回队；
- 非放行类订单不受此闸影响（行为与旧版一致）。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.orm import Session

import core.engine.live_engine as le
from core.engine.event import OrderEvent
from core.models import LiveOrder
from tq_iquant_shared.constants import SignalType, TradeType

from core.tests.unit.test_live_submit_error_rollback import (
    _BT,
    _StubDispatcher,
    _db_factory,
    _engine,
    _portfolio,
)


class _LimitDispatcher(_StubDispatcher):
    """在最小 dispatcher 上增加当日涨跌停取价（TDX 同款接口）。"""

    def __init__(self, info=None, **kw):
        super().__init__(**kw)
        self._limit_info = info
        self.limit_calls = 0

    def price_limit_info(self, code):
        self.limit_calls += 1
        return self._limit_info


def _release_order(price="15.21", trade_type=TradeType.BUY):
    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code="300019.SZ",
        trade_type=trade_type, signal_type=SignalType.OPEN,
        quantity=100, price=Decimal(price), bar_time=_BT,
        signal_name="open_sig",
    )
    # 放行/顺延/补报类订单：提交前必须过当日涨跌停硬闸
    order._release_priced = True
    return order


def _capture_events(engine):
    recs, risks = [], []
    orig_record = engine._recorder.record

    def _record(**kwargs):
        recs.append((kwargs.get("gate"), kwargs.get("action"),
                     kwargs.get("message") or ""))
        return orig_record(**kwargs)

    def _risk(payload, persist=False):
        risks.append(payload)

    engine._recorder.record = _record
    engine._emit_risk_safe = _risk
    return recs, risks


def test_release_price_clamped_when_gap_over_limit_up():
    """次日跳空导致放行价越界 → 夹回「涨停−2 跳」再报出（15.21 → 15.08）。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _LimitDispatcher(info={
        "prev_close": Decimal("12.58"), "limit_up": Decimal("15.10"),
        "limit_down": Decimal("10.06"), "source": "quote",
        "hq_date": "20261201", "rule": None})
    engine = _engine(factory, port, disp)
    recs, _risks = _capture_events(engine)
    db = factory()
    order = _release_order()

    engine._submit_one_order(db, port, order, "1m")

    assert disp.placed, "夹价后必须照常报出"
    assert disp.placed[0].price == Decimal("15.08")
    assert any(a == "clamp" and "15.210 → 15.080" in m and "source=quote" in m
               for _g, a, m in recs)
    db.close()


def test_release_price_raised_when_sell_below_limit_down():
    """卖方向镜像：价低于跌停 → 抬到「跌停+2 跳」，不得低于跌停。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _LimitDispatcher(info={
        "prev_close": Decimal("12.58"), "limit_up": Decimal("15.10"),
        "limit_down": Decimal("10.06"), "source": "quote",
        "hq_date": "20261201", "rule": None})
    engine = _engine(factory, port, disp)
    db = factory()
    order = _release_order(price="9.90", trade_type=TradeType.SELL)

    assert engine._release_price_guard(order) is None
    assert order.price == Decimal("10.08")
    db.close()


def test_release_price_unavailable_does_not_submit():
    """区间不可得（缺当日参考价/涨跌停价）→ 不报单、落 price_unavailable、回队。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _LimitDispatcher(info=None)
    engine = _engine(factory, port, disp)
    recs, risks = _capture_events(engine)
    db = factory()
    order = _release_order()

    engine._submit_one_order(db, port, order, "1m")

    assert disp.placed == [], "算不出区间绝不拿旧价硬报"
    assert order._price_unavailable is True
    assert any(r.get("rule") == "price_unavailable" for r in risks)
    db.expire_all()
    rows = db.query(LiveOrder).all()
    assert len(rows) == 1
    assert rows[0].status == "deferred"          # 回队等下一窗口，不判终态
    assert "deferred_retry:n=1" in (rows[0].error_message or "")
    assert any(g == "price_gate" and a == "requeue" for g, a, _m in recs)
    db.close()


def test_release_fallback_config_event_marks_source():
    """行情缺涨跌停价 → 配置兜底幅度，事件必须标注「使用了兜底幅度」。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    rule = SimpleNamespace(label="board=main ratio=0.10 source=board_default "
                                  "confidence=high")
    disp = _LimitDispatcher(info={
        "prev_close": Decimal("10.00"), "limit_up": Decimal("11.00"),
        "limit_down": Decimal("9.00"), "source": "fallback_config",
        "hq_date": None, "rule": rule})
    engine = _engine(factory, port, disp)
    recs, _risks = _capture_events(engine)
    db = factory()
    order = _release_order(price="10.50")

    engine._submit_one_order(db, port, order, "1m")

    assert disp.placed and disp.placed[0].price == Decimal("10.50")
    assert any(a == "fallback" and "使用了兜底幅度" in m for _g, a, m in recs)
    assert any("board=main ratio=0.10" in m for _g, a, m in recs if a == "fallback")
    db.close()


def test_normal_order_not_blocked_by_release_guard():
    """非放行类订单（无放行/顺延/补报标记）不受该闸影响。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _LimitDispatcher(info=None)
    engine = _engine(factory, port, disp)
    db = factory()
    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code="300019.SZ",
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        quantity=100, price=Decimal("10.00"), bar_time=_BT,
        signal_name="open_sig",
    )

    engine._submit_one_order(db, port, order, "1m")

    assert disp.placed and disp.placed[0].price == Decimal("10.00")
    assert disp.limit_calls == 0
    assert isinstance(db, Session)
    db.close()


# ---------------- 连续竞价价格笼子（2026-12-01）----------------

_AUCTION = datetime(2026, 12, 1, 9, 20)
_CONTINUOUS = datetime(2026, 12, 1, 10, 0)


class _CageDispatcher(_LimitDispatcher):
    """在涨跌停取价之上增加价格笼子口径（TDX 同款接口）。"""

    def __init__(self, info=None, cage=None, **kw):
        super().__init__(info=info, **kw)
        self._cage = cage
        self.cage_calls = 0

    def price_cage_info(self, code, direction="buy"):
        self.cage_calls += 1
        return self._cage


def _quote_band(up="12.96", down="10.60"):
    return {"prev_close": Decimal("11.78"), "limit_up": Decimal(up),
            "limit_down": Decimal(down), "source": "quote",
            "hq_date": "20261201", "rule": None}


def _cage(base="11.56", ratio="0.02", kind="ask1"):
    return {"supported": True, "base": (Decimal(base) if base else None),
            "base_kind": kind, "ratio": Decimal(ratio), "board": "main",
            "reason": "" if base else "基准价缺失（对手一档与最新价均为空）"}


def _run(monkeypatch, info, cage, now, order):
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _CageDispatcher(info=info, cage=cage)
    engine = _engine(factory, port, disp)
    recs, risks = _capture_events(engine)
    monkeypatch.setattr(le, "now_shanghai", lambda: now)
    db = factory()
    engine._submit_one_order(db, port, order, "1m")
    db.expire_all()
    return disp, engine, recs, risks, db


def test_auction_keeps_limit_up_price_without_cage(monkeypatch):
    """集合竞价（09:15–09:25）不套笼子：贴涨停价照旧报出。"""
    order = _release_order(price="12.86")
    disp, _engine_, _recs, _risks, db = _run(
        monkeypatch, _quote_band(), _cage(), _AUCTION, order)
    assert disp.cage_calls == 0
    assert disp.placed and disp.placed[0].price == Decimal("12.86")
    db.close()


def test_continuous_buy_clamped_to_cage_102pct(monkeypatch):
    """连续竞价买入 12.86 > 卖一11.56×102%=11.79 → 夹到 11.79 再报。"""
    order = _release_order(price="12.86")
    disp, _engine_, recs, _risks, db = _run(
        monkeypatch, _quote_band(), _cage(), _CONTINUOUS, order)
    assert disp.placed and disp.placed[0].price == Decimal("11.79")
    assert any(a == "clamp_cage" and "卖一 11.56" in m and "2.00%" in m
               and "12.860 → 最终 11.790" in m for _g, a, m in recs)
    db.close()


def test_continuous_sell_clamped_to_cage_98pct(monkeypatch):
    """连续竞价卖出 9.70 < 买一10.00×98%=9.80 → 抬到 9.80 再报。"""
    factory, _ = _db_factory()
    port, _ctx = _portfolio()
    disp = _CageDispatcher(info=_quote_band(down="9.00"),
                           cage=_cage(base="10.00", kind="bid1"))
    engine = _engine(factory, port, disp)
    monkeypatch.setattr(le, "now_shanghai", lambda: _CONTINUOUS)
    order = _release_order(price="9.70", trade_type=TradeType.SELL)

    assert engine._release_price_guard(order) is None
    assert order.price == Decimal("9.80")


def test_cage_base_missing_does_not_submit(monkeypatch):
    """笼子基准价缺失 → 不报单，落 cage_unavailable 并回队。"""
    order = _release_order(price="12.86")
    disp, _engine_, _recs, risks, db = _run(
        monkeypatch, _quote_band(),
        _cage(base=None, ratio="0.02"), _CONTINUOUS, order)
    assert disp.placed == []
    assert order._price_unavailable is True
    assert any(r.get("rule") == "cage_unavailable" for r in risks)
    rows = db.query(LiveOrder).all()
    assert len(rows) == 1 and rows[0].status == "deferred"
    db.close()


def test_limit_then_cage_priority(monkeypatch):
    """两闸同时命中：先涨停夹到 15.08，再被笼子夹到 12.24（最终同时满足两者）。"""
    order = _release_order(price="15.21")
    disp, _engine_, recs, risks, db = _run(
        monkeypatch, _quote_band(up="15.10", down="10.06"),
        _cage(base="12.00"), _CONTINUOUS, order)
    assert disp.placed and disp.placed[0].price == Decimal("12.24")
    actions = [a for _g, a, _m in recs]
    assert "clamp" in actions and "clamp_cage" in actions
    assert any("【涨跌停】" in m for _g, a, m in recs if a == "clamp")
    assert any("【价格笼子】" in m for _g, a, m in recs if a == "clamp_cage")
    db.close()


def test_cage_unsupported_board_skips(monkeypatch):
    """板块未配置笼子幅度（ETF 等）→ 不套笼子，保持旧行为。"""
    order = _release_order(price="12.86")
    cage = {"supported": False, "base": None, "base_kind": "", "ratio": None,
            "board": "fund", "reason": "board=fund 未配置价格笼子幅度"}
    disp, _engine_, _recs, _risks, db = _run(
        monkeypatch, _quote_band(), cage, _CONTINUOUS, order)
    assert disp.placed and disp.placed[0].price == Decimal("12.86")
    db.close()
