"""Portfolio 组装工具（回测/实盘共用）。

从 DB 的 PortfolioStrategy + Strategy + FormulaSignal 行组装引擎层 Portfolio 对象。
回测（BacktestEngine）与实盘（LiveEngine）共用此逻辑，保证两路持仓/风控/信号配置一致。
"""
from decimal import Decimal
from typing import List, Optional

from sqlalchemy.orm import Session

from core.models import PortfolioStrategy, Strategy, FormulaSignal, StockPoolStock
from core.engine.portfolio import Portfolio
from core.engine.strategy_context import StrategyContext
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from tq_iquant_shared.constants import SignalType

import logging

logger = logging.getLogger(__name__)


def signal_type_from_str(s: str) -> SignalType:
    """字符串信号类型 → SignalType 枚举（DB 存字符串，引擎用枚举）。"""
    for st in SignalType:
        if st.value == s:
            return st
    raise ValueError("unknown signal_type: %s" % s)


def assemble_portfolio(
    ps: PortfolioStrategy, strategies: List[Strategy], db: Session,
    initial_capital_override=None,
    sell_scope: str = "full",
    enable_manual_recovery: bool = True,
    signal_universe: Optional[set] = None,
) -> Portfolio:
    """组装 Portfolio + 各 StrategyContext（信号配置 + 策略风控）。

    cost_params 来自组合表，供 SimulatedDispatcher（回测）透传成本参数；
    实盘 HttpBridgeDispatcher 不用 cost_params（真实成本从 /deals 回报取），
    但 Portfolio 仍持有以备恢复/评估时记账。

    initial_capital_override（实盘资金基准，可选，**账户总资产口径**）：非 None 时
    覆盖组合表的 initial_capital 起账——实盘资金与组合配置不一致时，让全部比率型
    配置（资金占比/单仓/敞口/熔断分母）等比缩放。实盘启动后继承持仓的市值由
    LiveEngine 从起账现金中扣除（见 _import_external_positions），避免与基准双计；
    回测调用点不传（无继承持仓），行为不变。

    enable_manual_recovery：实盘 True（累计 3 次熔断转手动）；回测 False
    （无人工恢复入口，避免永久停机，由 run_backtest 调用点显式传入）。
    """
    initial_capital = (
        Decimal(str(initial_capital_override))
        if initial_capital_override is not None
        else Decimal(str(ps.initial_capital))
    )
    pm = PortfolioRiskManager(
        max_drawdown=Decimal(str(ps.max_drawdown)),
        daily_loss_limit=Decimal(str(ps.daily_loss_limit)),
        # D4（2026-11-18）：熔断/日亏处置动作，默认 halt（仅停开仓）
        breaker_action=getattr(ps, "breaker_action", None) or "halt",
        enable_manual_recovery=enable_manual_recovery,
    )
    # 日内亏损熔断分母：equity（默认）=上一交易日收盘净值；initial=初始资金（旧口径）。
    # 回测/实盘共用，故口径在此统一注入。
    pm.daily_loss_on_equity_enabled = (
        (getattr(ps, "daily_loss_basis", None) or "equity") != "initial"
    )
    port = Portfolio(
        portfolio_id=ps.id,
        initial_capital=initial_capital,
        risk_manager=pm,
        position_sizing=getattr(ps, "position_sizing", None) or "dynamic",
        cost_params={
            "min_commission": Decimal(str(ps.min_commission)),
            "buy_commission_rate": Decimal(str(ps.buy_commission_rate)),
            "sell_commission_rate": Decimal(str(ps.sell_commission_rate)),
            "stamp_duty_rate": Decimal(str(ps.stamp_duty_rate)),
            # 过户费（双向，2026-11-11）：缺键会让 SimulatedDispatcher 恒用构造默认
            # 0.00001，用户把组合费率置 0 不生效；资金预留 setter 也读同一键。
            "transfer_fee_rate": Decimal(str(
                ps.transfer_fee_rate
                if getattr(ps, "transfer_fee_rate", None) is not None else 0.00001)),
            "slippage": Decimal(str(ps.slippage)),
        },
    )
    # #1 涨跌停约束（默认开；仅回测成交步生效）
    port.price_limit_check_enabled = bool(getattr(ps, "price_limit_check_enabled", True))
    # 卖出范围口径（实盘读 config.tq_trade.live_sell_scope；回测调用点不传 → full，
    # 回测持仓全部来自平台成交，两种口径结果等价，行为不变）
    port.sell_scope = sell_scope if sell_scope in ("full", "platform_only") else "full"
    # 组合级 max_holdings / trading_session（历史死配置首次接线，回测/实盘共用生效）
    port.max_holdings = int(getattr(ps, "max_holdings", 0) or 0)
    port.trading_session = getattr(ps, "trading_session", None) or "full"
    # A2 跨组合下单优先级（默认 0；回测/实盘共用）
    try:
        port.priority = int(getattr(ps, "priority", 0) or 0)
    except (TypeError, ValueError):
        port.priority = 0
    # 风控冷静期（默认 1=风控卖出当日不再买回、次日恢复；0=关闭）：回测/实盘共用
    _cooldown = getattr(ps, "risk_cooldown_days", None)
    port.risk_cooldown_days = 1 if _cooldown is None else max(0, int(_cooldown))
    # E3 空头减仓档（默认 0=关闭；>0 时空头连续段内每只持仓减一次）：回测/实盘共用
    try:
        port.gate_bear_reduce_ratio = Decimal(
            str(getattr(ps, "market_gate_bear_reduce_ratio", 0) or 0))
    except (TypeError, ValueError):
        port.gate_bear_reduce_ratio = Decimal("0")
    # #2 成交量/流动性约束（可选，默认关）
    port.volume_limit_enabled = bool(getattr(ps, "volume_limit_enabled", False))
    _vol_ratio = getattr(ps, "volume_limit_ratio", None)
    if _vol_ratio is not None:
        port.volume_limit_ratio = Decimal(str(_vol_ratio))
    # 分钟级单次可下单量（实盘专用）：NULL=未配置 → 回落到日线占比
    # （现存组合 4%，保持改动前风险偏好；10% 只能显式配置）；0=关闭分钟闸门
    _minute_ratio = getattr(ps, "minute_volume_limit_ratio", None)
    port.minute_volume_limit_ratio = (
        Decimal(str(_minute_ratio)) if _minute_ratio is not None
        else port.volume_limit_ratio)
    # #4 自适应滑点（可选，默认关；仅回测成交步生效）：市场冲击随订单量占比上浮
    port.adaptive_slippage_enabled = bool(getattr(ps, "adaptive_slippage_enabled", False))
    _impact_coef = getattr(ps, "slippage_impact_coef", None)
    if _impact_coef is not None:
        port.slippage_impact_coef = Decimal(str(_impact_coef))
    # 每日参与率 + 跨日累积成交模型（2026-12-23，全部默认关闭）：关闭时引擎不创建
    # book、不读分钟文件，撮合逐位等于改动前行为。字段非法一律回落类默认值。
    port.daily_participation_enabled = bool(
        getattr(ps, "daily_participation_enabled", False))
    _p_ratio = getattr(ps, "daily_participation_ratio", None)
    if _p_ratio is not None:
        port.daily_participation_ratio = Decimal(str(_p_ratio))
    _p_gran = str(getattr(ps, "intraday_granularity", None) or "5m").lower()
    port.intraday_granularity = _p_gran if _p_gran in ("1m", "5m") else "5m"
    _p_days = getattr(ps, "participation_max_days", None)
    if _p_days is not None:
        try:
            port.participation_max_days = max(int(_p_days), 0)
        except (TypeError, ValueError):
            port.participation_max_days = 2
    _p_min = getattr(ps, "participation_min_slice_amount", None)
    if _p_min is not None:
        port.participation_min_slice_amount = Decimal(str(_p_min))
    # v2 分层：单根 bar 最多吃掉「当日剩余额度」的比例（v3 默认 0.4%）
    _p_share = getattr(ps, "participation_bar_share", None)
    if _p_share is not None:
        port.participation_bar_share = Decimal(str(_p_share))
    # v3 物理上限：单切片 ≤ k × 该 bar 自身成交量（默认 1.0；0=关闭）
    _p_kvol = getattr(ps, "participation_bar_volume_factor", None)
    if _p_kvol is not None:
        port.participation_bar_volume_factor = Decimal(str(_p_kvol))
    # W2 现金管理增强（预留触发点，默认关）：仅记决策事件，不产生订单
    port.cash_enhance_enabled = bool(getattr(ps, "cash_enhance_enabled", False))
    _ce_eq = getattr(ps, "cash_enhance_equity_threshold", None)
    port.cash_enhance_equity_threshold = Decimal(str(_ce_eq)) if _ce_eq is not None else None
    _ce_ratio = getattr(ps, "cash_enhance_position_ratio_threshold", None)
    port.cash_enhance_position_ratio_threshold = (
        Decimal(str(_ce_ratio)) if _ce_ratio is not None else None
    )
    # W3 容量上限（可选，默认 None）：dynamic 仓位封顶，防长周期复利开出天文仓位
    _cap = getattr(ps, "equity_cap", None)
    port.equity_cap = Decimal(str(_cap)) if _cap is not None else None
    # 上限处理模式（cap=默认旧行为 / distribute=回测日终出金；组合 JSON 侧配置，
    # 由调用方在装配后按组合读取覆盖，ORM 无该列）
    port.equity_cap_mode = getattr(ps, "equity_cap_mode", None) or "cap"
    # 组合级股票池成分（继承用）：策略 stock_pool_id 为空时回退到此
    from core.services.portfolio_pool_service import portfolio_pool_ids
    portfolio_pool_codes = {
        row.stock_code
        for row in db.query(StockPoolStock).filter(
            StockPoolStock.pool_id.in_(portfolio_pool_ids(db, ps))).all()
    }
    for strat in strategies:
        # PIT 开启时 signal_universe=历史全域，放宽 ctx.stock_pool：当日历史成分
        # （当前已调出）也能通过 get_signal 产生信号；「当日是否在池」由 Portfolio
        # 的 pool_timeline 闸门在下单层精确判定（负向拦截），不构成前视。
        # 默认 None 时行为逐字不变（仍只用当前成分）。
        if signal_universe is not None:
            strategy_pool_codes = set(signal_universe)
        elif strat.stock_pool_id is not None:
            strategy_pool_codes = {
                row.stock_code
                for row in db.query(StockPoolStock).filter_by(pool_id=strat.stock_pool_id).all()
            }
        else:
            strategy_pool_codes = set(portfolio_pool_codes)
        ctx = StrategyContext(
            strategy_id=strat.id,
            period=strat.period,
            capital_ratio=Decimal(str(strat.capital_ratio)),
            max_positions=strat.max_positions,
            single_open_ratio=Decimal(str(strat.single_open_ratio)),
            add_position_threshold=Decimal(str(strat.add_position_threshold)),
            max_add_count=strat.max_add_count,
            add_position_ratio=Decimal(str(strat.add_position_ratio)),
            reduce_position_ratio=Decimal(str(strat.reduce_position_ratio)),
            role=strat.role,
            master_strategy_id=strat.master_strategy_id,
            stock_pool=strategy_pool_codes,
            slave_exit_mode=strat.slave_exit_mode,
            # B4/B5 可选增强（默认关，关闭时行为与原逻辑一致）
            rotation_enabled=bool(getattr(strat, "rotation_enabled", False)),
            rotation_momentum_bars=getattr(strat, "rotation_momentum_bars", None) or 20,
            rotation_hysteresis=Decimal(str(getattr(strat, "rotation_hysteresis", None) or "0.05")),
            regime_filter_enabled=bool(getattr(strat, "regime_filter_enabled", False)),
            trend_trailing_stop_ratio=(
                Decimal(str(strat.trend_trailing_stop_ratio))
                if getattr(strat, "trend_trailing_stop_ratio", None) is not None
                else None
            ),
            trend_max_positions=getattr(strat, "trend_max_positions", None),
            # E3 策略级门控覆盖（默认 inherit=跟随组合）
            market_gate_mode=getattr(strat, "market_gate_mode", None) or "inherit",
            # #3 策略级敞口上限（可选，默认关；回测/实盘成交步生效）
            exposure_cap_enabled=bool(getattr(strat, "exposure_cap_enabled", False)),
            # 单笔最大买入金额（元，可选 None=不限；回测/实盘双端 cap_quantity 生效）
            max_order_amount=(
                Decimal(str(getattr(strat, "max_order_amount", None)))
                if getattr(strat, "max_order_amount", None) is not None
                else None
            ),
            # 单笔权益比例上限（0~1，可选 None=不限）：与上者取小，随净值等比
            max_order_pct_equity=(
                Decimal(str(getattr(strat, "max_order_pct_equity", None)))
                if getattr(strat, "max_order_pct_equity", None) is not None
                else None
            ),
            # 不设持仓上限 + 动态等权（默认关，关闭时行为逐位不变）
            unlimited_equal_weight_enabled=bool(
                getattr(strat, "unlimited_equal_weight_enabled", False)),
            single_position_cap_pct=Decimal(str(
                getattr(strat, "single_position_cap_pct", None)
                if getattr(strat, "single_position_cap_pct", None) is not None
                else "0.10")),
            single_position_cap_enforcement=(
                getattr(strat, "single_position_cap_enforcement", None) or "alert"),
            equal_weight_min_position_amount=Decimal(str(
                getattr(strat, "equal_weight_min_position_amount", None)
                if getattr(strat, "equal_weight_min_position_amount", None)
                is not None else "2000")),
            equal_weight_batch_version=(
                getattr(strat, "equal_weight_batch_version", None) or "eqw_v1"),
            # 实盘执行配置（批次1，默认关/保守默认；关闭时行为与原逻辑一致）
            requote_enabled=bool(getattr(strat, "requote_enabled", False)),
            requote_max_attempts=getattr(strat, "requote_max_attempts", None) or 2,
            requote_price_mode=getattr(strat, "requote_price_mode", None) or "tick",
            requote_max_slippage_ticks=int(
                getattr(strat, "requote_max_slippage_ticks", None) or 5),
            # 风控卖单追价（2026-11-25）：默认 0/0 = 关闭（不让价、不重下），仅风控 SELL 生效
            risk_chase_ticks=int(getattr(strat, "risk_chase_ticks", 0) or 0),
            risk_chase_max_attempts=int(
                getattr(strat, "risk_chase_max_attempts", 0) or 0),
            split_order_enabled=bool(getattr(strat, "split_order_enabled", False)),
            split_order_threshold=Decimal(str(
                getattr(strat, "split_order_threshold", None) or "500000")),
            split_order_count=getattr(strat, "split_order_count", None),
            split_order_min_qty=getattr(strat, "split_order_min_qty", None),
            split_order_interval_seconds=getattr(
                strat, "split_order_interval_seconds", None),
            split_order_interval_jitter=bool(
                getattr(strat, "split_order_interval_jitter", False)),
            split_order_volume_pct=getattr(strat, "split_order_volume_pct", None),
            risk_timing=getattr(strat, "risk_timing", None) or "next_day",
            reversal_disposition=(
                getattr(strat, "reversal_disposition", None) or "close_next_open"),
            signal_frequency=strat.signal_frequency,
            signal_at=strat.signal_at,
            signal_weekday=strat.signal_weekday,
            signal_data_end=strat.signal_data_end,
            # A（2026-12-25）：风控评估周期集合；NULL = 跟随策略周期（等价改动前）
            risk_eval_periods=getattr(strat, "risk_eval_periods", None),
        )
        # 从 formula_signals 表读信号配置
        sigs = db.query(FormulaSignal).filter_by(formula_id=strat.formula_id).all()
        ctx.formula_signals = [
            {
                "signal_name": s.signal_name,
                "signal_type": signal_type_from_str(s.signal_type),
                "trigger_value": s.trigger_value,
            }
            for s in sigs
        ]
        ctx.strategy_risk = StrategyRiskManager(
            stop_loss_ratio=Decimal(str(strat.stop_loss_ratio)),
            take_profit_ratio=Decimal(str(strat.take_profit_ratio)),
            trailing_stop_ratio=Decimal(str(strat.trailing_stop_ratio)),
        )
        port.strategies.append(ctx)
    # 防御性告警：历史脏数据下 slave 池 ⊄ master 池 → 越界股 slave 永远开不了仓。
    # 配置接口已 400 拒绝，此处兜底让运行时可见（不 raise，避免中断回测/实盘）。
    for ctx in port.strategies:
        if ctx.role != "slave" or ctx.master_strategy_id is None:
            continue
        master = next(
            (c for c in port.strategies if c.strategy_id == ctx.master_strategy_id), None
        )
        if master is None:
            continue
        extra = (ctx.stock_pool or set()) - (master.stock_pool or set())
        if extra:
            logger.warning(
                "portfolio %s slave %s 股票池越出 master %s：%d 只（样例 %s），"
                "越界股将无法开仓",
                ps.id, ctx.strategy_id, ctx.master_strategy_id, len(extra),
                sorted(extra)[:5],
            )
    return port
