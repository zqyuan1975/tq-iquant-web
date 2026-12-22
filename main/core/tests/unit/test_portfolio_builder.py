"""assemble_portfolio 跨池防御告警单测。

配置接口已对 "slave 池 ⊄ master 池" 硬拒绝 400；此处验证组装层对历史脏数据
仍会打 warning（不 raise，避免中断回测/实盘），让运行时可见。
"""
import logging
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, PortfolioStrategy, Strategy, StockPool, StockPoolStock, Formula,
)
from core.engine.portfolio_builder import assemble_portfolio


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    yield s
    s.close()


def _pool(db, codes):
    p = StockPool(code="P_" + "_".join(sorted(codes)), name="p")
    db.add(p); db.flush()
    for c in codes:
        db.add(StockPoolStock(pool_id=p.id, stock_code=c))
    db.commit()
    return p.id


def _build(db, master_codes, slave_codes):
    f = Formula(name="F", content="REF(CLOSE,1)")
    db.add(f); db.flush()
    master_pool = _pool(db, master_codes)
    slave_pool = _pool(db, slave_codes)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=master_pool, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(ps); db.flush()
    master = Strategy(
        portfolio_id=ps.id, name="M", formula_id=f.id, period="1d",
        role="master", stock_pool_id=master_pool,
    )
    db.add(master); db.flush()
    slave = Strategy(
        portfolio_id=ps.id, name="S", formula_id=f.id, period="1d", role="slave",
        master_strategy_id=master.id, stock_pool_id=slave_pool,
        slave_exit_mode="follow_master",
    )
    db.add(slave); db.commit()
    return ps, [master, slave]


def test_assemble_warns_when_slave_pool_exceeds_master(db, caplog):
    ps, strategies = _build(db, ["000001.SZ"], ["000001.SZ", "600000.SH"])

    with caplog.at_level(logging.WARNING, logger="core.engine.portfolio_builder"):
        assemble_portfolio(ps, strategies, db)

    assert any("越出 master" in r.getMessage() for r in caplog.records)
    assert any("600000.SH" in r.getMessage() for r in caplog.records)


def test_assemble_no_warning_when_slave_pool_subset(db, caplog):
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])

    with caplog.at_level(logging.WARNING, logger="core.engine.portfolio_builder"):
        assemble_portfolio(ps, strategies, db)

    assert not any("越出 master" in r.getMessage() for r in caplog.records)


def test_assemble_reads_position_sizing(db):
    """builder 从组合表读取 position_sizing 注入 Portfolio。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    ps.position_sizing = "fixed"
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.position_sizing == "fixed"


def test_assemble_defaults_position_sizing_dynamic(db):
    """组合表未显式设置 → 默认 dynamic。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    port = assemble_portfolio(ps, strategies, db)
    assert port.position_sizing == "dynamic"


def test_portfolio_price_limit_check_defaults_on(db):
    """W3：ORM/server 默认开启涨跌停约束（未显式设置时为 True）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    db.refresh(ps)
    assert ps.price_limit_check_enabled is True
    port = assemble_portfolio(ps, strategies, db)
    assert port.price_limit_check_enabled is True


def test_cost_params_include_transfer_fee_rate(db):
    """回测成本含费：组合过户费率必须透传给 SimulatedDispatcher（缺键会恒用默认）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    db.refresh(ps)
    assert ps.transfer_fee_rate == Decimal("0.000010")
    port = assemble_portfolio(ps, strategies, db)
    assert port.cost_params["transfer_fee_rate"] == Decimal("0.000010")


def test_cost_params_transfer_fee_rate_explicit_zero(db):
    """显式置 0（复现旧回测结果）必须透传 0，不被默认值覆盖。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    ps.transfer_fee_rate = Decimal("0")
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.cost_params["transfer_fee_rate"] == Decimal("0")


def test_assemble_max_holdings_and_trading_session_wiring(db):
    """Fix2/Fix3：组合表 max_holdings / trading_session 装配进 Portfolio
    （历史死配置首次接线，回测/实盘共用生效）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    db.refresh(ps)
    assert ps.max_holdings == 20  # ORM/server 默认（与子策略默认 max_positions=20 对齐）
    assert ps.trading_session == "full"
    port = assemble_portfolio(ps, strategies, db)
    assert port.max_holdings == 20
    assert port.trading_session == "full"

    ps.max_holdings = 3
    ps.trading_session = "pm"
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.max_holdings == 3
    assert port.trading_session == "pm"


def test_assemble_daily_loss_basis_defaults_equity(db):
    """日内亏损分母默认 equity（昨收净值），builder 注入 risk_manager。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    db.refresh(ps)
    assert ps.daily_loss_basis == "equity"
    port = assemble_portfolio(ps, strategies, db)
    assert port.risk_manager.daily_loss_on_equity_enabled is True


def test_assemble_daily_loss_basis_initial(db):
    """组合显式选 initial → 分母回落初始资金（旧口径）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    ps.daily_loss_basis = "initial"
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.risk_manager.daily_loss_on_equity_enabled is False


def test_assemble_initial_capital_override_applied(db):
    """实盘资金基准：override 非 None → Account 以 override 起账（比率配置等比缩放基数）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    assert ps.initial_capital == Decimal("100000")  # 组合配置资金与实盘不同
    port = assemble_portfolio(ps, strategies, db, initial_capital_override=1000000.0)
    assert port.account.initial_capital == Decimal("1000000")
    assert port.account.cash == Decimal("1000000")


def test_assemble_minute_ratio_null_falls_back_to_daily_ratio(db):
    """minute_volume_limit_ratio=NULL → 回落 volume_limit_ratio（现存组合 4%），
    不硬编码 10%，保持改动前的单次可下单风险偏好。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    ps.volume_limit_ratio = Decimal("0.04")
    ps.minute_volume_limit_ratio = None
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.minute_volume_limit_ratio == Decimal("0.04")
    assert port.minute_volume_limit_ratio == port.volume_limit_ratio


def test_assemble_minute_ratio_explicit_override(db):
    """显式配置 0.10 → 覆盖日线占比（放宽只能显式选择）。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    ps.volume_limit_ratio = Decimal("0.04")
    ps.minute_volume_limit_ratio = Decimal("0.10")
    db.commit()
    port = assemble_portfolio(ps, strategies, db)
    assert port.minute_volume_limit_ratio == Decimal("0.10")
    assert port.volume_limit_ratio == Decimal("0.04")


def test_assemble_initial_capital_override_none_keeps_ps_capital(db):
    """override 缺省（None）→ 维持现行为：用组合自身 initial_capital。"""
    ps, strategies = _build(db, ["000001.SZ", "600000.SH"], ["000001.SZ"])
    port = assemble_portfolio(ps, strategies, db)
    assert port.account.initial_capital == Decimal("100000")
    assert port.account.cash == Decimal("100000")
