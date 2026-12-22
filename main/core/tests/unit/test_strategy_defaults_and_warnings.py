"""前后端默认参数对齐 + 跨字段错配 warning（2026-12-22）。

覆盖：
- Schema / ORM 默认与前端新建弹窗一致：1.0 / 20 / 0.05 / -1、组合 max_holdings=20；
- 跨字段错配一律不拦截，只通过 ok(warnings=...) 返回提示；
- 五类错配场景（n×sr>cap、n×sr<cap、sr=0、组合 max_holdings 截断、Σcapital_ratio>1）。
"""
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.api.response import ok
from core.api.strategies import (
    PortfolioCreate, StrategyCreate,
    _portfolio_config_warnings, _strategy_config_warnings,
)
from core.models import Base, Formula, PortfolioStrategy, Strategy, StockPool


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db):
    pool = StockPool(code="P1", name="p")
    f = Formula(name="F", content="REF(CLOSE,1)")
    db.add_all([pool, f])
    db.commit()
    return pool.id, f.id


def _strategy(**kw):
    base = dict(
        name="S", formula_id=1, period="1d", role="independent",
        capital_ratio=1.0, max_positions=20, single_open_ratio=0.05,
    )
    base.update(kw)
    return StrategyCreate(**base)


def test_schema_defaults_match_frontend():
    req = StrategyCreate(name="S", formula_id=1, period="1d", role="independent")
    assert req.capital_ratio == 1.0
    assert req.max_positions == 20
    assert req.single_open_ratio == 0.05
    assert req.add_position_threshold == -1
    assert PortfolioCreate(name="P", stock_pool_id=1).max_holdings == 20


def test_orm_defaults_match_frontend():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"))
    db.add(ps)
    db.flush()
    s = Strategy(portfolio_id=ps.id, name="S", formula_id=formula_id, period="1d",
                 role="independent")
    db.add(s)
    db.commit()
    db.refresh(ps)
    db.refresh(s)
    assert ps.max_holdings == 20
    assert s.capital_ratio == Decimal("1.0000")
    assert s.max_positions == 20
    assert s.single_open_ratio == Decimal("0.0500")
    assert s.add_position_threshold == Decimal("-1.0000")
    db.close()


def test_warnings_empty_when_self_consistent():
    assert _strategy_config_warnings(_strategy(), portfolio_max_holdings=20) == []


def test_warning_over_allocated():
    w = _strategy_config_warnings(_strategy(max_positions=40, single_open_ratio=0.05))
    assert len(w) == 1
    assert "实际到不了 40 只" in w[0]
    assert "20.0 只" in w[0]


def test_warning_idle_capital():
    w = _strategy_config_warnings(_strategy(single_open_ratio=0.01))
    assert len(w) == 1
    assert "资金闲置" in w[0]
    assert "80.00%" in w[0]


def test_warning_zero_single_open_ratio():
    w = _strategy_config_warnings(_strategy(single_open_ratio=0.0))
    assert len(w) == 1
    assert "永不开仓" in w[0]


def test_warning_portfolio_max_holdings_truncates():
    w = _strategy_config_warnings(_strategy(), portfolio_max_holdings=10)
    assert len(w) == 1
    assert "先截断到 10 只" in w[0]


def test_warning_sum_capital_ratio_over_one():
    w = _strategy_config_warnings(_strategy(), sibling_ratios=[0.6])
    assert len(w) == 1
    assert "合计 160.00%" in w[0]
    assert "三口径可能不一致" in w[0]


def test_portfolio_warnings_aggregate():
    req = PortfolioCreate(
        name="P", stock_pool_id=1, max_holdings=10,
        strategies=[
            dict(name="A", formula_id=1, period="1d", role="independent",
                 capital_ratio=0.6, max_positions=20, single_open_ratio=0.01),
            dict(name="B", formula_id=1, period="1d", role="independent",
                 capital_ratio=0.6, max_positions=20, single_open_ratio=0.05),
        ],
    )
    w = _portfolio_config_warnings(req)
    assert any("合计 120.00%" in x for x in w)
    assert any("资金闲置" in x for x in w)
    assert len([x for x in w if "先截断到 10 只" in x]) == 2


def test_ok_envelope_keeps_three_keys_and_optional_warnings():
    plain = ok({"id": 1})
    assert plain == {"code": 0, "message": "ok", "data": {"id": 1}}
    with_warn = ok({"id": 1}, warnings=["提示"])
    assert with_warn["code"] == 0
    assert with_warn["message"] == "ok"
    assert with_warn["data"] == {"id": 1}
    assert with_warn["warnings"] == ["提示"]
    assert "warnings" not in ok({"id": 1}, warnings=[])
