"""批次1：策略级实盘执行配置管线单测（重下/拆单/风控时点）。

5 个新配置向后兼容（默认关/保守默认）：
- requote_enabled / requote_max_attempts：撤单后有限追价重下
- split_order_enabled / split_order_threshold：TDX 大额拆单（本批次仅落配置管线）
- risk_timing：风控/信号执行时点（next_day 默认 / immediate）

覆盖：模型列默认值、StrategyContext 默认与透传、API 校验（400 语义，
经 _validate_strategy）、service 序列化/创建/更新透传、assemble_portfolio
builder 透传。迁移 up-down 见 integration/test_strategy_execution_migration.py。
"""
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.api.strategies import StrategyCreate, _validate_strategy
from core.engine.portfolio_builder import assemble_portfolio
from core.engine.strategy_context import StrategyContext
from core.models import Base, Formula, PortfolioStrategy, Strategy, StockPool
from core.services.strategy_service import (
    create_strategy, serialize_strategy, update_strategy,
)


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


# ---------------------------------------------------------------------------
# 模型列默认值（向后兼容：旧行为不变）
# ---------------------------------------------------------------------------
def test_model_columns_defaults():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id,
        period="1d", role="independent",
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    assert s.requote_enabled is False
    assert s.requote_max_attempts == 2
    assert s.split_order_enabled is False
    assert s.split_order_threshold == 500000.0
    assert s.risk_timing == "next_day"
    db.close()


def test_model_columns_persist_explicit_values():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id,
        period="1d", role="independent",
        requote_enabled=True, requote_max_attempts=3,
        split_order_enabled=True, split_order_threshold=300000.0,
        risk_timing="immediate",
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    assert s.requote_enabled is True
    assert s.requote_max_attempts == 3
    assert s.split_order_enabled is True
    assert s.split_order_threshold == 300000.0
    assert s.risk_timing == "immediate"
    db.close()


# ---------------------------------------------------------------------------
# API 校验（400 语义）
# ---------------------------------------------------------------------------
def _strategy_base(formula_id):
    return dict(name="S", formula_id=formula_id, period="1d", role="independent")


def test_api_rejects_requote_attempts_out_of_range():
    db = _db()
    pool_id, formula_id = _seed(db)
    bad = StrategyCreate(requote_max_attempts=11, **_strategy_base(formula_id))
    assert "requote_max_attempts" in _validate_strategy(bad, db, pool_id)
    bad2 = StrategyCreate(requote_max_attempts=-1, **_strategy_base(formula_id))
    assert "requote_max_attempts" in _validate_strategy(bad2, db, pool_id)
    db.close()


def test_api_rejects_negative_split_threshold():
    db = _db()
    pool_id, formula_id = _seed(db)
    bad = StrategyCreate(split_order_threshold=-0.01, **_strategy_base(formula_id))
    assert "split_order_threshold" in _validate_strategy(bad, db, pool_id)
    db.close()


def test_api_rejects_unknown_risk_timing():
    db = _db()
    pool_id, formula_id = _seed(db)
    bad = StrategyCreate(risk_timing="same_day", **_strategy_base(formula_id))
    assert "risk_timing" in _validate_strategy(bad, db, pool_id)
    db.close()


def test_api_accepts_valid_execution_config():
    db = _db()
    pool_id, formula_id = _seed(db)
    ok = StrategyCreate(
        requote_enabled=True, requote_max_attempts=3,
        split_order_enabled=True, split_order_threshold=0,
        risk_timing="immediate", **_strategy_base(formula_id),
    )
    assert _validate_strategy(ok, db, pool_id) is None
    db.close()


# ---------------------------------------------------------------------------
# B5：period_signal_mode 严格校验（非法取值不再静默回退）
# ---------------------------------------------------------------------------
def test_api_rejects_unknown_period_signal_mode(monkeypatch):
    db = _db()
    pool_id, formula_id = _seed(db)
    monkeypatch.setattr(
        "core.engine.period_semantics.raw_configured_mode",
        lambda *a, **k: "dynamik")
    msg = _validate_strategy(
        StrategyCreate(**_strategy_base(formula_id)), db, pool_id)
    assert msg and "period_signal_mode" in msg
    db.close()


def test_api_rejects_global_pre_close_1450(monkeypatch):
    db = _db()
    pool_id, formula_id = _seed(db)
    monkeypatch.setattr(
        "core.engine.period_semantics.raw_configured_mode",
        lambda *a, **k: "pre_close_1450")
    msg = _validate_strategy(
        StrategyCreate(**_strategy_base(formula_id)), db, pool_id)
    assert msg and "pre_close_1450" in msg
    db.close()


def test_api_accepts_dynamic_mode_for_weekly(monkeypatch):
    db = _db()
    pool_id, formula_id = _seed(db)
    monkeypatch.setattr(
        "core.engine.period_semantics.raw_configured_mode",
        lambda *a, **k: "dynamic")
    ok = StrategyCreate(
        name="S", formula_id=formula_id, period="1w", role="independent")
    assert _validate_strategy(ok, db, pool_id) is None
    db.close()


# ---------------------------------------------------------------------------
# service 序列化 / 创建 / 更新透传
# ---------------------------------------------------------------------------
def test_serialize_strategy_includes_execution_config_with_fallbacks():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id,
        period="1d", role="independent",
    )
    db.add(s)
    db.commit()
    data = serialize_strategy(s)
    assert data["requote_enabled"] is False
    assert data["requote_max_attempts"] == 2
    assert data["split_order_enabled"] is False
    assert data["split_order_threshold"] == 500000.0
    assert data["risk_timing"] == "next_day"
    # 模拟历史行 NULL（server_default 兜底前的脏数据）→ 序列化回落默认
    s.requote_enabled = None
    s.requote_max_attempts = None
    s.split_order_enabled = None
    s.split_order_threshold = None
    s.risk_timing = None
    data = serialize_strategy(s)
    assert data["requote_enabled"] is False
    assert data["requote_max_attempts"] == 2
    assert data["split_order_enabled"] is False
    assert data["split_order_threshold"] == 500000.0
    assert data["risk_timing"] == "next_day"
    db.close()


def test_service_create_applies_defaults_update_omitted_keeps_current():
    """创建仍按请求值落库；update 未携带执行配置 → **不覆盖现值**。

    2026-12-24 行为变化：以下字段由「缺省回落模型默认值」统一为「未显式携带则
    不覆盖」（与 rotation 等可选参数同口径）：
    exposure_cap_enabled / max_order_amount / max_order_pct_equity /
    requote_* / split_order_* / risk_timing / reversal_disposition / signal_*。

    旧行为：``StrategyCreate(**_strategy_base(...))``（全默认）会把上面全部重置。
    新行为：同一请求不携带这些键 → 库里现值原样保留。
    """
    db = _db()
    pool_id, formula_id = _seed(db)
    req = StrategyCreate(
        requote_enabled=True, requote_max_attempts=3,
        requote_price_mode="adaptive", requote_max_slippage_ticks=8,
        split_order_enabled=True, split_order_threshold=800000.0,
        split_order_count=4, split_order_interval_jitter=True,
        risk_timing="immediate", reversal_disposition="hold",
        exposure_cap_enabled=True, max_order_amount=50000.0,
        max_order_pct_equity=0.05,
        signal_frequency="1d", signal_at="15:00",
        **_strategy_base(formula_id),
    )
    data = create_strategy(db, pool_id, req)
    sid = data["id"]
    assert data["requote_enabled"] is True
    assert data["requote_max_attempts"] == 3
    assert data["split_order_threshold"] == 800000.0
    assert data["risk_timing"] == "immediate"
    assert data["reversal_disposition"] == "hold"
    assert data["exposure_cap_enabled"] is True
    assert data["max_order_amount"] == 50000.0
    assert data["max_order_pct_equity"] == 0.05
    assert data["signal_frequency"] == "1d"
    assert data["signal_at"] == "15:00"

    upd = StrategyCreate(**_strategy_base(formula_id))  # 未携带任何执行配置
    data2 = update_strategy(db, pool_id, sid, upd)
    assert data2["requote_enabled"] is True
    assert data2["requote_max_attempts"] == 3
    assert data2["requote_price_mode"] == "adaptive"
    assert data2["requote_max_slippage_ticks"] == 8
    assert data2["split_order_enabled"] is True
    assert data2["split_order_threshold"] == 800000.0
    assert data2["split_order_count"] == 4
    assert data2["split_order_interval_jitter"] is True
    assert data2["risk_timing"] == "immediate"
    assert data2["reversal_disposition"] == "hold"
    assert data2["exposure_cap_enabled"] is True
    assert data2["max_order_amount"] == 50000.0
    assert data2["max_order_pct_equity"] == 0.05
    assert data2["signal_frequency"] == "1d"
    assert data2["signal_at"] == "15:00"
    db.close()


def test_service_update_explicit_fields_override_current():
    """update 显式携带执行配置 → 按值更新（含显式关闭 / 显式置空 / 显式 0）。"""
    db = _db()
    pool_id, formula_id = _seed(db)
    data = create_strategy(db, pool_id, StrategyCreate(
        exposure_cap_enabled=True, max_order_amount=50000.0,
        max_order_pct_equity=0.05,
        requote_enabled=True, requote_max_attempts=3,
        requote_price_mode="adaptive", requote_max_slippage_ticks=8,
        split_order_enabled=True, split_order_threshold=800000.0,
        split_order_count=4, split_order_min_qty=100,
        split_order_interval_seconds=5.0, split_order_interval_jitter=True,
        split_order_volume_pct=0.1,
        risk_timing="immediate", reversal_disposition="hold",
        signal_frequency="1d", signal_at="15:00", signal_weekday=3,
        signal_data_end="completed",
        **_strategy_base(formula_id),
    ))
    sid = data["id"]

    upd = StrategyCreate(
        exposure_cap_enabled=False, max_order_amount=12000.0,
        max_order_pct_equity=0.02,
        requote_enabled=False, requote_max_attempts=0,
        requote_price_mode="tick", requote_max_slippage_ticks=2,
        split_order_enabled=False, split_order_threshold=1000.0,
        split_order_count=None, split_order_min_qty=None,
        split_order_interval_seconds=None, split_order_interval_jitter=False,
        split_order_volume_pct=None,
        risk_timing="next_day", reversal_disposition="close_next_open",
        signal_frequency="1w", signal_at="09:00", signal_weekday=1,
        signal_data_end="completed",
        **_strategy_base(formula_id),
    )
    data2 = update_strategy(db, pool_id, sid, upd)
    assert data2["exposure_cap_enabled"] is False
    assert data2["max_order_amount"] == 12000.0
    assert data2["max_order_pct_equity"] == 0.02
    assert data2["requote_enabled"] is False
    assert data2["requote_max_attempts"] == 0
    assert data2["requote_price_mode"] == "tick"
    assert data2["requote_max_slippage_ticks"] == 2
    assert data2["split_order_enabled"] is False
    assert data2["split_order_threshold"] == 1000.0
    assert data2["split_order_count"] is None
    assert data2["split_order_min_qty"] is None
    assert data2["split_order_interval_seconds"] is None
    assert data2["split_order_interval_jitter"] is False
    assert data2["split_order_volume_pct"] is None
    assert data2["risk_timing"] == "next_day"
    assert data2["reversal_disposition"] == "close_next_open"
    assert data2["signal_frequency"] == "1w"
    assert data2["signal_at"] == "09:00"
    assert data2["signal_weekday"] == 1
    db.close()


# ---------------------------------------------------------------------------
# StrategyContext 默认 + builder 透传
# ---------------------------------------------------------------------------
def test_strategy_context_execution_config_defaults():
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
    )
    assert ctx.requote_enabled is False
    assert ctx.requote_max_attempts == 2
    assert ctx.split_order_enabled is False
    assert ctx.split_order_threshold == Decimal("500000")
    assert ctx.risk_timing == "next_day"


def test_builder_passes_execution_config_to_context():
    db = _db()
    pool_id, formula_id = _seed(db)
    ps = PortfolioStrategy(
        name="ps", stock_pool_id=pool_id, initial_capital=Decimal("100000"),
    )
    db.add(ps)
    db.flush()
    s = Strategy(
        portfolio_id=ps.id, name="S", formula_id=formula_id,
        period="1d", role="independent",
        requote_enabled=True, requote_max_attempts=5,
        split_order_enabled=True, split_order_threshold=123456.0,
        risk_timing="immediate",
    )
    db.add(s)
    db.commit()
    port = assemble_portfolio(ps, [s], db)
    ctx = port.strategies[0]
    assert ctx.requote_enabled is True
    assert ctx.requote_max_attempts == 5
    assert ctx.split_order_enabled is True
    assert ctx.split_order_threshold == Decimal("123456")
    assert ctx.risk_timing == "immediate"
    db.close()
