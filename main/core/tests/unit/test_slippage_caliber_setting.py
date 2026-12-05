"""组合级自适应滑点分母口径（2026-12-05）：schema 校验 + 服务读写回环。"""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.api.strategies import PortfolioCreate, _validate_portfolio
from core.models import Base, PortfolioStrategy, StockPool
from core.services import strategy_service as ss


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _payload(**kw):
    p = dict(
        name="sc_test", stock_pool_id=1, benchmark_index="000300.SH",
        initial_capital=100000.0, max_drawdown=0.2, daily_loss_limit=0.05,
        buy_commission_rate=0.00025, sell_commission_rate=0.00025,
        stamp_duty_rate=0.0005, transfer_fee_rate=0.00001,
        slippage=0.0, trading_session="full",
    )
    p.update(kw)
    return p


def _seed(db):
    pool = StockPool(code="P1", name="p")
    db.add(pool)
    db.commit()
    ps = PortfolioStrategy(
        name="sc", stock_pool_id=pool.id, benchmark_index="000300.SH",
        initial_capital=100000, max_drawdown=0.2, daily_loss_limit=0.05,
    )
    db.add(ps)
    db.commit()
    return ps


def test_schema_accepts_none_and_both_calibers():
    assert PortfolioCreate(**_payload()).slippage_caliber is None
    assert PortfolioCreate(
        **_payload(slippage_caliber="prev5d_avg")).slippage_caliber == "prev5d_avg"
    assert PortfolioCreate(
        **_payload(slippage_caliber="same_day_bar")).slippage_caliber == "same_day_bar"


def test_validation_rejects_unknown_caliber():
    db = _db()
    msg = _validate_portfolio(PortfolioCreate(**_payload(slippage_caliber="bad")), db)
    assert msg is not None and "slippage_caliber" in msg
    db.close()


def test_model_default_none_and_serialize_falls_back():
    db = _db()
    ps = _seed(db)
    assert ps.slippage_caliber is None
    assert ss.serialize_portfolio(db, ps)["slippage_caliber"] == "same_day_bar"
    ps.slippage_caliber = "prev5d_avg"
    db.commit()
    assert ss.serialize_portfolio(db, ps)["slippage_caliber"] == "prev5d_avg"
    db.close()


def test_service_update_roundtrip_and_absent_keeps_value():
    db = _db()
    ps = _seed(db)
    req = PortfolioCreate(**_payload(slippage_caliber="prev5d_avg"))
    assert ss.update_portfolio(db, ps.id, req) is not None
    db.commit()
    assert ps.slippage_caliber == "prev5d_avg"

    req2 = PortfolioCreate(**_payload())
    req2.slippage_caliber = None
    ss.update_portfolio(db, ps.id, req2)
    db.commit()
    assert ps.slippage_caliber == "prev5d_avg"
    db.close()
