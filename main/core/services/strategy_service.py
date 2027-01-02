"""组合策略 Service 层（P1 #9 续块）。

承接 core.api.strategies 的业务逻辑：组合/子策略序列化、CRUD、
两步 commit（先 insert 全部子策略拿 id 再 UPDATE master_strategy_id）、
主从策略自引用处理、删除（含 RESTRICT 引用拦截）。

校验（_validate_portfolio/_validate_strategy + VALID_* 常量）留路由（HTTP 400 语义），
其中 VALID_PERIODS 被 test_backtest_data 直接 import 做白名单对齐，必须留路由。
删 master 前的 slave 引用计数检查也留路由（HTTP 400 语义 + 业务规则）。

异常约定：
- IntegrityError：被回测/实盘记录引用（ondelete=RESTRICT）→ 路由 err(400/409)

路由层仅剩 HTTP 入口 + 资源校验(404) + 校验(400) + IntegrityError 翻译 + ok/err 包装。
"""
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.services import portfolio_settings
import json
import re

from core.services.portfolio_pool_service import (
    normalize_pool_ids, portfolio_pool_ids, replace_portfolio_pools,
)
from core.models import (
    Formula, IndexEnhancementConfig, PortfolioStrategy, StockPool, Strategy,
)
from core.engine.market_gate import parse_gate_indices
from core.engine.strategy_context import parse_risk_eval_periods

_GATE_INDEX_RE = re.compile(r"^[0-9A-Za-z]{6}\.[A-Za-z]{2,4}$")
MAX_GATE_INDICES = 10


def serialize_strategy(s: Strategy, formula=None) -> dict:
    """子策略序列化。``formula``（可选）为已查出的 Formula 行：带出公式名与
    信号来源（XB-2：来源=外部文件的公式即一条绑定，前端据此显示绑定区）。
    不传时字段为 None/内部来源，旧调用方行为不变。"""
    from core.engine.live.external_binding import (
        DIRECTION_BUY, SOURCE_EXTERNAL_FILE, SOURCE_INTERNAL_FORMULA,
        is_external_formula,
    )
    external = formula is not None and is_external_formula(formula)
    return {
        "id": s.id,
        "portfolio_id": s.portfolio_id,
        "name": s.name,
        "formula_id": s.formula_id,
        # XB-2：公式名 + 信号来源（external_file=外部文件驱动 / internal_formula）
        "formula_name": (formula.name if formula is not None else None),
        "signal_source": (
            SOURCE_EXTERNAL_FILE if external else SOURCE_INTERNAL_FORMULA),
        "external_binding": (
            {
                "formula_name": formula.name,
                "source": SOURCE_EXTERNAL_FILE,
                "direction": DIRECTION_BUY,
                "period": s.period,
            } if external else None
        ),
        "period": s.period,
        "role": s.role,
        "master_strategy_id": s.master_strategy_id,
        "stock_pool_id": s.stock_pool_id,
        "slave_exit_mode": s.slave_exit_mode,
        "capital_ratio": float(s.capital_ratio) if s.capital_ratio is not None else None,
        "max_positions": s.max_positions,
        "single_open_ratio": float(s.single_open_ratio) if s.single_open_ratio is not None else None,
        "stop_loss_ratio": float(s.stop_loss_ratio) if s.stop_loss_ratio is not None else None,
        "take_profit_ratio": float(s.take_profit_ratio) if s.take_profit_ratio is not None else None,
        "trailing_stop_ratio": float(s.trailing_stop_ratio) if s.trailing_stop_ratio is not None else None,
        "add_position_threshold": float(s.add_position_threshold) if s.add_position_threshold is not None else None,
        "max_add_count": s.max_add_count,
        "add_position_ratio": float(s.add_position_ratio) if s.add_position_ratio is not None else None,
        "reduce_position_ratio": float(s.reduce_position_ratio) if s.reduce_position_ratio is not None else None,
        # B4/B5 可选增强（默认关）
        "rotation_enabled": bool(s.rotation_enabled) if s.rotation_enabled is not None else False,
        "rotation_momentum_bars": s.rotation_momentum_bars if s.rotation_momentum_bars is not None else 20,
        "rotation_hysteresis": float(s.rotation_hysteresis) if s.rotation_hysteresis is not None else 0.05,
        "regime_filter_enabled": bool(s.regime_filter_enabled) if s.regime_filter_enabled is not None else False,
        "trend_trailing_stop_ratio": float(s.trend_trailing_stop_ratio) if s.trend_trailing_stop_ratio is not None else None,
        "trend_max_positions": s.trend_max_positions,
        # E3 策略级门控覆盖（默认 inherit=跟随组合）
        "market_gate_mode": getattr(s, "market_gate_mode", None) or "inherit",
        # #3 策略级敞口上限（默认关）
        "exposure_cap_enabled": bool(s.exposure_cap_enabled) if s.exposure_cap_enabled is not None else False,
        # 策略级单笔最大买入金额（元，None=不限）
        "max_order_amount": s.max_order_amount,
        # 单笔权益比例上限（0~1，None=不限）：与上者取小，随净值等比
        "max_order_pct_equity": getattr(s, "max_order_pct_equity", None),
        # 不设持仓上限 + 动态等权（默认关）
        "unlimited_equal_weight_enabled": bool(
            getattr(s, "unlimited_equal_weight_enabled", False)),
        "single_position_cap_pct": (
            getattr(s, "single_position_cap_pct", None)
            if getattr(s, "single_position_cap_pct", None) is not None else 0.10),
        "single_position_cap_enforcement": (
            getattr(s, "single_position_cap_enforcement", None) or "alert"),
        "equal_weight_min_position_amount": (
            getattr(s, "equal_weight_min_position_amount", None)
            if getattr(s, "equal_weight_min_position_amount", None) is not None
            else 2000.0),
        "equal_weight_batch_version": (
            getattr(s, "equal_weight_batch_version", None) or "eqw_v1"),
        # 实盘执行配置（批次1，默认关/保守默认；NULL 兜底默认值）
        "requote_enabled": bool(s.requote_enabled) if s.requote_enabled is not None else False,
        "requote_max_attempts": s.requote_max_attempts if s.requote_max_attempts is not None else 2,
        "split_order_enabled": bool(s.split_order_enabled) if s.split_order_enabled is not None else False,
        "split_order_threshold": float(s.split_order_threshold) if s.split_order_threshold is not None else 500000.0,
        # H3/H4 切片与自适应追价
        "split_order_count": s.split_order_count,
        "split_order_min_qty": s.split_order_min_qty,
        "split_order_interval_seconds": s.split_order_interval_seconds,
        "split_order_interval_jitter": bool(s.split_order_interval_jitter),
        "split_order_volume_pct": s.split_order_volume_pct,
        "requote_price_mode": s.requote_price_mode or "tick",
        "requote_max_slippage_ticks": (
            s.requote_max_slippage_ticks
            if s.requote_max_slippage_ticks is not None else 5),
        "risk_chase_ticks": (
            getattr(s, "risk_chase_ticks", None)
            if getattr(s, "risk_chase_ticks", None) is not None else 0),
        "risk_chase_max_attempts": (
            getattr(s, "risk_chase_max_attempts", None)
            if getattr(s, "risk_chase_max_attempts", None) is not None else 0),
        "risk_timing": s.risk_timing or "next_day",
        "reversal_disposition": getattr(s, "reversal_disposition", None) or "close_next_open",
        "signal_frequency": s.signal_frequency,
        "signal_at": s.signal_at,
        "signal_weekday": s.signal_weekday,
        "signal_data_end": s.signal_data_end,
        # A（2026-12-25）：风控评估周期集合，None = 跟随 period（前端显示「跟随」）
        "risk_eval_periods": getattr(s, "risk_eval_periods", None),
    }


def _satellite_item(row: IndexEnhancementConfig) -> dict:
    """指增配置 → 组合列表上的卫星绑定摘要（只读展示用，不带其余指增参数）。"""
    return {
        "config_id": row.id,
        "config_name": row.name,
        "satellite_exit_mode": row.satellite_exit_mode or "hybrid",
        "satellite_time_stop_bars": row.satellite_time_stop_bars,
    }


def satellite_bindings(db: Session) -> dict[int, list[dict]]:
    """一次性取全量指增配置并按卫星组合（portfolio_strategy_id）分组。

    组合列表批量序列化用：避免每个组合查一次 index_enhancement_configs（N+1）。
    """
    grouped: dict[int, list[dict]] = {}
    rows = (
        db.query(IndexEnhancementConfig)
        .order_by(IndexEnhancementConfig.id)
        .all()
    )
    for row in rows:
        grouped.setdefault(row.portfolio_strategy_id, []).append(
            _satellite_item(row))
    return grouped


def _satellite_bindings_of(db: Session, pid: int) -> list[dict]:
    """单组合的指增卫星绑定（详情/新建/编辑回包用，仅一次查询）。"""
    rows = (
        db.query(IndexEnhancementConfig)
        .filter(IndexEnhancementConfig.portfolio_strategy_id == pid)
        .order_by(IndexEnhancementConfig.id)
        .all()
    )
    return [_satellite_item(row) for row in rows]


def serialize_portfolio(
    db: Session, p: PortfolioStrategy, satellites: list[dict] | None = None,
) -> dict:
    """显式二次查询子策略（模型无 relationship）。

    ``satellites``：调用方已批量取到的指增卫星绑定（列表接口传，避免 N+1）；
    为 None 时按单组合查一次（详情/新建/编辑路径）。
    """
    subs = (
        db.query(Strategy)
        .filter(Strategy.portfolio_id == p.id)
        .order_by(Strategy.id)
        .all()
    )
    # XB-2：一次查出本组合公式（带出公式名/信号来源），不做 N+1
    _fids = {s.formula_id for s in subs if s.formula_id}
    _formulas = {
        f.id: f
        for f in db.query(Formula).filter(Formula.id.in_(_fids)).all()
    } if _fids else {}
    return {
        "id": p.id,
        "name": p.name,
        "stock_pool_id": p.stock_pool_id,
        # 组合完整池集合（空关联表=历史组合，回落主池，行为逐字不变）
        "stock_pool_ids": portfolio_pool_ids(db, p),
        "benchmark_index": p.benchmark_index,
        "initial_capital": float(p.initial_capital) if p.initial_capital is not None else None,
        "max_drawdown": float(p.max_drawdown) if p.max_drawdown is not None else None,
        "daily_loss_limit": float(p.daily_loss_limit) if p.daily_loss_limit is not None else None,
        "max_holdings": p.max_holdings,
        "min_commission": float(p.min_commission) if p.min_commission is not None else None,
        "buy_commission_rate": float(p.buy_commission_rate) if p.buy_commission_rate is not None else None,
        "sell_commission_rate": float(p.sell_commission_rate) if p.sell_commission_rate is not None else None,
        "stamp_duty_rate": float(p.stamp_duty_rate) if p.stamp_duty_rate is not None else None,
        "transfer_fee_rate": float(p.transfer_fee_rate) if p.transfer_fee_rate is not None else 0.00001,
        "risk_cooldown_days": int(p.risk_cooldown_days) if p.risk_cooldown_days is not None else 1,
        "slippage": float(p.slippage) if p.slippage is not None else None,
        "trading_session": p.trading_session,
        "price_limit_check_enabled": bool(p.price_limit_check_enabled) if p.price_limit_check_enabled is not None else True,
        "volume_limit_enabled": bool(p.volume_limit_enabled) if p.volume_limit_enabled is not None else False,
        "volume_limit_ratio": float(p.volume_limit_ratio) if p.volume_limit_ratio is not None else 0.10,
        "minute_volume_limit_ratio": (
            float(p.minute_volume_limit_ratio)
            if p.minute_volume_limit_ratio is not None else None
        ),
        "adaptive_slippage_enabled": bool(p.adaptive_slippage_enabled) if p.adaptive_slippage_enabled is not None else False,
        "slippage_impact_coef": float(p.slippage_impact_coef) if p.slippage_impact_coef is not None else 0.10,
        "position_sizing": p.position_sizing or "dynamic",
        "daily_loss_basis": getattr(p, "daily_loss_basis", None) or "equity",
        "cash_enhance_enabled": bool(p.cash_enhance_enabled) if p.cash_enhance_enabled is not None else False,
        "cash_enhance_equity_threshold": (
            float(p.cash_enhance_equity_threshold) if p.cash_enhance_equity_threshold is not None else None
        ),
        "cash_enhance_position_ratio_threshold": (
            float(p.cash_enhance_position_ratio_threshold)
            if p.cash_enhance_position_ratio_threshold is not None else None
        ),
        "equity_cap": (float(p.equity_cap) if p.equity_cap is not None else None),
        # 上限处理模式（组合 JSON 侧配置，缺省 cap=旧行为）
        "equity_cap_mode": portfolio_settings.get_equity_cap_mode(p.id),
        # 回测流动性口径（组合级默认）：NULL → 展示 same_day_bar（旧行为）
        "liquidity_caliber": (
            getattr(p, "liquidity_caliber", None) or "same_day_bar"),
        # 自适应滑点分母口径（组合级默认）：NULL → same_day_bar（旧行为）
        "slippage_caliber": (
            getattr(p, "slippage_caliber", None) or "same_day_bar"),
        # 每日参与率 + 跨日累积（组合级，默认关闭）：老行/老库无这些列时按默认回给前端
        "daily_participation_enabled": bool(
            getattr(p, "daily_participation_enabled", False)),
        "daily_participation_ratio": float(
            getattr(p, "daily_participation_ratio", None) or 0.10),
        "participation_bar_share": float(
            getattr(p, "participation_bar_share", None) or 0.004),
        "participation_bar_volume_factor": float(
            getattr(p, "participation_bar_volume_factor", None)
            if getattr(p, "participation_bar_volume_factor", None) is not None
            else 1.0),
        "intraday_granularity": (
            getattr(p, "intraday_granularity", None) or "5m"),
        "participation_max_days": int(
            getattr(p, "participation_max_days", 2) if
            getattr(p, "participation_max_days", None) is not None else 2),
        "participation_min_slice_amount": float(
            getattr(p, "participation_min_slice_amount", 20000)
            if getattr(p, "participation_min_slice_amount", None) is not None
            else 20000),
        # NULL=旧行为 fallback_open；run 级显式值仍优先于本组合默认
        "participation_zero_volume_policy": getattr(
            p, "participation_zero_volume_policy", None),
        # 层 1 sqrt 容量模型可选参数：NULL=不覆盖引擎默认，原样回给前端
        "capacity_impact_k": (
            float(p.capacity_impact_k)
            if getattr(p, "capacity_impact_k", None) is not None else None),
        "capacity_daily_ratio_small": (
            float(p.capacity_daily_ratio_small)
            if getattr(p, "capacity_daily_ratio_small", None) is not None else None),
        "capacity_daily_ratio_large": (
            float(p.capacity_daily_ratio_large)
            if getattr(p, "capacity_daily_ratio_large", None) is not None else None),
        "capacity_5d_ratio_small": (
            float(p.capacity_5d_ratio_small)
            if getattr(p, "capacity_5d_ratio_small", None) is not None else None),
        "capacity_5d_ratio_large": (
            float(p.capacity_5d_ratio_large)
            if getattr(p, "capacity_5d_ratio_large", None) is not None else None),
        "capacity_large_turnover": (
            float(p.capacity_large_turnover)
            if getattr(p, "capacity_large_turnover", None) is not None else None),
        "capacity_impact_base": (
            float(p.capacity_impact_base)
            if getattr(p, "capacity_impact_base", None) is not None else None),
        "capacity_impact_cap": (
            float(p.capacity_impact_cap)
            if getattr(p, "capacity_impact_cap", None) is not None else None),
        "capacity_slice_ttl_bars": (
            int(p.capacity_slice_ttl_bars)
            if getattr(p, "capacity_slice_ttl_bars", None) is not None else None),
        "capacity_volume_caliber": (
            getattr(p, "capacity_volume_caliber", None) or None),
        # 行业门控（组合 JSON 侧配置，缺省全关=旧行为）
        "industry_settings": portfolio_settings.get_industry_settings(p.id),
        # 实盘单票上限 / 现金下限：NULL=不限制，原样回给前端（百分比由前端换算）
        "max_single_position_pct": (
            float(p.max_single_position_pct)
            if p.max_single_position_pct is not None else None
        ),
        "min_cash_reserve_pct": (
            float(p.min_cash_reserve_pct)
            if p.min_cash_reserve_pct is not None else None
        ),
        # 资金池目标仓位上限（组合级，NULL=默认 0.95）
        "target_utilization": (
            float(p.target_utilization)
            if getattr(p, "target_utilization", None) is not None else None
        ),
        # 市场多空门控（2026-11-18）：开关 + 通道 + 公式名（NULL 归一成空串给前端）
        "market_gate_enabled": bool(p.market_gate_enabled) if p.market_gate_enabled is not None else False,
        "market_gate_engine": p.market_gate_engine or "python",
        "market_gate_formula_name": p.market_gate_formula_name or "",
        # E3 门控维度扩展（默认值=旧语义）：多指数投票 / 强度门槛 / 空头减仓
        "market_gate_indices": parse_gate_indices(
            getattr(p, "market_gate_indices", None)),
        "market_gate_vote_mode": getattr(p, "market_gate_vote_mode", None) or "any",
        "market_gate_strength_threshold": int(
            getattr(p, "market_gate_strength_threshold", 0) or 0),
        "market_gate_bear_reduce_ratio": float(
            getattr(p, "market_gate_bear_reduce_ratio", 0) or 0),
        # 公司行为（2026-11-18，J1/J2）：总开关 + 再投资 + 停牌处置 + 退市强平
        "corporate_actions_enabled": bool(p.corporate_actions_enabled),
        "dividend_reinvest_enabled": bool(p.dividend_reinvest_enabled),
        "suspension_dispose_days": int(p.suspension_dispose_days or 0),
        "delist_force_close_enabled": bool(p.delist_force_close_enabled),
        # 时点股票池（2026-11-18，J7）：按生效区间判定成分，只拦开仓/加仓
        "pool_pit_enabled": bool(p.pool_pit_enabled),
        "breaker_action": getattr(p, "breaker_action", None) or "halt",
        # A2 跨组合下单优先级（数值越大越先处理；默认 0）
        "priority": int(getattr(p, "priority", 0) or 0),
        "status": p.status,
        "created_at": p.created_at,
        "updated_at": p.updated_at,
        # 绑定该组合的指增配置（卫星退出口径只存在于指增配置里，实盘链路不读）：
        # 仅供前端提示实盘会话退出模式与指增回测口径不一致，不参与任何执行语义。
        "index_enhancement_satellites": (
            satellites if satellites is not None
            else _satellite_bindings_of(db, p.id)),
        "strategies": [
            serialize_strategy(s, _formulas.get(s.formula_id)) for s in subs],
    }


def _field_sent(req, name: str) -> bool:
    """请求是否显式携带该字段（pydantic v2 model_fields_set；假对象按携带处理）。"""
    fields_set = getattr(req, "model_fields_set", None)
    return True if fields_set is None else name in fields_set


def _apply_portfolio_fields(p: PortfolioStrategy, req) -> None:
    p.name = req.name
    p.stock_pool_id = req.stock_pool_id
    p.benchmark_index = req.benchmark_index
    p.initial_capital = req.initial_capital
    p.max_drawdown = req.max_drawdown
    p.daily_loss_limit = req.daily_loss_limit
    p.max_holdings = req.max_holdings
    p.min_commission = req.min_commission
    p.buy_commission_rate = req.buy_commission_rate
    p.sell_commission_rate = req.sell_commission_rate
    p.stamp_duty_rate = req.stamp_duty_rate
    # 过户费：None=请求未填 → 默认 0.001%/边；显式 0 是合法配置，必须原样落库
    p.transfer_fee_rate = (
        0.00001
        if getattr(req, "transfer_fee_rate", None) is None
        else req.transfer_fee_rate
    )
    p.slippage = req.slippage
    # 风控冷静期（默认 1）：None=请求未携带 → 不动已有值（新建由 ORM/server 默认兜底）；
    # 0=显式关闭（等价改动前行为），按值落库不偷改。
    if getattr(req, "risk_cooldown_days", None) is not None:
        p.risk_cooldown_days = max(0, int(req.risk_cooldown_days))
    p.trading_session = req.trading_session
    p.status = req.status
    # #1 涨跌停约束：None（请求未携带）不动已有值——编辑旧组合不偷改开关；
    # 新建默认 True 在 create_portfolio 兜底
    if getattr(req, "price_limit_check_enabled", None) is not None:
        p.price_limit_check_enabled = req.price_limit_check_enabled
    # #2 成交量约束 / #4 自适应滑点（默认开 True / 0.05 / 0.04）：请求未携带
    # （model_fields_set 不含）→ 编辑不动已有值、新建由 ORM 默认兜底；显式 null
    # 视为未配置不覆盖，显式 0/False 原样落库（关闭是合法配置）。
    for _name in ("volume_limit_enabled", "volume_limit_ratio",
                  "minute_volume_limit_ratio", "adaptive_slippage_enabled"):
        if _field_sent(req, _name) and getattr(req, _name, None) is not None:
            setattr(p, _name, getattr(req, _name))
    if getattr(req, "slippage_impact_coef", None) is not None:
        p.slippage_impact_coef = req.slippage_impact_coef
    # 回测流动性口径（组合级默认）：None=未携带 → 不动已有值；显式值才落库。
    # 空串按「未配置」归一为 NULL（=回落 same_day_bar）。
    if getattr(req, "liquidity_caliber", None) is not None:
        _lc = req.liquidity_caliber or None
        p.liquidity_caliber = _lc
    # 自适应滑点分母口径：None=未携带 → 不动已有值；显式值才落库。
    if getattr(req, "slippage_caliber", None) is not None:
        p.slippage_caliber = req.slippage_caliber or None
    # 每日参与率 + 跨日累积（2026-12-23，默认关闭）：请求未携带 → 不动已有值；
    # 显式 False/0 是合法配置（关闭），必须原样落库而不是当成「未携带」。
    for _name in ("daily_participation_enabled", "daily_participation_ratio",
                  "participation_bar_share", "participation_bar_volume_factor",
                  "intraday_granularity",
                  "participation_max_days", "participation_min_slice_amount",
                  "participation_zero_volume_policy"):
        if _field_sent(req, _name) and getattr(req, _name, None) is not None:
            setattr(p, _name, getattr(req, _name))
    # 层 1 sqrt 容量模型可选参数（None=未携带→不动已有值；显式值按值落库）
    from core.engine.capacity import CAPACITY_PARAM_FIELDS
    for _name in CAPACITY_PARAM_FIELDS:
        if _field_sent(req, _name):
            setattr(p, _name, getattr(req, _name, None))
    # W2 仓位模型 + 现金管理（请求携带默认值，按值落库）
    if getattr(req, "position_sizing", None) is not None:
        p.position_sizing = req.position_sizing
    # 日内亏损分母口径（equity=昨收净值，默认；initial=初始资金）
    if getattr(req, "daily_loss_basis", None) is not None:
        p.daily_loss_basis = req.daily_loss_basis
    if getattr(req, "cash_enhance_enabled", None) is not None:
        p.cash_enhance_enabled = req.cash_enhance_enabled
    # 阈值：None=请求未携带（编辑不动已有值）——与相邻开关/价格约束收视口径一致。
    # 原实现无条件赋值：前端开关关闭时字段被 showIf 隐藏不进 payload → 阈值被清 NULL，
    # 而 cash_enhance_enabled 仍为 True，净值闸/仓位闸永久失效（界面看不出来）。
    if getattr(req, "cash_enhance_equity_threshold", None) is not None:
        p.cash_enhance_equity_threshold = req.cash_enhance_equity_threshold
    if getattr(req, "cash_enhance_position_ratio_threshold", None) is not None:
        p.cash_enhance_position_ratio_threshold = (
            req.cash_enhance_position_ratio_threshold)
    # W3 容量上限（可选，None=不设上限）。前端只在「仓位模型=dynamic」时携带该字段，
    # 切到 fixed 保存时字段缺失——此时必须保留已有值，否则再切回 dynamic 上限已被清空。
    if _field_sent(req, "equity_cap"):
        p.equity_cap = getattr(req, "equity_cap", None)
    # 实盘单票上限 / 现金下限（NULL=不限制）：显式携带才落库，未携带不动；0 归一为 NULL
    for _k in ("max_single_position_pct", "min_cash_reserve_pct"):
        if _field_sent(req, _k):
            _v = getattr(req, _k, None)
            setattr(p, _k, None if not _v else _v)
    # 资金池目标仓位上限（组合级）：显式携带才落库；0/None 归一为 NULL（=默认 0.95）
    if _field_sent(req, "target_utilization"):
        _v = getattr(req, "target_utilization", None)
        p.target_utilization = None if not _v else _v
    # 市场多空门控（2026-11-18）：None=请求未携带 → 不动已有值（与相邻开关口径一致，
    # 前端隐藏字段不 put 时不会把已有配置清掉）
    if getattr(req, "market_gate_enabled", None) is not None:
        p.market_gate_enabled = bool(req.market_gate_enabled)
    if getattr(req, "market_gate_engine", None) is not None:
        p.market_gate_engine = req.market_gate_engine
    if getattr(req, "market_gate_formula_name", None) is not None:
        p.market_gate_formula_name = req.market_gate_formula_name or None
    # E3 门控维度扩展：None=请求未携带 → 不动已有值；显式空列表/0 是合法配置
    if _field_sent(req, "market_gate_indices"):
        codes = parse_gate_indices(getattr(req, "market_gate_indices", None))
        if len(codes) > MAX_GATE_INDICES:
            raise ValueError("market_gate_indices 最多 %d 个指数" % MAX_GATE_INDICES)
        bad = [c for c in codes if not _GATE_INDEX_RE.match(c)]
        if bad:
            raise ValueError(
                "market_gate_indices 代码格式需为 XXXXXX.XX：%s" % ", ".join(bad))
        p.market_gate_indices = (
            json.dumps(codes, ensure_ascii=False) if codes else None)
    if getattr(req, "market_gate_vote_mode", None) is not None:
        mode = str(req.market_gate_vote_mode).strip().lower()
        if mode not in ("any", "majority", "all"):
            raise ValueError("market_gate_vote_mode 需为 any/majority/all")
        p.market_gate_vote_mode = mode
    if getattr(req, "market_gate_strength_threshold", None) is not None:
        threshold = int(req.market_gate_strength_threshold)
        if not (0 <= threshold <= 100):
            raise ValueError("market_gate_strength_threshold 需在 [0, 100]")
        p.market_gate_strength_threshold = threshold
    if getattr(req, "market_gate_bear_reduce_ratio", None) is not None:
        ratio = float(req.market_gate_bear_reduce_ratio)
        if not (0 <= ratio <= 1):
            raise ValueError("market_gate_bear_reduce_ratio 需在 [0, 1]")
        p.market_gate_bear_reduce_ratio = ratio
    # 公司行为（2026-11-18，J1/J2）：None=请求未携带 → 不动已有值（前端隐藏字段
    # 不提交时不会把已有配置清掉）；显式 False/0 是合法配置，按值落库。
    if getattr(req, "corporate_actions_enabled", None) is not None:
        p.corporate_actions_enabled = bool(req.corporate_actions_enabled)
    if getattr(req, "dividend_reinvest_enabled", None) is not None:
        p.dividend_reinvest_enabled = bool(req.dividend_reinvest_enabled)
    if getattr(req, "suspension_dispose_days", None) is not None:
        p.suspension_dispose_days = max(0, int(req.suspension_dispose_days))
    if getattr(req, "delist_force_close_enabled", None) is not None:
        p.delist_force_close_enabled = bool(req.delist_force_close_enabled)
    # 时点股票池（2026-11-18，J7）：None=请求未携带 → 不动已有值；显式 False 合法
    if getattr(req, "pool_pit_enabled", None) is not None:
        p.pool_pit_enabled = bool(req.pool_pit_enabled)
    if getattr(req, "breaker_action", None) is not None:
        action = str(req.breaker_action).strip().lower()
        if action not in ("notify", "halt", "half", "liquidate"):
            raise ValueError("breaker_action 需为 notify/halt/half/liquidate")
        p.breaker_action = action
    # A2 跨组合下单优先级：显式值才改（-1000..1000，防脏值影响排序）
    if getattr(req, "priority", None) is not None:
        try:
            prio = int(req.priority)
        except (TypeError, ValueError):
            raise ValueError("priority 需为整数")
        if not (-1000 <= prio <= 1000):
            raise ValueError("priority 需在 [-1000, 1000]")
        p.priority = prio


def _create_strategies_two_step(db: Session, pid: int, strategies: list) -> None:
    """两步 commit：先 insert 全部子策略拿 id，再 UPDATE master_strategy_id。
    master_strategy_id: 0..N = 本批索引；正整数 = 已存在 id（保留）；None = 无。"""
    # 第一步：insert 全部，master_strategy_id 暂置 None
    inserted: list[Strategy] = []
    for s in strategies:
        strat = Strategy(
            portfolio_id=pid, name=s.name, formula_id=s.formula_id,
            period=s.period, role=s.role, master_strategy_id=None,
            capital_ratio=s.capital_ratio, max_positions=s.max_positions,
            single_open_ratio=s.single_open_ratio,
            stop_loss_ratio=s.stop_loss_ratio, take_profit_ratio=s.take_profit_ratio,
            trailing_stop_ratio=s.trailing_stop_ratio,
            add_position_threshold=s.add_position_threshold, max_add_count=s.max_add_count,
            add_position_ratio=s.add_position_ratio, reduce_position_ratio=s.reduce_position_ratio,
            stock_pool_id=s.stock_pool_id, slave_exit_mode=s.slave_exit_mode,
            rotation_enabled=getattr(s, "rotation_enabled", False),
            rotation_momentum_bars=getattr(s, "rotation_momentum_bars", 20),
            rotation_hysteresis=getattr(s, "rotation_hysteresis", 0.05),
            regime_filter_enabled=getattr(s, "regime_filter_enabled", False),
            trend_trailing_stop_ratio=getattr(s, "trend_trailing_stop_ratio", None),
            trend_max_positions=getattr(s, "trend_max_positions", None),
            market_gate_mode=getattr(s, "market_gate_mode", "inherit") or "inherit",
            exposure_cap_enabled=getattr(s, "exposure_cap_enabled", False),
            max_order_amount=getattr(s, "max_order_amount", None),
            max_order_pct_equity=getattr(s, "max_order_pct_equity", None),
            unlimited_equal_weight_enabled=bool(
                getattr(s, "unlimited_equal_weight_enabled", False)),
            single_position_cap_pct=getattr(s, "single_position_cap_pct", 0.10),
            single_position_cap_enforcement=(
                getattr(s, "single_position_cap_enforcement", None) or "alert"),
            equal_weight_min_position_amount=getattr(
                s, "equal_weight_min_position_amount", 2000.0),
            equal_weight_batch_version=(
                getattr(s, "equal_weight_batch_version", None) or "eqw_v1"),
            requote_enabled=getattr(s, "requote_enabled", False),
            requote_max_attempts=getattr(s, "requote_max_attempts", 2),
            requote_price_mode=getattr(s, "requote_price_mode", None) or "tick",
            requote_max_slippage_ticks=getattr(s, "requote_max_slippage_ticks", 5) or 5,
            risk_chase_ticks=int(getattr(s, "risk_chase_ticks", 0) or 0),
            risk_chase_max_attempts=int(
                getattr(s, "risk_chase_max_attempts", 0) or 0),
            split_order_enabled=getattr(s, "split_order_enabled", False),
            split_order_threshold=getattr(s, "split_order_threshold", 500000.0),
            split_order_count=getattr(s, "split_order_count", None),
            split_order_min_qty=getattr(s, "split_order_min_qty", None),
            split_order_interval_seconds=getattr(s, "split_order_interval_seconds", None),
            split_order_interval_jitter=getattr(s, "split_order_interval_jitter", False),
            split_order_volume_pct=getattr(s, "split_order_volume_pct", None),
            risk_timing=getattr(s, "risk_timing", None) or "next_day",
            reversal_disposition=(
                getattr(s, "reversal_disposition", None) or "close_next_open"),
            signal_frequency=getattr(s, "signal_frequency", None),
            signal_at=getattr(s, "signal_at", None),
            signal_weekday=getattr(s, "signal_weekday", None),
            signal_data_end=getattr(s, "signal_data_end", None),
            # A（2026-12-25）：风控评估周期集合（NULL = 跟随 period）
            risk_eval_periods=getattr(s, "risk_eval_periods", None),
        )
        db.add(strat)
        inserted.append(strat)
    db.flush()  # 拿到所有 inserted[i].id
    # 第二步：UPDATE master_strategy_id
    for s, strat in zip(strategies, inserted):
        if s.role == "slave" and s.master_strategy_id is not None:
            if s.master_strategy_id >= 0:
                # 本批索引
                strat.master_strategy_id = inserted[s.master_strategy_id].id
            # 负整数（已存在 id）保留为 None 本次不支持，编辑场景由 PUT 走全量替换


# ===========================================================================
# 组合 CRUD
# ===========================================================================
def list_portfolios(db: Session) -> list[dict]:
    items = db.query(PortfolioStrategy).order_by(PortfolioStrategy.id).all()
    # 指增卫星绑定一次性批量查全量再按组合分组（不随组合数放大查询次数）
    satellites = satellite_bindings(db)
    return [
        serialize_portfolio(db, p, satellites.get(p.id, [])) for p in items
    ]


def get_portfolio(db: Session, pid: int) -> dict | None:
    """返回组合详情或 None（不存在）。"""
    p = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
    if p is None:
        return None
    return serialize_portfolio(db, p)


def _apply_equity_cap_mode(pid: int, req) -> None:
    """组合 JSON 侧字段（不落表）：仅当请求显式携带 equity_cap_mode 时写入。

    None / "cap" 都归一为默认值（删除键），文件缺失即 cap，与旧行为一致。
    """
    sent = set(getattr(req, "model_fields_set", None) or ())
    if "equity_cap_mode" not in sent:
        return
    portfolio_settings.set_equity_cap_mode(pid, getattr(req, "equity_cap_mode", None))


def _apply_industry_settings(pid: int, req) -> None:
    """组合 JSON 侧行业开关：仅写入请求显式携带且非 None 的键。

    值与默认值相同的键由 ``set_industry_settings`` 自动删除（默认不落盘）。
    """
    values = {}
    for name in portfolio_settings.INDUSTRY_DEFAULTS:
        if not _field_sent(req, name):
            continue
        value = getattr(req, name, None)
        if value is None:
            continue
        values[name] = value
    if values:
        portfolio_settings.set_industry_settings(pid, values)


def _is_index_pool(db: Session, pool_id) -> bool:
    """组合池集合里是否存在指数成分池（tq_index）。

    这类池有成分调整表（stock_pool_memberships），新建/换池时默认开启 PIT；
    自选池、选股池没有历史成分，保持关闭。多池时任一为指数池即开（PIT 按 code
    合并各池区间，天然支持混合）。单池时与改动前逐字一致。
    """
    ids = pool_id if isinstance(pool_id, (list, tuple, set)) else (
        [pool_id] if pool_id else [])
    if not ids:
        return False
    return db.query(StockPool.id).filter(
        StockPool.id.in_(ids), StockPool.source == "tq_index").first() is not None


def create_portfolio(db: Session, req) -> dict:
    """建组合 + 子策略（两步 commit）。req 已校验合法。"""
    p = PortfolioStrategy()
    _apply_portfolio_fields(p, req)
    # 新组合默认开启涨跌停约束（旧组合迁移后 server_default '0' 保持关闭）
    if getattr(req, "price_limit_check_enabled", None) is None:
        p.price_limit_check_enabled = True
    # 新组合日内亏损口径兜底 equity（请求未携带时不依赖 DB server_default）
    if getattr(req, "daily_loss_basis", None) is None:
        p.daily_loss_basis = "equity"
    db.add(p)
    db.flush()
    # 组合多池：显式携带 stock_pool_ids 时落关联表并同步主池；缺省只看单池，
    # 不写关联表 → 存量路径逐字不变。
    if getattr(req, "stock_pool_ids", None) is not None:
        _ids = normalize_pool_ids(req.stock_pool_ids, req.stock_pool_id)
        replace_portfolio_pools(db, p.id, _ids)
    # 指数成分池（含国证系列）默认开启时点股票池：按成分调整表判当日成分，
    # 回测与实盘都不会用「当前成分」回看历史。请求显式传值时以请求为准。
    # 必须在关联表落地后判（多池任一为指数池即开）。
    if (getattr(req, "pool_pit_enabled", None) is None
            and _is_index_pool(db, portfolio_pool_ids(db, p))):
        p.pool_pit_enabled = True
    _create_strategies_two_step(db, p.id, req.strategies)
    db.commit()
    db.refresh(p)
    pid = p.id
    _apply_equity_cap_mode(pid, req)
    _apply_industry_settings(pid, req)
    return serialize_portfolio(db, p)


def update_portfolio(db: Session, pid: int, req) -> dict | None:
    """更新组合字段（name/资金/费率/风控等），不动子策略。None=不存在。req 已校验合法。

    子策略不在此全量替换：前端编辑弹窗只发 strategies: []（全量替换曾把子策略
    清空，2026-09 实测）；且删旧建新会换 strategy id，破坏 backtest_trades 等历史
    引用。子策略增删改走独立端点 POST/PUT/DELETE /api/portfolios/{pid}/strategies。
    req.strategies 在此被忽略（前端编辑弹窗恒传 []）。
    """
    p = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
    if p is None:
        return None
    _apply_portfolio_fields(p, req)
    # 组合多池：显式携带才替换；未携带（老前端/局部编辑）保持既有池集合。
    if getattr(req, "stock_pool_ids", None) is not None:
        _ids = normalize_pool_ids(req.stock_pool_ids, req.stock_pool_id)
        replace_portfolio_pools(db, p.id, _ids)
    # 换到指数成分池且未显式设置 PIT 时自动打开（与新建组合同规则）
    if (getattr(req, "pool_pit_enabled", None) is None
            and "stock_pool_id" in (getattr(req, "model_fields_set", ()) or ())
            and _is_index_pool(db, portfolio_pool_ids(db, p))):
        p.pool_pit_enabled = True
    db.commit()
    db.refresh(p)
    _apply_equity_cap_mode(pid, req)
    _apply_industry_settings(pid, req)
    return serialize_portfolio(db, p)


def delete_portfolio(db: Session, pid: int) -> bool:
    """删组合（Strategy 随 ondelete=CASCADE 删）。

    False=不存在；被回测记录/实盘 session 引用时 ondelete=RESTRICT 抛 IntegrityError（路由 catch→409）。

    删除前先解除组合内子策略的主从自引用（strategies.master_strategy_id 亦为 RESTRICT）：
    否则级联删子策略时先删 master 会因仍被 slave 引用触发 IntegrityError，被路由误报为
    "被回测记录或实盘 session 引用"。master_strategy_id 只可能指向同组合策略，故置空安全。
    """
    p = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
    if p is None:
        return False
    db.query(Strategy).filter(Strategy.portfolio_id == pid).update(
        {Strategy.master_strategy_id: None}, synchronize_session=False
    )
    db.delete(p)
    db.commit()
    portfolio_settings.delete_portfolio_settings(pid)
    return True


# ===========================================================================
# 独立子策略 CRUD
# ===========================================================================
def _apply_strategy_fields(s: Strategy, req, is_update: bool = False) -> None:
    s.name = req.name
    s.formula_id = req.formula_id
    s.period = req.period
    s.role = req.role
    s.master_strategy_id = req.master_strategy_id
    s.capital_ratio = req.capital_ratio
    s.max_positions = req.max_positions
    s.single_open_ratio = req.single_open_ratio
    s.stop_loss_ratio = req.stop_loss_ratio
    s.take_profit_ratio = req.take_profit_ratio
    s.trailing_stop_ratio = req.trailing_stop_ratio
    s.add_position_threshold = req.add_position_threshold
    s.max_add_count = req.max_add_count
    s.add_position_ratio = req.add_position_ratio
    s.reduce_position_ratio = req.reduce_position_ratio
    s.stock_pool_id = req.stock_pool_id
    s.slave_exit_mode = req.slave_exit_mode
    # B4/B5 可选增强（默认关；缺省字段回落默认，保持旧请求行为不变）
    # 编辑路径：前端在开关关闭时用 showIf 隐藏子参数、不进 payload——这里若用
    # 模型默认值（20/0.05）回填，用户自定义的轮动/趋势参数会被静默重置。
    # 故 update 时仅应用请求显式携带（model_fields_set）的键。
    provided = set(getattr(req, "model_fields_set", ()) or ()) if is_update else None

    def _apply_opt(attr: str, default) -> None:
        if provided is not None and attr not in provided:
            return
        setattr(s, attr, getattr(req, attr, default))

    def _apply_opt_defaulted(attr: str, fallback) -> None:
        """同 _apply_opt，但空值（None/""/0）回落 fallback（仅作用于应用那一刻）。"""
        if provided is not None and attr not in provided:
            return
        setattr(s, attr, getattr(req, attr, None) or fallback)

    _apply_opt("rotation_enabled", False)
    _apply_opt("rotation_momentum_bars", 20)
    _apply_opt("rotation_hysteresis", 0.05)
    _apply_opt("regime_filter_enabled", False)
    _apply_opt("trend_trailing_stop_ratio", None)
    _apply_opt("trend_max_positions", None)
    # E3 策略级门控覆盖（inherit/off/on；缺省字段回落 inherit，旧请求行为不变）
    _mode = getattr(req, "market_gate_mode", None)
    if _mode is not None:
        _mode = str(_mode).strip().lower()
        if _mode not in ("inherit", "off", "on"):
            raise ValueError("market_gate_mode 需为 inherit/off/on")
    s.market_gate_mode = _mode or "inherit"
    # #3 策略级敞口上限（默认关）/ 单笔金额上限 / 权益比例上限
    # 2026-12-24 统一为「保护型」语义：update 只应用请求**显式携带**
    # （model_fields_set）的键，未携带保留现值。此前这一整段用
    # ``getattr(req, x, default)`` 直接回填模型默认值——编辑弹窗漏传任一字段就会
    # 把用户配置静默重置（与 rotation 等可选参数口径不一致）。新建路径
    # （is_update=False）仍按模型默认值全量落库，行为不变。
    _apply_opt("exposure_cap_enabled", False)
    # 单笔最大买入金额（None=不限）
    _apply_opt("max_order_amount", None)
    # 单笔权益比例上限（None=不限）
    _apply_opt("max_order_pct_equity", None)
    # 不设持仓上限 + 动态等权（默认关）
    _apply_opt("unlimited_equal_weight_enabled", False)
    _apply_opt("single_position_cap_pct", 0.10)
    _apply_opt("single_position_cap_enforcement", "alert")
    _apply_opt("equal_weight_min_position_amount", 2000.0)
    _apply_opt("equal_weight_batch_version", "eqw_v1")
    # 实盘执行配置（批次1）：重下/拆单/风控时点，同上走保护型语义
    _apply_opt("requote_enabled", False)
    _apply_opt("requote_max_attempts", 2)
    # 风控卖单追价（2026-11-25）：None=沿用默认（0/0=关闭，不让价也不重下）
    _apply_opt("risk_chase_ticks", None)
    _apply_opt("risk_chase_max_attempts", None)
    if s.risk_chase_ticks is None:
        s.risk_chase_ticks = 0
    if s.risk_chase_max_attempts is None:
        s.risk_chase_max_attempts = 0
    _apply_opt("split_order_enabled", False)
    _apply_opt("split_order_threshold", 500000.0)
    # H3/H4：None 表示沿用默认推导（切片笔数/最小量/间隔/量比）
    _apply_opt("split_order_count", None)
    _apply_opt("split_order_min_qty", None)
    _apply_opt("split_order_interval_seconds", None)
    _apply_opt("split_order_interval_jitter", False)
    _apply_opt("split_order_volume_pct", None)
    # 追价价源/滑点上限/风控时点/反转处置：显式携带空值才回落保守默认
    _apply_opt_defaulted("requote_price_mode", "tick")
    _apply_opt_defaulted("requote_max_slippage_ticks", 5)
    _apply_opt_defaulted("risk_timing", "next_day")
    _apply_opt_defaulted("reversal_disposition", "close_next_open")
    # 预警调度（None=按周期默认推导）
    _apply_opt("signal_frequency", None)
    _apply_opt("signal_at", None)
    _apply_opt("signal_weekday", None)
    _apply_opt("signal_data_end", None)
    # 风控评估周期集合（A，2026-12-25）：None/空 = 跟随 period。落库前归一
    # （去空白/去重/剔非法 token），保证前端回显与引擎解析同一口径。
    _apply_opt("risk_eval_periods", None)
    _raw_eval = getattr(s, "risk_eval_periods", None)
    if _raw_eval is not None:
        s.risk_eval_periods = ",".join(parse_risk_eval_periods(_raw_eval)) or None


def portfolio_exists(db: Session, pid: int) -> bool:
    """组合是否存在（路由层 404 校验用）。"""
    return db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first() is not None


def list_strategies(db: Session, pid: int) -> list[dict]:
    """列出组合下子策略（调用方应先 portfolio_exists 判 404）。"""
    items = db.query(Strategy).filter(Strategy.portfolio_id == pid).order_by(Strategy.id).all()
    fids = {s.formula_id for s in items if s.formula_id}
    formulas = {
        f.id: f for f in db.query(Formula).filter(Formula.id.in_(fids)).all()
    } if fids else {}
    return [serialize_strategy(s, formulas.get(s.formula_id)) for s in items]


def _formula_of(db: Session, formula_id) -> object | None:
    """按 id 取公式行（序列化带出公式名/信号来源用）。"""
    if not formula_id:
        return None
    return db.query(Formula).filter(Formula.id == formula_id).first()


def create_strategy(db: Session, pid: int, req) -> dict:
    """建单个子策略。req 已校验合法，组合已确认存在。"""
    s = Strategy(portfolio_id=pid)
    _apply_strategy_fields(s, req)
    db.add(s)
    db.commit()
    db.refresh(s)
    return serialize_strategy(s, _formula_of(db, s.formula_id))


def get_strategy(db: Session, pid: int, sid: int) -> Strategy | None:
    """查子策略（路由层 404 校验 + delete 主从检查用）。"""
    return db.query(Strategy).filter(Strategy.id == sid, Strategy.portfolio_id == pid).first()


def update_strategy(db: Session, pid: int, sid: int, req) -> dict | None:
    """更新单个子策略。None=不存在。req 已校验合法。"""
    s = db.query(Strategy).filter(Strategy.id == sid, Strategy.portfolio_id == pid).first()
    if s is None:
        return None
    _apply_strategy_fields(s, req, is_update=True)
    db.commit()
    db.refresh(s)
    return serialize_strategy(s, _formula_of(db, s.formula_id))


def delete_strategy(db: Session, pid: int, sid: int) -> bool:
    """删子策略。

    False=不存在；被回测/实盘交易记录引用时 strategy_id FK RESTRICT 抛 IntegrityError
    （路由 catch→400）。master 的 slave 引用计数检查由路由层做（业务规则 400）。
    """
    s = db.query(Strategy).filter(Strategy.id == sid, Strategy.portfolio_id == pid).first()
    if s is None:
        return False
    db.delete(s)
    db.commit()
    return True


def count_slave_strategies(db: Session, master_sid: int) -> int:
    """统计指向 master_sid 的 slave 数量（路由删 master 前 400 校验用）。"""
    return db.query(Strategy).filter(Strategy.master_strategy_id == master_sid).count()
