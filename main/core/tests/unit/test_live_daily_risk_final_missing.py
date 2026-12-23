"""日线风控「只有 preliminary、没有 final」的显式告警（问题 K，2026-12-23）。

2026-12-15 库里只有 15:05 预判、没有 16:00 终审：终审轮没跑成（引擎 16:00 前退出 /
日线数据没到位），当天不卖 → 卖出回款链断裂，工作台却完全静默。

本文件锁定：
- 启动体检对上一交易日「有预判无终审」给一次可见告警（WARNING + 决策事件 +
  risk 事件落库），按 (session, 交易日) 去重；
- 全部有终审时不告警；
- 风控单撞放行闸时 risk 流同样可见；
- **不改变**「无 final 不执行卖出」的安全语义（仍返回 block）。
"""
from datetime import date, datetime
from decimal import Decimal

from core.engine.event import OrderEvent
from core.models import LiveDailyRiskJudgement, LiveDecisionEvent
from core.tests.unit.test_live_engine import (
    _db_factory,
    _make_dispatcher,
    _make_engine,
    _portfolio_single,
    _Recorder,
)
from tq_iquant_shared.constants import SignalType, TradeType

STOCK = "600000.SH"
DAY = date(2026, 8, 25)


def _judgement(db, *, phase, triggered=True, code=STOCK, condition="stop_loss"):
    db.add(LiveDailyRiskJudgement(
        live_session_id=1, portfolio_id=1, strategy_id=1, stock_code=code,
        trade_date=DAY, phase=phase, triggered=triggered,
        condition=condition, close_price=Decimal("9.0"),
        threshold=Decimal("-0.05"),
    ))
    db.commit()


def _engine(factory, port):
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    return _make_engine(disp, factory, port)


def test_missing_final_is_alerted_once():
    """有预判无终审 → 一次可见告警（决策事件落库），重复调用不重复刷。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    engine = _engine(factory, port)
    engine._alert_message_safe = lambda _m: None
    db = factory()
    _judgement(db, phase="preliminary")

    n = engine._warn_missing_daily_risk_final(db, DAY)
    again = engine._warn_missing_daily_risk_final(db, DAY)

    assert n == 1 and again == 0
    events = db.query(LiveDecisionEvent).filter_by(
        gate="daily_risk_final", action="missing_final").all()
    assert events and "16:00 终审" in (events[0].message or "")
    risk = db.query(LiveDecisionEvent).filter_by(
        gate="daily_risk_final", layer="risk").all()
    assert risk and "回款链" in (risk[0].message or "")
    db.close()


def test_no_alert_when_final_present():
    """预判与终审都有 → 不告警。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    engine = _engine(factory, port)
    db = factory()
    _judgement(db, phase="preliminary")
    _judgement(db, phase="final")

    assert engine._warn_missing_daily_risk_final(db, DAY) == 0
    assert db.query(LiveDecisionEvent).filter_by(gate="daily_risk_final").all() == []
    db.close()


def test_no_alert_when_only_final():
    """无预判（只跑过终审）→ 不算缺失。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    engine = _engine(factory, port)
    db = factory()
    _judgement(db, phase="final")

    assert engine._warn_missing_daily_risk_final(db, DAY) == 0
    db.close()


def test_gate_still_blocks_and_emits_risk_event():
    """风控单撞闸：仍 block（安全语义不变），risk 流同样可见。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single(period="1d")
    engine = _engine(factory, port)
    engine._notify_unadjudicated = lambda *_a, **_k: None
    db = factory()
    _judgement(db, phase="preliminary")

    order = OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=STOCK,
        trade_type=TradeType.SELL, signal_type=SignalType.STOP_LOSS,
        quantity=100, price=Decimal("9.0"),
        bar_time=datetime(2026, 8, 26, 9, 31), signal_bar_date=DAY,
        signal_name="day_risk",
    )
    verdict = engine._daily_risk_release_gate(order)

    assert verdict == "block"
    risk = db.query(LiveDecisionEvent).filter_by(
        gate="daily_risk_final", layer="risk", action="unadjudicated").all()
    assert risk and "不执行卖出" in (risk[0].message or "")
    unadj = db.query(LiveDecisionEvent).filter_by(
        gate="daily_risk_final", action="unadjudicated").all()
    assert unadj
    db.close()
