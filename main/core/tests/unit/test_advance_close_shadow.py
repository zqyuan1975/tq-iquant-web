"""14:50 提前轮「影子对照」记录 live_advance_close_pairs（2026-12-25）。

不变量：
1. 一日三条信号（未翻转 / 翻转 / 执行价缺失）各写一行，字段取值正确；
2. 次一交易日 15:05 之后回填 next_open，并按方向折算机会成本；
3. 开关 ``live.advance_close_shadow_record=false`` 时不写任何行；
4. 写入异常只 WARNING，不影响 15:05 交易主流程（仍标记当日完成）；
5. 只读聚合（当日/按日）与手工计算一致。
"""
from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.engine.live.daily_closer import DailyCloser
from core.engine.live.timing import today_shanghai
from core.models import LiveAdvanceClosePair, LiveDecisionEvent, LiveOrder, LiveSignal
from core.tests.unit.test_live_engine import _db_factory

_TODAY = today_shanghai()
_DAILY_TIME = datetime.combine(_TODAY, time(15, 0))
_NOW = datetime.combine(_TODAY, time(15, 6))


def _next_weekday(d):
    """次一交易日口径与生产 ``_next_trading_day`` 一致（日历离线 fail-open 跳周末）。"""
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


_NEXT = _next_weekday(_TODAY)


class _Cal:
    def is_trading_day(self, d):  # noqa: ARG002
        return True

    def is_half_day(self, d):  # noqa: ARG002
        return False

    def is_last_trading_day_of_week(self, d):  # noqa: ARG002
        return False

    def is_last_trading_day_of_month(self, d):  # noqa: ARG002
        return False


class _Disp:
    """1d 快照：最后一根 stime == 今日（完成性校验通过）。"""

    def __init__(self):
        self.bars = [{
            "stime": _TODAY.strftime("%Y%m%d"), "open": "9.0", "high": "9.3",
            "low": "8.9", "close": "9.1", "volume": "100000",
        }]

    def query_quote(self, code, period="1d", count=250):  # noqa: ARG002
        return self.bars


class _MD:
    _strategy_periods = {"1d"}
    _period_count = {"1d": 10}
    _formula_count = 10
    _bar_poller = SimpleNamespace(stock_codes=["600000.SH", "600001.SH", "600002.SH"])

    def _sort_and_cap(self, bars, count):  # noqa: ARG002
        return bars

    def startup_periods_missing(self, daily_time):  # noqa: ARG002
        return False

    def inject_startup_periods(self, daily_time, **kwargs):  # noqa: ARG002
        return 0


def _closer(factory, *, advance_done=False):
    ctx = SimpleNamespace(
        session_id=1, portfolios=[], db_session_factory=factory,
        clock=lambda: _NOW, dispatcher=_Disp(), code_period_count={},
    )
    closer = DailyCloser(
        ctx=ctx, market_data=_MD(), breaker=None, orders=None,
        on_bar=lambda *a, **k: None,
        calendar_provider=lambda: _Cal(),
        emit=lambda *a, **k: None,
        set_bridge_offline=lambda: None,
        advance_close_enabled=True,
    )
    if advance_done:
        closer.last_advance_close_date = _TODAY
        closer._advance_done_loaded = True
    return closer


def _judgement(factory, code, *, strategy_id=1,
               message="judge=9.3500 at 14:50 judge_src=store_1m lag=1 signal=OPEN/open_sig "
                       "exec=9.3600 exec_src=store_1m final_close=None reversed=None",
               judge_price="9.3500"):
    db = factory()
    db.add(LiveDecisionEvent(
        live_session_id=1, gate="advance_close_judgement", layer="signal",
        action="judge", portfolio_id=1, strategy_id=strategy_id,
        stock_code=code, bar_time=_DAILY_TIME, param_name="advance_close",
        param_value=Decimal(judge_price), message=message))
    db.commit()
    db.close()


def _order_trace(factory, code, oid, *, judge="9.35", out="9.36", signal="OPEN/open_sig"):
    db = factory()
    db.add(LiveDecisionEvent(
        live_session_id=1, gate="advance_close_order", layer="live_gate",
        action="submit", portfolio_id=1, strategy_id=1, stock_code=code,
        bar_time=_DAILY_TIME, param_name="advance_close",
        param_value=Decimal(judge), actual_value=Decimal(out) if out else None,
        message=("order_id=%s qty=1000 judge=%s exec=%s signal=%s 提前轮委托"
                 % (oid, judge, out, signal))))
    db.commit()
    db.close()


def _recheck(factory, code, *, final_close="9.20", reversed_flag="True",
             disposition="close_next_open"):
    db = factory()
    db.add(LiveDecisionEvent(
        live_session_id=1, gate="advance_close_recheck", layer="signal",
        action="recheck", portfolio_id=1, strategy_id=1, stock_code=code,
        bar_time=_DAILY_TIME, param_name="advance_close",
        actual_value=Decimal(final_close) if final_close else None,
        message=("judge=9.35 judge_src=store_1m fill=9.36 final_close=%s judged=a "
                 "final=b reversed=%s disposition=%s"
                 % (final_close, reversed_flag, disposition))))
    db.commit()
    db.close()


def _order(factory, code, oid, *, qty=1000, filled=1000, filled_price="9.36"):
    db = factory()
    db.add(LiveOrder(
        id=oid, live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, trade_type="buy", order_type="limit",
        price=Decimal("9.36"), quantity=qty, filled_quantity=filled,
        filled_price=Decimal(filled_price) if filled_price else None,
        status="filled" if filled else "canceled", signal_type="OPEN",
        signal_name="open_sig", bar_time=_DAILY_TIME))
    db.commit()
    db.close()


def _signal(factory, code, *, strategy_id=1, signal_name="open_sig",
            signal_type="OPEN"):
    db = factory()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=strategy_id,
        stock_code=code, period="1d", bar_time=_DAILY_TIME,
        formula_name="f1", signal_name=signal_name, signal_type=signal_type,
        trigger_value=1, price=Decimal("9.35"), execution_mode="auto"))
    db.commit()
    db.close()


def _rows(factory):
    db = factory()
    rows = {r.stock_code: r for r in db.query(LiveAdvanceClosePair).all()}
    db.close()
    return rows


def test_three_signals_written_with_reversal_and_missing_exec():
    """一条未翻转、一条翻转、一条执行价缺失 → 各写一行且字段正确。"""
    factory, _ = _db_factory()
    closer = _closer(factory)
    # A：未翻转、已成交
    _signal(factory, "600000.SH")
    _judgement(factory, "600000.SH")
    _order_trace(factory, "600000.SH", 101)
    _order(factory, "600000.SH", 101)
    _recheck(factory, "600000.SH", reversed_flag="False", disposition="none")
    # B：翻转（close_next_open）
    _signal(factory, "600001.SH", signal_type="CLOSE", signal_name="close_sig")
    _judgement(factory, "600001.SH",
               message="judge=9.5000 at 14:50 judge_src=native_1m lag=2 "
                       "signal=CLOSE/close_sig exec=9.5100 exec_src=bar_1m "
                       "final_close=None reversed=None",
               judge_price="9.5000")
    _order_trace(factory, "600001.SH", 102, judge="9.50", out="9.51")
    _order(factory, "600001.SH", 102, filled=1000, filled_price="9.51")
    _recheck(factory, "600001.SH", final_close="9.30", reversed_flag="True",
             disposition="close_next_open")
    # C：执行价缺失（两处开盘价都取不到 → 当日不下单）
    _judgement(factory, "600002.SH",
               message="judge=8.8800 at 14:50 judge_src=snapshot_synth lag=1 "
                       "signal=OPEN/open_sig exec=None exec_src=none "
                       "final_close=None reversed=None",
               judge_price="8.8800")
    _recheck(factory, "600002.SH", final_close="8.80", reversed_flag="None",
             disposition="none")

    closer._record_advance_shadow_pairs(_TODAY)

    rows = _rows(factory)
    assert set(rows) == {"600000.SH", "600001.SH", "600002.SH"}
    a = rows["600000.SH"]
    assert a.direction == "BUY" and a.signal_name == "open_sig"
    assert float(a.judge_price) == 9.35
    assert a.judge_price_source == "store_1m"
    assert float(a.exec_price) == 9.36
    assert a.exec_filled_qty == 1000
    assert float(a.exec_avg_price) == 9.36
    assert float(a.final_close) == 9.20
    assert a.reversed is False
    assert a.disposition == "none"
    assert a.next_trade_date == _NEXT
    assert a.next_open is None and a.opportunity_cost is None
    assert a.judge_time is not None
    b = rows["600001.SH"]
    assert b.direction == "SELL" and b.signal_name == "close_sig"
    assert b.judge_price_source == "native_1m"
    assert b.reversed is True and b.disposition == "close_next_open"
    c = rows["600002.SH"]
    assert c.exec_price is None and c.exec_filled_qty is None
    assert c.judge_price_source == "snapshot_synth"
    assert c.reversed is None  # 复核不可用 → 未知，绝不当「未反转」

    # 同日幂等：再跑一次不新增行
    closer._record_advance_shadow_pairs(_TODAY)
    db = factory()
    assert db.query(LiveAdvanceClosePair).count() == 3
    db.close()


def test_next_open_backfill_computes_opportunity_cost():
    """次一交易日 15:05 之后回填 next_open，并按方向折算机会成本。"""
    factory, _ = _db_factory()
    closer = _closer(factory)
    _signal(factory, "600000.SH")
    _judgement(factory, "600000.SH")
    _order_trace(factory, "600000.SH", 101)
    _order(factory, "600000.SH", 101)  # 成交均价 9.36
    _recheck(factory, "600000.SH", reversed_flag="False", disposition="none")
    _signal(factory, "600001.SH", signal_type="CLOSE", signal_name="close_sig")
    _judgement(factory, "600001.SH", judge_price="9.5000")
    _order_trace(factory, "600001.SH", 102, judge="9.50", out="9.51")
    _order(factory, "600001.SH", 102, filled_price="9.51")
    closer._record_advance_shadow_pairs(_TODAY)

    bars = {
        "600000.SH": [{"stime": _NEXT.strftime("%Y%m%d"), "open": "9.10",
                       "high": "9.2", "low": "9.0", "close": "9.1",
                       "volume": "1"}],
        "600001.SH": [{"stime": _NEXT.strftime("%Y%m%d"), "open": "9.60",
                       "high": "9.7", "low": "9.5", "close": "9.6",
                       "volume": "1"}],
    }
    closer._backfill_advance_shadow_next_open(_NEXT, bars)

    rows = _rows(factory)
    # 买：成交 9.36 vs 次日开盘 9.10 → 提前轮多付 0.26（正=更差）
    assert float(rows["600000.SH"].next_open) == 9.10
    assert abs(float(rows["600000.SH"].opportunity_cost) - 0.26) < 1e-9
    # 卖：成交 9.51 vs 次日开盘 9.60 → 提前轮少收 0.09（正=更差）
    assert float(rows["600001.SH"].next_open) == 9.60
    assert abs(float(rows["600001.SH"].opportunity_cost) - 0.09) < 1e-9

    # 再跑一次：不覆盖已回填值（幂等）
    closer._backfill_advance_shadow_next_open(
        _NEXT, {"600000.SH": [{"open": "1.0"}]})
    assert float(_rows(factory)["600000.SH"].next_open) == 9.10


def test_disabled_switch_writes_nothing(monkeypatch):
    """live.advance_close_shadow_record=false → 不写任何行（回填也不写）。"""
    factory, _ = _db_factory()
    closer = _closer(factory)
    _signal(factory, "600000.SH")
    _judgement(factory, "600000.SH")
    _recheck(factory, "600000.SH")

    monkeypatch.setattr(
        "core.engine.live.daily_closer.load_config",
        lambda: {"live": {"advance_close_shadow_record": False}})

    closer._record_advance_shadow_pairs(_TODAY)
    closer._backfill_advance_shadow_next_open(
        _NEXT, {"600000.SH": [{"open": "9.1"}]})

    db = factory()
    assert db.query(LiveAdvanceClosePair).count() == 0
    db.close()


def test_write_failure_does_not_break_daily_round(monkeypatch):
    """影子写入异常只 WARNING：15:05 轮次照常收尾并标记当日完成。"""
    factory, _ = _db_factory()
    closer = _closer(factory)
    _signal(factory, "600000.SH")
    _judgement(factory, "600000.SH")
    _order_trace(factory, "600000.SH", 101)

    def _boom(*a, **k):  # noqa: ARG001
        raise RuntimeError("shadow db down")

    monkeypatch.setattr(DailyCloser, "_shadow_fills", staticmethod(_boom))

    closer.maybe_daily_bars(_NOW)  # 不抛异常

    assert closer._daily_bars_done(_TODAY) is True
    db = factory()
    assert db.query(LiveAdvanceClosePair).count() == 0
    db.close()


def test_aggregate_matches_manual_calculation():
    """只读聚合（当日/按日）与手工计算一致：翻转率、P50/P90/max、机会成本。"""
    from core.services.live_service import advance_close_shadow_report

    factory, _ = _db_factory()
    closer = _closer(factory)
    # 3 只：判定价 9.35/9.50/8.88；收盘 9.20/9.30/8.80
    _signal(factory, "600000.SH")
    _judgement(factory, "600000.SH")
    _order_trace(factory, "600000.SH", 101)
    _order(factory, "600000.SH", 101)  # 成交 9.36 × 1000
    _recheck(factory, "600000.SH", final_close="9.20", reversed_flag="False",
             disposition="none")
    _signal(factory, "600001.SH", signal_type="CLOSE", signal_name="close_sig")
    _judgement(factory, "600001.SH", judge_price="9.5000")
    _order_trace(factory, "600001.SH", 102, judge="9.50", out="9.51")
    _order(factory, "600001.SH", 102, filled_price="9.51")  # 成交 9.51
    _recheck(factory, "600001.SH", final_close="9.30", reversed_flag="True",
             disposition="close_next_open")
    _judgement(factory, "600002.SH", judge_price="8.8800",
               message="judge=8.8800 at 14:50 judge_src=snapshot_synth lag=1 "
                       "signal=OPEN/open_sig exec=None exec_src=none "
                       "final_close=None reversed=None")
    _recheck(factory, "600002.SH", final_close="8.80", reversed_flag="None")
    closer._record_advance_shadow_pairs(_TODAY)
    closer._backfill_advance_shadow_next_open(_NEXT, {
        "600000.SH": [{"open": "9.10"}],
        "600001.SH": [{"open": "9.60"}],
        "600002.SH": [{"open": "8.70"}],
    })

    db = factory()
    out = advance_close_shadow_report(db, 1)
    db.close()

    assert out["enabled"] is True
    assert len(out["days"]) == 1
    day = out["days"][0]
    assert out["today"] == day
    assert day["date"] == _TODAY.isoformat()
    assert day["judged"] == 3
    # 翻转：仅 600001；已知 2 行（600002 的 reversed=None 不计入分母）
    assert day["reversed"] == 1
    assert day["reversed_known"] == 2
    assert day["reversal_rate"] == 0.5
    # |判定价−收盘价|：0.15 / 0.20 / 0.08 → P50=0.15、P90=0.20、max=0.20
    jc = day["judge_vs_close"]
    assert jc["n"] == 3
    assert jc["p50"] == 0.15
    assert jc["p90"] == 0.2
    assert jc["max"] == 0.2
    # 机会成本（不利偏差）：买 9.36−9.10=+0.26；卖 9.60−9.51=+0.09；
    # 600002 无委托（exec_price 缺失）→ 不计入
    oc = day["opportunity_cost"]
    assert oc["n"] == 2
    assert abs(oc["per_share_total"] - 0.35) < 1e-9
    assert abs(oc["amount_total"] - (0.26 * 1000 + 0.09 * 1000)) < 1e-6
    en = day["exec_vs_next_open"]
    assert en["n"] == 2
    assert en["max"] == pytest.approx(0.26, abs=1e-9)
    assert day["exec_missing"] == 1
    assert day["next_open_pending"] == 0
