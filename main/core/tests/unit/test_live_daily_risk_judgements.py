"""风控判定只读视图（`daily_risk_judgements`）的接口与数据口径测试。

覆盖：
- 三态（15:05 预判 / 16:00 终审 / 未触发）；
- 执行结果回填：成交 / 顺延 / 被撤 / 被拒 / 未授权代卖（scope_skip）/ 当日无单；
- 未授权代卖进 warnings（页面预警清单的数据源）；
- 日期区间过滤；
- API 层参数校验（days 越界 / 日期格式 / start>end）。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.api.live import session_daily_risk_judgements
from core.models import (
    Base, LiveSession, LiveDailyRiskJudgement, LiveOrder, LiveDecisionEvent,
)
from core.services import live_service as svc


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _seed_session(db, sid=1):
    db.add(LiveSession(id=sid, name="实盘A", mode="live", status="running",
                       engine="tdx"))
    db.flush()


def _judgement(db, sid=1, day=date(2026, 12, 1), code="002922.SZ",
               phase="final", triggered=True, condition="stop_loss",
               close=Decimal("19.910"), avg=Decimal("22.003"),
               highest=Decimal("22.003"), threshold=Decimal("0.050000")):
    db.add(LiveDailyRiskJudgement(
        live_session_id=sid, portfolio_id=3, strategy_id=3, stock_code=code,
        trade_date=day, phase=phase, triggered=triggered, condition=condition,
        close_price=close, avg_cost=avg, highest_price=highest,
        threshold=threshold))
    db.flush()


def _scope_skip_event(db, sid=1, day=date(2026, 12, 1), code="002922.SZ",
                      message="风控已触发但未代卖：规则=stop_loss"):
    db.add(LiveDecisionEvent(
        live_session_id=sid, gate="sell_scope", layer="signal_gate",
        action="skip", stock_code=code,
        bar_time=datetime.combine(day, datetime.min.time()),
        message=message))
    db.flush()


def _sell_order(db, sid=1, day=date(2026, 12, 1), code="600000.SH",
                status="filled", qty=400, filled=400, price=Decimal("10.000")):
    db.add(LiveOrder(
        live_session_id=sid, portfolio_strategy_id=3, strategy_id=3,
        stock_code=code, trade_type="SELL", order_type="limit",
        price=price, quantity=qty, filled_quantity=filled,
        filled_price=price, status=status, signal_name="trailing_stop",
        bar_time=datetime.combine(day, datetime.min.time())))
    db.flush()


def _item(data, code):
    return next(it for it in data["items"] if it["stock_code"] == code)


def test_judgements_tristate_and_execution_mapping(db_session):
    db = db_session
    _seed_session(db)
    day = date(2026, 12, 1)
    _judgement(db, code="002922.SZ", phase="final", condition="stop_loss")
    _scope_skip_event(db, code="002922.SZ")
    _judgement(db, code="600000.SH", phase="final",
               condition="trailing_stop", close=Decimal("10.000"),
               avg=Decimal("9.500"), highest=Decimal("10.350"),
               threshold=Decimal("0.030000"))
    _sell_order(db, code="600000.SH")
    _judgement(db, code="000001.SZ", phase="final", triggered=False,
               condition="", close=Decimal("11.000"), avg=Decimal("11.000"),
               highest=Decimal("11.000"), threshold=None)
    _judgement(db, code="002422.SZ", phase="preliminary",
               condition="trailing_stop", close=Decimal("44.500"),
               avg=Decimal("46.300"), highest=Decimal("46.300"),
               threshold=Decimal("0.030000"))
    db.commit()

    data = svc.daily_risk_judgements(db, 1, start=day, end=day)
    assert data is not None
    # 三态
    assert _item(data, "002922.SZ")["state"] == "final"
    assert _item(data, "002422.SZ")["state"] == "preliminary"
    assert _item(data, "000001.SZ")["state"] == "not_triggered"
    # 执行结果：未授权跳过 / 成交 / 未触发 / 预判不产单
    skip = _item(data, "002922.SZ")
    assert skip["execution"] == "scope_skip"
    assert skip["unauthorized"] is True
    assert "规则=stop_loss" in skip["skip_reason"]
    filled = _item(data, "600000.SH")
    assert filled["execution"] == "filled"
    assert filled["order"]["filled_quantity"] == 400
    assert filled["order"]["filled_price"] == 10.0
    assert filled["trigger_pct"] == pytest.approx(3.38, abs=0.01)
    assert _item(data, "000001.SZ")["execution"] == "not_triggered"
    assert _item(data, "002422.SZ")["execution"] == "preliminary"
    # 汇总按终审口径（预判只留档，不重复计数）与预警清单
    assert data["summary"] == {"triggered": 2, "unauthorized": 1, "ordered": 1}
    assert len(data["warnings"]) == 1
    warning = data["warnings"][0]
    assert warning["stock_code"] == "002922.SZ"
    assert warning["condition_cn"] == "固定止损"
    assert warning["trade_date"] == "2026-12-01"
    assert warning["trigger_pct"] == pytest.approx(9.51, abs=0.01)


def test_judgements_unauthorized_flag_without_scope_event(db_session):
    """裁定行自带 unauthorized 标记即视为未授权代卖（不依赖 sell_scope 事件）。

    15:05 预判不产单、不写 sell_scope 决策事件，只靠事件判定会漏标，终审表会
    显示「已触发」而实际不会下单——现在以裁定行持久化的 unauthorized 为准。
    """
    db = db_session
    _seed_session(db)
    day = date(2026, 12, 1)
    _judgement(db, code="002922.SZ", phase="final", condition="stop_loss")
    db.query(LiveDailyRiskJudgement).filter(
        LiveDailyRiskJudgement.stock_code == "002922.SZ").update(
        {"unauthorized": True})
    _judgement(db, code="600000.SH", phase="final",
               condition="trailing_stop", close=Decimal("10.000"),
               avg=Decimal("9.500"), highest=Decimal("10.350"),
               threshold=Decimal("0.030000"))
    db.commit()

    data = svc.daily_risk_judgements(db, 1, start=day, end=day)
    flagged = _item(data, "002922.SZ")
    assert flagged["execution"] == "scope_skip"
    assert flagged["unauthorized"] is True
    assert flagged["order"] is None
    assert data["summary"]["unauthorized"] == 1
    assert [w["stock_code"] for w in data["warnings"]] == ["002922.SZ"]
    # 未标记的行不受影响：无单的终审仍按 no_order 呈现
    assert _item(data, "600000.SH")["unauthorized"] is False
    assert _item(data, "600000.SH")["execution"] == "no_order"


def test_sink_persists_unauthorized_flag(db_session):
    """裁定 sink 必须落 unauthorized（终审表据此标「未授权代卖·仅记录」）。"""
    from types import SimpleNamespace as NS

    from core.engine.live_engine import LiveEngine

    db = db_session
    _seed_session(db)
    engine = NS(session_id=1, _db_session_factory=lambda: db)
    portfolio = NS(portfolio_id=3)
    ctx = NS(strategy_id=3)
    pos = NS(avg_cost=Decimal("22.003"), highest_price=Decimal("22.003"))
    bar = NS(bar_time=datetime(2026, 12, 1, 0, 0))

    LiveEngine._on_daily_risk_judgement(
        engine, portfolio, "final", ctx, "002922.SZ", pos,
        Decimal("19.910"), "stop_loss", Decimal("0.05"), bar,
        unauthorized=True)
    row = db.query(LiveDailyRiskJudgement).one()
    assert row.triggered is True
    assert row.unauthorized is True

    # 幂等：同一唯一键再来一次（已授权）只更新，不新增行
    LiveEngine._on_daily_risk_judgement(
        engine, portfolio, "final", ctx, "002922.SZ", pos,
        Decimal("19.910"), "stop_loss", Decimal("0.05"), bar,
        unauthorized=False)
    db.expire_all()
    rows = db.query(LiveDailyRiskJudgement).all()
    assert len(rows) == 1
    assert rows[0].unauthorized is False


def test_judgements_order_status_maps_to_execution(db_session):
    db = db_session
    _seed_session(db)
    day = date(2026, 12, 1)
    for code, status, expect in (
            ("600001.SH", "deferred", "deferred"),
            ("600002.SH", "canceled", "canceled"),
            ("600003.SH", "rejected", "rejected"),
            ("600004.SH", "partial", "partial"),
            ("600005.SH", "submitted", "submitted"),
    ):
        _judgement(db, code=code, condition="take_profit",
                   close=Decimal("10.000"), avg=Decimal("8.000"),
                   highest=Decimal("10.000"), threshold=Decimal("0.500000"))
        _sell_order(db, code=code, status=status)
    db.commit()

    data = svc.daily_risk_judgements(db, 1, start=day, end=day)
    for code, _, expect in (
            ("600001.SH", "deferred", "deferred"),
            ("600002.SH", "canceled", "canceled"),
            ("600003.SH", "rejected", "rejected"),
            ("600004.SH", "partial", "partial"),
            ("600005.SH", "submitted", "submitted"),
    ):
        assert _item(data, code)["execution"] == expect
    # 顺延单要能带出「等 T+1 开盘」状态说明
    assert "T+1" in (_item(data, "600001.SH")["order"]["status_note"] or "")


def test_time_stop_judgement_shows_cn_and_held_days(db_session):
    """时间止损归因：中文名「最长持有到期」+ 已持有天数（阈值为交易日）。

    held 只存在于 gate=time_stop 决策事件的 actual_value；幅度按
    已持有天数 / 阈值天数折算成百分比，与价格类条件的百分比列同列展示。
    """
    db = db_session
    _seed_session(db)
    day = date(2026, 12, 1)
    _judgement(db, code="600100.SH", condition="time_stop",
               close=Decimal("10.000"), avg=Decimal("10.000"),
               highest=Decimal("10.000"), threshold=Decimal("20"))
    db.add(LiveDecisionEvent(
        live_session_id=1, gate="time_stop", layer="strategy_risk",
        action="trigger", strategy_id=3, stock_code="600100.SH",
        bar_time=datetime.combine(day, datetime.min.time()),
        param_name="time_stop_bars", param_value=20.0, actual_value=21.0,
        message="时间止损：持有 21 个交易日 ≥ 20"))
    db.commit()

    data = svc.daily_risk_judgements(db, 1, start=day, end=day)
    it = _item(data, "600100.SH")
    assert it["condition_cn"] == "最长持有到期"
    assert it["held_days"] == 21
    assert it["threshold"] == 20.0
    assert it["trigger_pct"] == pytest.approx(105.0, abs=0.01)


def test_judgements_date_range_and_missing_session(db_session):
    db = db_session
    _seed_session(db)
    _judgement(db, day=date(2026, 11, 20), code="600010.SH")
    _judgement(db, day=date(2026, 12, 1), code="600011.SH")
    db.commit()

    data = svc.daily_risk_judgements(db, 1, start=date(2026, 12, 1),
                                     end=date(2026, 12, 1))
    codes = [it["stock_code"] for it in data["items"]]
    assert codes == ["600011.SH"]
    assert data["start"] == "2026-12-01" and data["end"] == "2026-12-01"
    # 会话不存在 → None（API 侧转 404）
    assert svc.daily_risk_judgements(db, 999, start=date(2026, 12, 1),
                                     end=date(2026, 12, 1)) is None


def test_api_route_param_validation_and_payload(db_session):
    db = db_session
    _seed_session(db)
    _judgement(db, day=date(2026, 12, 1), code="600020.SH")
    db.commit()

    # days 越界
    assert session_daily_risk_judgements(1, days=0, db=db)["code"] == 400
    # 日期格式错误
    assert session_daily_risk_judgements(1, start="2026-13-01", db=db)["code"] == 400
    # start 晚于 end
    assert session_daily_risk_judgements(
        1, start="2026-12-02", end="2026-12-01", db=db)["code"] == 400
    # 会话不存在
    assert session_daily_risk_judgements(999, db=db)["code"] == 404
    # 正常单日
    resp = session_daily_risk_judgements(
        1, start="2026-12-01", end="2026-12-01", db=db)
    assert resp["code"] == 0
    assert resp["data"]["items"][0]["stock_code"] == "600020.SH"
    # days 区间（相对今天区间，能正常返回空/非空 items 而不报错）
    resp2 = session_daily_risk_judgements(1, days=3, db=db)
    assert resp2["code"] == 0
    assert isinstance(resp2["data"]["items"], list)
