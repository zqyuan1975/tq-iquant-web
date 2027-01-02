"""组合级 participation_zero_volume_policy（缺分钟切片处置严格档）配置管线单测。

覆盖：ORM 列默认 NULL（旧行为 fallback_open）、API 枚举校验、服务层创建/更新/序列化回环、
以及 ParticipationConfig.from_portfolio 读取组合列。仅回测生效。
"""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.api.strategies import PortfolioCreate, _validate_portfolio
from core.engine.participation import ParticipationConfig
from core.models import Base, PortfolioStrategy, StockPool
from core.services import strategy_service as ss


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _payload(**kw):
    p = dict(
        name="zvp_test", stock_pool_id=1, benchmark_index="000300.SH",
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
        name="zvp", stock_pool_id=pool.id, benchmark_index="000300.SH",
        initial_capital=100000, max_drawdown=0.2, daily_loss_limit=0.05,
    )
    db.add(ps)
    db.commit()
    return ps


def test_model_default_null_and_participation_config_fallback():
    db = _db()
    ps = _seed(db)
    assert ps.participation_zero_volume_policy is None
    assert ss.serialize_portfolio(db, ps)["participation_zero_volume_policy"] is None
    cfg = ParticipationConfig.from_portfolio(ps)
    assert cfg.zero_volume_policy == "fallback_open"
    db.close()


def test_schema_and_validation_accept_null_and_both_policies():
    db = _db()
    _seed(db)
    assert PortfolioCreate(**_payload()).participation_zero_volume_policy is None
    for policy in ("fallback_open", "reject"):
        req = PortfolioCreate(**_payload(participation_zero_volume_policy=policy))
        assert req.participation_zero_volume_policy == policy
        assert _validate_portfolio(req, db) is None
    bad = PortfolioCreate(**_payload(participation_zero_volume_policy="bogus"))
    msg = _validate_portfolio(bad, db)
    assert msg is not None and "participation_zero_volume_policy" in msg
    db.close()


def test_service_update_roundtrip_and_absent_keeps_value():
    db = _db()
    ps = _seed(db)
    req = PortfolioCreate(**_payload(participation_zero_volume_policy="reject"))
    assert ss.update_portfolio(db, ps.id, req) is not None
    db.commit()
    assert ps.participation_zero_volume_policy == "reject"
    assert ss.serialize_portfolio(db, ps)["participation_zero_volume_policy"] == "reject"
    assert ParticipationConfig.from_portfolio(ps).zero_volume_policy == "reject"

    req2 = PortfolioCreate(**_payload())
    req2.participation_zero_volume_policy = None
    ss.update_portfolio(db, ps.id, req2)
    db.commit()
    assert ps.participation_zero_volume_policy == "reject"
    db.close()


def test_service_create_persists_policy():
    db = _db()
    db.add(StockPool(code="P1", name="p"))
    db.commit()
    req = PortfolioCreate(**_payload(participation_zero_volume_policy="reject"))
    assert ss.create_portfolio(db, req) is not None
    db.commit()
    ps = db.query(PortfolioStrategy).filter_by(name="zvp_test").one()
    assert ps.participation_zero_volume_policy == "reject"
    db.close()
