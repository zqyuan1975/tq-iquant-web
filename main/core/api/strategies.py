"""组合策略管理 CRUD — 组合（PortfolioStrategy）+ 嵌套子策略（Strategy）。

业务逻辑已下沉到 core.services.strategy_service（P1 #9 续块）。
路由层仅剩：HTTP 入口 + pydantic 模型 + VALID_* 校验常量 + _validate_* 纯校验函数
+ 资源校验(404) + IntegrityError→409/400 翻译 + ok/err 包装。

模型无 relationship，子列表用显式二次查询。主从策略自引用（master_strategy_id）
用两步 commit 处理：先 insert 全部子策略拿 id，再 UPDATE master_strategy_id。

前端约定：master_strategy_id=0 表示"指向本批第 0 个子策略"（新建时用临时索引），
非 0 正整数表示已存在的 strategy id（编辑时保留）。后端统一解析为真实 id。
"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import re

from core.api.response import err, ok
from core.db import get_db
from core.engine import period_semantics as period_sem
from core.engine.capacity import validate_capacity_params
from core.engine.industry_gate import INDUSTRY_MODES
from core.engine.portfolio import OPEN_RANK_MODES
from core.models import (
    Formula, FormulaSignal, PortfolioStrategy, Strategy, StockPool,
    StockPoolStock,
)
from core.services.portfolio_pool_service import (
    normalize_pool_ids, validate_pool_ids,
)
from core.services.strategy_service import (
    list_portfolios as _svc_list_portfolios,
    get_portfolio as _svc_get_portfolio,
    create_portfolio as _svc_create_portfolio,
    update_portfolio as _svc_update_portfolio,
    delete_portfolio as _svc_delete_portfolio,
    portfolio_exists as _svc_portfolio_exists,
    list_strategies as _svc_list_strategies,
    create_strategy as _svc_create_strategy,
    get_strategy as _svc_get_strategy,
    update_strategy as _svc_update_strategy,
    delete_strategy as _svc_delete_strategy,
    count_slave_strategies as _svc_count_slave_strategies,
)
from core.services.signal_schedule import validate_signal_config

router = APIRouter(prefix="/api/portfolios", tags=["portfolios"])

# 枚举校验集合（出处：docs/system-plan-draft.md §5.3.2）
# 周期取 TQ 公式支持 ∩ QMT 桥 xtdata 本地读取白名单的交集（open-questions Q4）。
# 实盘三段式（C6）：1m/5m/15m/30m/1h 走桥 BarPoller + 边界分发；1d 走 14:30 快照；
# 1w/1mon 桥端 xtdata 拉不到，走通达信 TQFormula.compute 启动/日终注入（见 live_engine._STARTUP_ONLY_PERIODS）。
# 注意 60h 两端都不认（TQ periodstr error + xtdata 白名单是 1h 不是 60m）。
# VALID_PERIODS 被 test_backtest_data 直接 import 做白名单对齐，必须留路由。
VALID_PERIODS = {"1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mon"}
VALID_ROLES = {"independent", "master", "slave"}  # draft:223
VALID_SLAVE_EXIT_MODES = {"independent", "follow_master"}
VALID_TRADING_SESSIONS = {"full", "am", "pm"}  # draft:499，非 morning/afternoon
VALID_STATUSES = {"active", "archived"}  # draft:500
VALID_POSITION_SIZING = {"dynamic", "fixed"}  # W2 仓位模型：动态净资产/固定名义
VALID_DAILY_LOSS_BASIS = {"equity", "initial"}  # 日内亏损分母：昨收净值（默认）/ 初始资金
VALID_RISK_TIMINGS = {"next_day", "immediate"}  # 实盘风控/信号执行时点（批次1）
# 14:50 反转处置档（规范 3.6）：hold=只标记/告警；close_next_open=次日首根 bar 减出
VALID_REVERSAL_DISPOSITIONS = {"hold", "close_next_open"}
VALID_MARKET_GATE_ENGINES = {"python", "tdx"}  # 市场门控：内置公式 / 客户端公式库


class StrategyItem(BaseModel):
    name: str
    formula_id: int
    period: str
    role: str
    master_strategy_id: int | None = None  # 0=本批第N个；正整数=已存在 id；None=无
    stock_pool_id: int | None = None  # None=继承组合级
    slave_exit_mode: str = "independent"  # independent|follow_master（仅 slave 有意义）
    # 默认值与前端新建弹窗对齐（2026-12-22）：1.0/20/0.05 自洽（20×5%=100%）。
    # add_position_threshold=-1（默认）：ADD 信号跳过「回撤阈值」闸门，任何价都加；
    # 参数扰动（sensitivity）不生成该字段，避免 -1 被当成数值参与扰动。
    # 裁定来源：2026-12-22 本轮核查——保留 -1 为默认，仅在此写明含义与出处。
    capital_ratio: float = 1.0
    max_positions: int = 20
    single_open_ratio: float = 0.05
    stop_loss_ratio: float = 0.05
    take_profit_ratio: float = 0.15
    trailing_stop_ratio: float = 0.03
    add_position_threshold: float = -1
    max_add_count: int = 2
    add_position_ratio: float = 0.1
    reduce_position_ratio: float = 0.3
    # B4 OPEN 择优轮动（默认关）：满槽时强信号轮出最弱持仓换入新信号股
    rotation_enabled: bool = False
    rotation_momentum_bars: int = 20
    rotation_hysteresis: float = 0.05
    # B5 市场状态闸（默认关）：基准周线 bull 态用 trend_* 覆盖参数
    regime_filter_enabled: bool = False
    trend_trailing_stop_ratio: float | None = None
    trend_max_positions: int | None = None
    # E3 策略级门控覆盖（inherit=跟随组合（默认）/off=本策略不受门控/on=组合未开也强制）
    market_gate_mode: str | None = None
    # #3 策略级敞口上限（默认关）：回测 BUY 审批卡策略总持仓市值 ≤ capital_ratio × 初始资金
    exposure_cap_enabled: bool = False
    # 策略级单笔最大买入金额（元，None=不限）：BUY 审批金额超此值缩量到整手股数
    # （回测/实盘双端生效）
    max_order_amount: float | None = None
    # 单笔权益比例上限（0~1，None=不限）：单笔 ≤ 比例 × 策略资金（capital_ratio ×
    # 动态净值，受 equity_cap 封顶），与 max_order_amount 取小 → 「随净值等比」档
    max_order_pct_equity: float | None = None
    # 不设持仓上限 + 动态等权（默认关）：开启后跳过 max_positions /
    # trend_max_positions / 组合 max_holdings 三闸，按执行批次可用现金等权定量
    unlimited_equal_weight_enabled: bool = False
    single_position_cap_pct: float = 0.10
    single_position_cap_enforcement: str = "alert"
    equal_weight_min_position_amount: float = 2000.0
    equal_weight_batch_version: str = "eqw_v1"
    # 实盘执行配置（批次1，默认关/保守默认）
    requote_enabled: bool = False
    requote_max_attempts: int = 2
    # H4 自适应追价：tick=固定一档（默认）/ adaptive=按最新价追
    requote_price_mode: str = "tick"
    requote_max_slippage_ticks: int = 5
    # 风控卖单追价（仅 STOP_LOSS/TAKE_PROFIT/TRAILING_STOP 的 SELL）
    risk_chase_ticks: int | None = None
    risk_chase_max_attempts: int | None = None
    split_order_enabled: bool = False
    split_order_threshold: float = 500000.0
    # H3 切片增强（None/0 = 按阈值默认推导）
    split_order_count: int | None = None
    split_order_min_qty: int | None = None
    split_order_interval_seconds: float | None = None
    split_order_interval_jitter: bool = False
    split_order_volume_pct: float | None = None
    risk_timing: str = "next_day"
    reversal_disposition: str = "close_next_open"
    signal_frequency: str | None = None
    signal_at: str | None = None
    signal_weekday: int | None = None
    signal_data_end: str | None = None
    # 风控评估周期集合（A，2026-12-25）：逗号分隔周期串，None/空 = 跟随 period
    # （= 改动前「只在策略自身周期评估风控」）；设 5m/1m 时风控更敏感，与日线口径
    # 不可比。信号周期（period）不受影响。
    risk_eval_periods: str | None = None


class PortfolioCreate(BaseModel):
    name: str
    stock_pool_id: int
    # 组合多股票池（2026-12-17）：完整池集合；None/缺省 = 仅 stock_pool_id（旧行为）。
    # 提交时第一项同步进 stock_pool_id，保证只看主池的旧代码拿到有效池。
    stock_pool_ids: list[int] | None = None
    benchmark_index: str = "000001.SH"
    # 市场多空门控（2026-11-18）：基准指数空头状态禁止开仓/加仓，持仓不强平。
    # None=请求未携带（编辑不动已有值 / 新建落默认 False）。
    market_gate_enabled: bool | None = None
    # 计算通道：python=内置公式（默认）/ tdx=客户端公式库按名求值。None=不动。
    market_gate_engine: str | None = None
    # tdx 通道公式名（空串或 None = 用内核默认 TQGATE）
    market_gate_formula_name: str | None = None
    # E3 门控维度扩展（2026-11-18）：None=请求未携带（编辑不动已有值）。
    # 多指数投票（空列表=仅 benchmark_index）/ 投票模式 / 强度门槛 / 空头减仓比例
    market_gate_indices: list[str] | None = None
    market_gate_vote_mode: str | None = None
    market_gate_strength_threshold: int | None = None
    market_gate_bear_reduce_ratio: float | None = None
    # 行业门控（2026-11-22，组合 JSON 侧配置，全部默认关闭）：
    # None=请求未携带（编辑不动已有值）；"off" / relief / strict 三态模式。
    industry_gate_mode: str | None = None
    industry_rank_enabled: bool | None = None
    industry_max_per_industry: int | None = None
    industry_weight_enabled: bool | None = None
    industry_overbought_block: bool | None = None
    industry_trail_tighten_enabled: bool | None = None
    industry_trail_tighten_ratio: float | None = None
    industry_bear_reduce_ratio: float | None = None
    industry_divergence_hint: bool | None = None
    # 开仓名额分配口径（P0，2026-12-07，组合 JSON 侧配置）：
    # code_order=代码升序（默认，旧行为）/ random=固定种子打散 / industry=行业强弱 /
    # signal_strength=信号持续天数优先（行业作次级仲裁）。
    # None=请求未携带（编辑不动已有值）。
    open_rank_mode: str | None = None
    open_rank_seed: int | None = None
    # 公司行为（2026-11-18，J1/J2）：手工事件表总开关与处置档位，全部默认关。
    # None=请求未携带（编辑不动已有值 / 新建落默认 False/0）。
    corporate_actions_enabled: bool | None = None
    dividend_reinvest_enabled: bool | None = None
    suspension_dispose_days: int | None = None
    delist_force_close_enabled: bool | None = None
    # 时点股票池（2026-11-18，J7）：按 stock_pool_memberships 生效区间判定成分，
    # 只拦开仓/加仓。None=请求未携带（编辑不动已有值 / 新建落默认 False）。
    pool_pit_enabled: bool | None = None
    # D4（2026-11-18）：熔断处置动作 notify/halt/half/liquidate（None=不改）
    breaker_action: str | None = None
    # A2（2026-11-18）：跨组合下单优先级，数值越大越先处理（None=不改/默认 0）
    priority: int | None = None
    initial_capital: float = 2000000
    max_drawdown: float = 0.2
    daily_loss_limit: float = 0.05
    max_holdings: int = 20  # 与子策略默认 max_positions=20 对齐
    min_commission: float = 5
    buy_commission_rate: float = 0.00025
    sell_commission_rate: float = 0.00025
    stamp_duty_rate: float = 0.0005
    # 过户费（双向，默认 A 股现行 0.001%/边）；None=请求未填 → 落默认，显式 0 原样落库
    transfer_fee_rate: float | None = 0.00001
    slippage: float = 0.002
    # 风控冷静期（默认 1）：止损/止盈/移动止损成交后 N 个交易日内禁止新开仓
    # （当日算第 1 天）；0=关闭。None=请求未携带 → 新建落默认 1 / 编辑不动已有值。
    risk_cooldown_days: int | None = None
    trading_session: str = "full"
    # #1 涨跌停校验（回测成交 + 实盘下单前置）：None=新建默认开启/编辑不动；显式 bool=按值设置
    price_limit_check_enabled: bool | None = None
    # #2 成交量/流动性约束（回测，默认开，2026-12-22 与前端/ORM 对齐）：
    # 默认 enabled=True、ratio=0.05；请求未携带（model_fields_set 不含）时编辑
    # 不动已有值，新建由 ORM 默认兜底。
    volume_limit_enabled: bool | None = True
    volume_limit_ratio: float | None = 0.05
    # 分钟级单次可下单量（实盘，2026-11-19）：组合级默认 0.04（与前端/ORM 一致）。
    # 引擎类默认 0.04（``Portfolio.minute_volume_limit_ratio``）；NULL=未配置 →
    # 回落 ``volume_limit_ratio``；0=关闭分钟闸门（只保留日线口径）。
    # 原注释「NULL→引擎默认 0.10」已过时（2026-12-22 核对实际代码后修正）。
    minute_volume_limit_ratio: float | None = 0.04
    # #4 自适应滑点（回测，默认开，2026-12-22 对齐）：默认 True，冲击系数 0.10。
    adaptive_slippage_enabled: bool | None = True
    slippage_impact_coef: float | None = None
    # 回测流动性口径（组合级默认）：None=同旧行为 same_day_bar（成交当根 bar 量，
    # 含当日）；prev5d_avg=前 5 个交易日日均量（严格不含当日）。回测弹窗 run 级
    # 显式选择优先于本字段。
    liquidity_caliber: str | None = None
    # 自适应滑点的分母口径（组合级默认，2026-12-05）：None=同旧行为
    # same_day_bar（成交当根 bar 全天量，日线含当日）；prev5d_avg=前 5 个
    # 交易日日均量（严格不含当日）。回测弹窗 run 级显式选择优先于本字段。
    slippage_caliber: str | None = None
    # 每日参与率 + 跨日累积成交模型（2026-12-23，全部默认关闭）：None=请求未携带
    # （编辑不动已有值，新建由 ORM 默认兜底）；显式值按值落库。
    daily_participation_enabled: bool | None = None
    daily_participation_ratio: float | None = None
    participation_bar_share: float | None = None
    # v3：单切片 ≤ k × 该 bar 自身成交量（默认 1.0；0=关闭该物理上限）
    participation_bar_volume_factor: float | None = None
    intraday_granularity: str | None = None
    participation_max_days: int | None = None
    participation_min_slice_amount: float | None = None
    # 缺有效分钟切片处置（None/fallback_open=旧行为；reject=拒绝开盘价兜底并顺延残量）
    participation_zero_volume_policy: str | None = None
    # 层 1 sqrt 容量模型可选参数（None=未携带/不改；仅回测 capacity_model=sqrt 生效）
    capacity_impact_k: float | None = None
    capacity_daily_ratio_small: float | None = None
    capacity_daily_ratio_large: float | None = None
    capacity_5d_ratio_small: float | None = None
    capacity_5d_ratio_large: float | None = None
    capacity_large_turnover: float | None = None
    capacity_impact_base: float | None = None
    capacity_impact_cap: float | None = None
    capacity_slice_ttl_bars: int | None = None
    capacity_volume_caliber: str | None = None
    # W2 仓位模型：dynamic=动态净资产（默认）/ fixed=固定名义
    position_sizing: str = "dynamic"
    # 日内亏损熔断分母：equity=上一交易日收盘净值（默认）/ initial=初始资金（旧口径）
    # None=请求未携带：新建兜底 equity，编辑不动已有值（避免 API 直调被静默重置）
    daily_loss_basis: str | None = None
    # W2 现金管理增强（预留，默认关）：命中任一阈值记决策事件（不自动下单）
    cash_enhance_enabled: bool = False
    cash_enhance_equity_threshold: float | None = None
    cash_enhance_position_ratio_threshold: float | None = None
    # W3 容量上限（可选，默认 None）：dynamic 仓位资金封顶，超净值部分闲置（撤回/封盘）。
    # None=请求未携带（编辑不动已有值），允许随时改成任意正数或清空。
    equity_cap: float | None = None
    # 上限处理模式（2026-11-19 层 2）：cap=只封顶新开仓定量（默认/旧行为）；
    # distribute=回测日终把「总资产−cap」作为外部流出扣现（不强制减仓）。
    # None=请求未携带（编辑不动已有值）。落 data/portfolio_settings.json，
    # 不新增表/迁移；实盘会话启动时读入内存，改完需重启会话生效。
    equity_cap_mode: str | None = None
    # 实盘风控闸（仅实盘生效，回测不读）：None=不限制；按「买入后该票市值 ÷ 总资产」
    # 「买入后剩余现金 ÷ 总资产」判定，实盘 LiveEngine 从列读取
    max_single_position_pct: float | None = None
    min_cash_reserve_pct: float | None = None
    # 资金池目标仓位上限（组合级，0~1）：None=默认 0.95，编辑时未携带则不改
    target_utilization: float | None = None
    status: str = "active"
    strategies: list[StrategyItem] = []


def _effective_pool_codes(
    db: Session,
    portfolio_pool_ids_value: int | list[int] | None,
    strategy_pool_id: int | None,
) -> set[str]:
    """策略有效股票池成分：strategy_pool_id 非空用独立池，否则继承组合池集合。"""
    if strategy_pool_id is not None:
        ids = [strategy_pool_id]
    elif isinstance(portfolio_pool_ids_value, (list, tuple, set)):
        ids = list(portfolio_pool_ids_value)
    elif portfolio_pool_ids_value is not None:
        ids = [portfolio_pool_ids_value]
    else:
        ids = []
    if not ids:
        return set()
    return {
        row.stock_code
        for row in db.query(StockPoolStock)
        .filter(StockPoolStock.pool_id.in_(ids)).all()
    }


def _check_slave_pool_subset(
    db: Session,
    portfolio_pool_id: int | list[int] | None,
    slave_pool_id: int | None,
    master_pool_id: int | None,
    label: str = "",
) -> str | None:
    """从策略有效池必须 ⊆ 主策略有效池。

    否则该股 master 永远不会持有 → slave 的 OPEN 被主从闸门永久拦截，属静默失效；
    配置期显式拒绝。返回错误消息或 None（通过）。
    """
    slave_codes = _effective_pool_codes(db, portfolio_pool_id, slave_pool_id)
    master_codes = _effective_pool_codes(db, portfolio_pool_id, master_pool_id)
    extra = slave_codes - master_codes
    if extra:
        preview = "、".join(sorted(extra)[:5])
        return (
            "%s从策略股票池必须包含于主策略股票池，越界 %d 只：%s"
            % (label, len(extra), preview)
        )
    return None


def _check_portfolio_slaves_subset(
    db: Session, pid: int, portfolio_pool_id: int | list[int] | None
) -> str | None:
    """组合级池变更后，重校该组合内所有 (slave, master) 对的池子集约束。"""
    strategies = db.query(Strategy).filter(Strategy.portfolio_id == pid).all()
    by_id = {s.id: s for s in strategies}
    for s in strategies:
        if s.role != "slave" or s.master_strategy_id is None:
            continue
        master = by_id.get(s.master_strategy_id)
        if master is None:
            continue
        msg = _check_slave_pool_subset(
            db, portfolio_pool_id, s.stock_pool_id, master.stock_pool_id,
            label=f"从策略 {s.name} ",
        )
        if msg:
            return msg
    return None


def _external_binding_validate(
    db: Session, formula, pid: int | None, sid: int | None = None,
) -> str | None:
    """XB-2：外部信号绑定（来源=外部文件的公式）保存期校验。

    默认关闭：仅当公式 engine=external 时触发，其余公式一律返回 None。
    校验两件事：① 方向 v1 只允许买入语义（OPEN/ADD，卖出一律走子策略风控）；
    ② 同一组合内同一公式名只允许一条绑定（保存拒绝 + 别名提示）。
    """
    from core.engine.live.external_binding import (
        EXTERNAL_FORMULA_ENGINE, alias_hint, external_formula_signal_error,
    )
    if formula is None or getattr(formula, "engine", None) != EXTERNAL_FORMULA_ENGINE:
        return None
    sigs = db.query(FormulaSignal).filter_by(formula_id=formula.id).all()
    msg = external_formula_signal_error([s.signal_type for s in sigs])
    if msg:
        return msg
    if pid is None:
        return None
    q = (
        db.query(Strategy.id)
        .join(Formula, Formula.id == Strategy.formula_id)
        .filter(
            Strategy.portfolio_id == pid,
            Formula.engine == EXTERNAL_FORMULA_ENGINE,
            Formula.name == formula.name,
        )
    )
    if sid is not None:
        q = q.filter(Strategy.id != sid)
    other = q.first()
    if other is not None:
        return (
            "组合内已存在公式「%s」的外部信号绑定（策略 %s）：同一 "
            "(公式名, 方向, 周期) 只允许一条绑定。%s"
            % (formula.name, other[0], alias_hint(formula.name)))
    return None


def _validate_strategy_numerics(req, label: str = "") -> str | None:
    """子策略数值字段范围校验（组合批量校验与独立子策略端点共用）。
    注意：止损/止盈/移动止损允许 0 = 禁用该风控（合法值）。"""
    checks = [
        ("max_positions", req.max_positions, lambda v: v >= 1, "须 ≥ 1"),
        ("single_open_ratio", req.single_open_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]"),
        ("stop_loss_ratio", req.stop_loss_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]（0=禁用止损）"),
        ("take_profit_ratio", req.take_profit_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]（0=禁用止盈）"),
        ("trailing_stop_ratio", req.trailing_stop_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]（0=禁用移动止损）"),
        ("add_position_ratio", req.add_position_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]"),
        ("reduce_position_ratio", req.reduce_position_ratio, lambda v: 0 <= v <= 1, "须在 [0,1]"),
    ]
    for field, val, ok, hint in checks:
        if not ok(val):
            return f"{label}{field} {hint}，收到 {val}"
    # 单笔最大买入金额（可选，None=不限）：非 None 须 > 0
    _moa = getattr(req, "max_order_amount", None)
    if _moa is not None and _moa <= 0:
        return f"{label}单笔最大金额须大于 0，收到 {_moa}"
    # 单笔权益比例上限（可选，None=不限）：须在 (0,1]
    _pct = getattr(req, "max_order_pct_equity", None)
    if _pct is not None and not (0 < _pct <= 1):
        return f"{label}单笔权益比例上限须在 (0,1]，收到 {_pct}"
    # 不设持仓上限 + 动态等权（默认关；仅当开启时校验其专属参数，
    # 避免关闭态下旧请求因缺省字段被误拦）
    if getattr(req, "unlimited_equal_weight_enabled", False):
        _cap = getattr(req, "single_position_cap_pct", None)
        if _cap is None or not (0 < _cap <= 1):
            return f"{label}单仓上限比例须在 (0,1]，收到 {_cap}"
        _enf = getattr(req, "single_position_cap_enforcement", None)
        if _enf not in ("alert", "force_trim"):
            return f"{label}单仓上限处置须为 alert/force_trim，收到 {_enf}"
        _min = getattr(req, "equal_weight_min_position_amount", None)
        if _min is None or _min <= 0:
            return f"{label}等权单笔最小金额须大于 0，收到 {_min}"
    _rd = getattr(req, "reversal_disposition", None)
    if _rd is not None and _rd not in VALID_REVERSAL_DISPOSITIONS:
        return (
            f"{label}reversal_disposition 必须为 "
            f"{sorted(VALID_REVERSAL_DISPOSITIONS)}，收到 {_rd}"
        )
    return None


def _strategy_config_warnings(
    req, *, portfolio_max_holdings: int | None = None,
    sibling_ratios: list[float] | None = None, label: str = "",
) -> list[str]:
    """跨字段错配提示：只告警不拦截，写入层原样落库、运行期才夹取。

    覆盖：n×sr 与 capital_ratio 不一致、sr=0 永不开仓、组合 max_holdings 先截断、
    Σcapital_ratio>1 导致下单/报表/资金池三口径分裂。
    """
    cap = float(req.capital_ratio)
    n = int(req.max_positions)
    sr = float(req.single_open_ratio)
    msgs: list[str] = []
    # 超单仓处置只有 alert 生效：force_trim（强制削回上限）未实现，引擎不读取该值、
    # 不产生卖单。字段保留兼容存量数据，前端已移除该选项；这里对显式传入只提示不拦截。
    if getattr(req, "single_position_cap_enforcement", None) == "force_trim":
        msgs.append(
            f"{label}single_position_cap_enforcement=force_trim 不会被消费（本系统不削仓）："
            f"超单仓只记录告警事件，实际等价于 alert")
    # 不设持仓上限 + 动态等权模式：名额/单仓占比都不再参与定量，相关的
    # n×sr 错配与组合名额截断提示在该模式下不成立，只提示「已被新模式覆盖」。
    _eqw = bool(getattr(req, "unlimited_equal_weight_enabled", False))
    if _eqw:
        msgs.append(
            f"{label}已开启「不设持仓上限 + 动态等权」：max_positions / "
            f"trend_max_positions / 组合 max_holdings / max_order_amount 均被新模式覆盖，"
            f"单仓占比不参与等权定量（保留原值）")
        return msgs
    if sr <= 0:
        msgs.append(f"{label}单仓占比为 0%，该策略将永不开仓且无任何运行时告警")
    else:
        projected = n * sr
        if abs(projected - cap) >= 1e-6:
            if projected > cap:
                msgs.append(
                    f"{label}仓数×单仓占比 = {n}×{sr:.2%} = {projected:.2%} > 资金占比 "
                    f"{cap:.2%}；运行期按单仓占比定量，现金/敞口耗尽后约 {cap / sr:.1f} 只，"
                    f"实际到不了 {n} 只")
            else:
                msgs.append(
                    f"{label}仓数×单仓占比 = {n}×{sr:.2%} = {projected:.2%} < 资金占比 "
                    f"{cap:.2%}；满配仍有 {cap - projected:.2%} 资金闲置，"
                    f"运行期不会自动放大到资金占比")
    if portfolio_max_holdings and portfolio_max_holdings < n:
        msgs.append(
            f"{label}组合最大持仓数 {portfolio_max_holdings} < 策略最大持仓数 {n}，"
            f"组合层闸门会先截断到 {portfolio_max_holdings} 只")
    if sibling_ratios:
        total = cap + sum(sibling_ratios)
        if total > 1 + 1e-6:
            msgs.append(
                f"{label}组合内子策略资金占比合计 {total:.2%} > 100%；"
                f"下单定量用原始占比，策略报表与资金池额度按合计归一，三口径可能不一致")
    return msgs


def _strategy_context_warnings(db: Session, pid: int, req, exclude_sid: int | None = None) -> list[str]:
    """单策略端点：带上所属组合 max_holdings 与同组合其它策略资金占比一起核对。"""
    ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
    q = db.query(Strategy).filter(Strategy.portfolio_id == pid)
    if exclude_sid is not None:
        q = q.filter(Strategy.id != exclude_sid)
    siblings = [float(s.capital_ratio) for s in q.all()]
    return _strategy_config_warnings(
        req,
        portfolio_max_holdings=int(ps.max_holdings) if ps is not None else None,
        sibling_ratios=siblings,
    )


def _portfolio_config_warnings(req) -> list[str]:
    """组合批量端点：核对 Σcapital_ratio 与每条子策略的 n×sr / 组合 max_holdings。"""
    msgs: list[str] = []
    total = sum(float(s.capital_ratio) for s in (req.strategies or []))
    if total > 1 + 1e-6:
        msgs.append(
            f"组合内子策略资金占比合计 {total:.2%} > 100%；"
            f"下单定量用原始占比，策略报表与资金池额度按合计归一，三口径可能不一致")
    for idx, s in enumerate(req.strategies or []):
        msgs.extend(_strategy_config_warnings(
            s, portfolio_max_holdings=req.max_holdings, label=f"子策略[{idx}] "))
    return msgs


def _validate_execution_config(req, label: str = "") -> str | None:
    """实盘执行配置校验（批次1，组合批量与独立子策略端点共用）。

    requote/split 互不依赖可独立开关，不做联动校验。
    """
    if not (0 <= req.requote_max_attempts <= 10):
        return f"{label}requote_max_attempts 须在 [0,10]，收到 {req.requote_max_attempts}"
    if req.split_order_threshold < 0:
        return f"{label}split_order_threshold 不能为负，收到 {req.split_order_threshold}"
    # H3 切片参数：None/0 表示不启用；负数/比例越界会静默改变拆单结果，入口拦截
    if req.split_order_count is not None and req.split_order_count < 0:
        return f"{label}split_order_count 不能为负，收到 {req.split_order_count}"
    if req.split_order_min_qty is not None and req.split_order_min_qty < 0:
        return f"{label}split_order_min_qty 不能为负，收到 {req.split_order_min_qty}"
    if (req.split_order_interval_seconds is not None
            and req.split_order_interval_seconds < 0):
        return (
            f"{label}split_order_interval_seconds 不能为负，"
            f"收到 {req.split_order_interval_seconds}"
        )
    if (req.split_order_volume_pct is not None
            and not (0 < req.split_order_volume_pct <= 1)):
        return (
            f"{label}split_order_volume_pct 须在 (0,1]，"
            f"收到 {req.split_order_volume_pct}"
        )
    # H4 自适应追价
    if req.requote_price_mode not in ("tick", "adaptive"):
        return f"{label}requote_price_mode 必须为 tick/adaptive，收到 {req.requote_price_mode}"
    if not (0 <= req.requote_max_slippage_ticks <= 100):
        return (
            f"{label}requote_max_slippage_ticks 须在 [0,100]，"
            f"收到 {req.requote_max_slippage_ticks}"
        )
    # 风控卖单追价：None=不动（编辑）/ 默认（新建），显式值须在 [0, 100] / [0, 20]
    for field, upper in (("risk_chase_ticks", 100),
                         ("risk_chase_max_attempts", 20)):
        value = getattr(req, field, None)
        if value is None:
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            return f"{label}{field} 必须为整数，收到 {value!r}"
        if not (0 <= value <= upper):
            return f"{label}{field} 须在 [0,{upper}]，收到 {value}"
    if req.risk_timing not in VALID_RISK_TIMINGS:
        return (
            f"{label}risk_timing 必须为 {sorted(VALID_RISK_TIMINGS)}，"
            f"收到 {req.risk_timing}"
        )
    return None


def _validate_portfolio_numerics(req) -> str | None:
    """组合数值字段范围校验：负佣金/负滑点会静默污染回测结果，须入口拦截。"""
    if req.initial_capital <= 0:
        return f"initial_capital 必须 > 0，收到 {req.initial_capital}"
    if req.max_holdings < 1:
        return f"max_holdings 须 ≥ 1，收到 {req.max_holdings}"
    if req.min_commission < 0:
        return f"min_commission 不能为负，收到 {req.min_commission}"
    for field in ("buy_commission_rate", "sell_commission_rate", "stamp_duty_rate",
                  "slippage"):
        val = getattr(req, field)
        if not (0 <= val <= 0.5):
            return f"{field} 须在 [0, 0.5]，收到 {val}"
    # 过户费：None=未填（落默认 0.00001），显式值（含 0）按值校验
    tf = getattr(req, "transfer_fee_rate", None)
    if tf is not None and not (0 <= tf <= 0.5):
        return f"transfer_fee_rate 须在 [0, 0.5]，收到 {tf}"
    if req.benchmark_index and not re.fullmatch(r"\d{6}\.[A-Za-z]{2,4}", req.benchmark_index):
        return f"benchmark_index 格式须为 6 位代码.市场（如 000985.CSI），收到 {req.benchmark_index!r}"
    # 门控通道白名单：None=未填（不动）；空串/未知值一律拒绝，防止落库脏值
    gate_engine = getattr(req, "market_gate_engine", None)
    if gate_engine is not None and gate_engine not in VALID_MARKET_GATE_ENGINES:
        return (f"market_gate_engine 必须为 {sorted(VALID_MARKET_GATE_ENGINES)}，"
                f"收到 {gate_engine!r}")
    return None


def _validate_portfolio(req: PortfolioCreate, db: Session) -> str | None:
    """返回错误消息（str）或 None（校验通过）。"""
    if not req.name.strip():
        return "组合名称不能为空"
    if req.trading_session not in VALID_TRADING_SESSIONS:
        return f"trading_session 必须为 {sorted(VALID_TRADING_SESSIONS)}，收到 {req.trading_session}"
    if req.status not in VALID_STATUSES:
        return f"status 必须为 {sorted(VALID_STATUSES)}，收到 {req.status}"
    if not (0 < req.max_drawdown < 1):
        return f"max_drawdown 必须在 (0,1)，收到 {req.max_drawdown}"
    if not (0 < req.daily_loss_limit < 1):
        return f"daily_loss_limit 必须在 (0,1)，收到 {req.daily_loss_limit}"
    num_msg = _validate_portfolio_numerics(req)
    if num_msg:
        return num_msg
    if req.volume_limit_ratio is not None and not (0 < req.volume_limit_ratio <= 1):
        return f"volume_limit_ratio 必须在 (0,1]，收到 {req.volume_limit_ratio}"
    # 分钟级单次比例：0 是合法值（关闭分钟闸门），上限 1（单次最多吃满一根 1m bar）
    if req.minute_volume_limit_ratio is not None and not (0 <= req.minute_volume_limit_ratio <= 1):
        return (
            "minute_volume_limit_ratio 必须在 [0,1]，"
            f"收到 {req.minute_volume_limit_ratio}"
        )
    if req.slippage_impact_coef is not None and not (0 < req.slippage_impact_coef <= 1):
        return f"slippage_impact_coef 必须在 (0,1]，收到 {req.slippage_impact_coef}"
    if req.position_sizing not in VALID_POSITION_SIZING:
        return f"position_sizing 必须为 {sorted(VALID_POSITION_SIZING)}，收到 {req.position_sizing}"
    if req.daily_loss_basis is not None and req.daily_loss_basis not in VALID_DAILY_LOSS_BASIS:
        return (
            f"daily_loss_basis 必须为 {sorted(VALID_DAILY_LOSS_BASIS)}，"
            f"收到 {req.daily_loss_basis}"
        )
    # D4 熔断处置动作：None=不改；显式值白名单
    breaker_action = getattr(req, "breaker_action", None)
    if breaker_action is not None and breaker_action not in (
            "notify", "halt", "half", "liquidate"):
        return ("breaker_action 必须为 notify/halt/half/liquidate，"
                f"收到 {breaker_action!r}")
    # A2 跨组合下单优先级：None=不改；显式值限 [-1000, 1000]
    priority = getattr(req, "priority", None)
    if priority is not None and not (-1000 <= int(priority) <= 1000):
        return f"priority 需在 [-1000, 1000]，收到 {priority!r}"
    if req.cash_enhance_position_ratio_threshold is not None and not (
        0 < req.cash_enhance_position_ratio_threshold <= 1
    ):
        return (
            f"cash_enhance_position_ratio_threshold 必须在 (0,1]，"
            f"收到 {req.cash_enhance_position_ratio_threshold}"
        )
    if req.equity_cap is not None and req.equity_cap <= 0:
        return f"equity_cap 必须 > 0（None=不设上限），收到 {req.equity_cap}"
    if req.equity_cap_mode not in (None, "cap", "distribute"):
        return (f"equity_cap_mode 仅支持 cap/distribute（None=不改），"
                f"收到 {req.equity_cap_mode!r}")
    if getattr(req, "liquidity_caliber", None) not in (
            None, "same_day_bar", "prev5d_avg"):
        return (f"liquidity_caliber 仅支持 same_day_bar/prev5d_avg（None=不改），"
                f"收到 {getattr(req, 'liquidity_caliber', None)!r}")
    if getattr(req, "slippage_caliber", None) not in (
            None, "same_day_bar", "prev5d_avg"):
        return (f"slippage_caliber 仅支持 same_day_bar/prev5d_avg（None=不改），"
                f"收到 {getattr(req, 'slippage_caliber', None)!r}")
    # 每日参与率 + 跨日累积（2026-12-23，默认关闭）：比例 (0,1]，粒度 5m/1m，
    # 顺延天数 ≥0（0=不限），切片最小金额 ≥0。
    _p_ratio = getattr(req, "daily_participation_ratio", None)
    if _p_ratio is not None and not (0 < _p_ratio <= 1):
        return f"daily_participation_ratio 必须在 (0,1]，收到 {_p_ratio}"
    _p_share = getattr(req, "participation_bar_share", None)
    if _p_share is not None and not (0 < _p_share <= 1):
        return f"participation_bar_share 必须在 (0,1]，收到 {_p_share}"
    _p_kvol = getattr(req, "participation_bar_volume_factor", None)
    if _p_kvol is not None and not (0 <= _p_kvol <= 10):
        return (f"participation_bar_volume_factor 必须在 [0,10]（0=关闭物理上限），"
                f"收到 {_p_kvol}")
    if getattr(req, "intraday_granularity", None) not in (None, "5m", "1m"):
        return (f"intraday_granularity 仅支持 5m/1m（None=不改），"
                f"收到 {getattr(req, 'intraday_granularity', None)!r}")
    _p_days = getattr(req, "participation_max_days", None)
    if _p_days is not None and _p_days < 0:
        return f"participation_max_days 必须 ≥0（0=不限），收到 {_p_days}"
    _p_min = getattr(req, "participation_min_slice_amount", None)
    if _p_min is not None and _p_min < 0:
        return f"participation_min_slice_amount 不能为负，收到 {_p_min}"
    if getattr(req, "participation_zero_volume_policy", None) not in (
            None, "fallback_open", "reject"):
        return ("participation_zero_volume_policy 仅支持 fallback_open/reject"
                "（None=不改），收到 %r" % getattr(req, "participation_zero_volume_policy", None))
    # 层 1 sqrt 容量模型可选参数（None=不改；范围与回测 run 级同一口径）
    _cap_err = validate_capacity_params(req)
    if _cap_err:
        return _cap_err
    # 行业门控（组合 JSON 侧）：模式三态；比例 0~1；同行业上限 0~100
    if req.industry_gate_mode not in (None, "off", *INDUSTRY_MODES):
        return (f"industry_gate_mode 仅支持 off/{'/'.join(INDUSTRY_MODES)}"
                f"（None=不改），收到 {req.industry_gate_mode!r}")
    # 名额分配口径（P0，2026-12-07）：三档枚举；种子 0~2^31-1
    if getattr(req, "open_rank_mode", None) not in (None, *OPEN_RANK_MODES):
        return (f"open_rank_mode 仅支持 {'/'.join(OPEN_RANK_MODES)}（None=不改），"
                f"收到 {getattr(req, 'open_rank_mode', None)!r}")
    if (getattr(req, "open_rank_seed", None) is not None
            and not (0 <= req.open_rank_seed <= 2 ** 31 - 1)):
        return (f"open_rank_seed 须在 [0, 2^31-1]，收到 {req.open_rank_seed}")
    if (req.industry_max_per_industry is not None
            and not (0 <= req.industry_max_per_industry <= 100)):
        return (f"industry_max_per_industry 须在 [0,100]（0=不限制），"
                f"收到 {req.industry_max_per_industry}")
    for _k in ("industry_trail_tighten_ratio", "industry_bear_reduce_ratio"):
        _v = getattr(req, _k, None)
        if _v is not None and not (0 <= _v <= 1):
            return f"{_k} 必须在 [0,1]（0=关闭/默认），收到 {_v}"
    # 实盘单票上限 / 现金下限：None/0=不限制；显式值须在 [0,1]
    for _k in ("max_single_position_pct", "min_cash_reserve_pct"):
        _v = getattr(req, _k, None)
        if _v is not None and not (0 <= _v <= 1):
            return f"{_k} 必须在 [0,1]（None/0=不限制），收到 {_v}"
    # 资金池目标仓位上限：None=默认 0.95；显式值须在 (0,1]
    if req.target_utilization is not None and not (0 < req.target_utilization <= 1):
        return (f"target_utilization 必须在 (0,1]（None=默认 0.95），"
                f"收到 {req.target_utilization}")
    # 风控冷静期：0=关闭；上限 60 交易日（约 3 个月，超长冷却意味着该 sign 永久失效）
    if req.risk_cooldown_days is not None and not (0 <= req.risk_cooldown_days <= 60):
        return (f"risk_cooldown_days 须在 [0,60]（0=关闭），"
                f"收到 {req.risk_cooldown_days}")
    if not db.query(StockPool).filter(StockPool.id == req.stock_pool_id).first():
        return f"股票池 id={req.stock_pool_id} 不存在"
    # 组合多池：请求携带时校验并归一化（主池置顶、去重）；空列表回落单池。
    if getattr(req, "stock_pool_ids", None) is not None:
        norm = normalize_pool_ids(req.stock_pool_ids, req.stock_pool_id)
        msg = validate_pool_ids(db, norm, "组合")
        if msg:
            return msg
    # 子策略校验
    _ext_binding_names: set[str] = set()
    for idx, s in enumerate(req.strategies):
        if not s.name.strip():
            return f"子策略[{idx}] 名称不能为空"
        if s.role not in VALID_ROLES:
            return f"子策略[{idx}] role 必须为 {sorted(VALID_ROLES)}，收到 {s.role}"
        if s.period not in VALID_PERIODS:
            return f"子策略[{idx}] period 必须为 {sorted(VALID_PERIODS)}，收到 {s.period}"
        # 预警调度 + 轮动/趋势参数校验（与单策略端点 _validate_strategy 同口径）。
        # 批量路径才是「新建/编辑组合」的真实入口：缺这段会让非法配置静默落库，
        # 下游 parse_signal_at 静默回退 14:30、portfolio_builder 静默改 20。
        sig_msg = validate_signal_config(
            s.period, getattr(s, "signal_frequency", None),
            getattr(s, "signal_at", None),
            getattr(s, "signal_weekday", None),
            getattr(s, "signal_data_end", None),
        )
        if sig_msg:
            return f"子策略[{idx}] {sig_msg}"
        # A（2026-12-25）：风控评估周期集合（与单策略端点同口径）
        eval_msg = _validate_risk_eval_periods(
            getattr(s, "risk_eval_periods", None), f"子策略[{idx}] ")
        if eval_msg:
            return eval_msg
        if not (1 <= s.rotation_momentum_bars <= 250):
            return (f"子策略[{idx}] rotation_momentum_bars 须在 [1,250]，"
                    f"收到 {s.rotation_momentum_bars}")
        if not (0 <= s.rotation_hysteresis <= 1):
            return (f"子策略[{idx}] rotation_hysteresis 须在 [0,1]，"
                    f"收到 {s.rotation_hysteresis}")
        if (s.trend_trailing_stop_ratio is not None
                and not (0 < s.trend_trailing_stop_ratio <= 1)):
            return (f"子策略[{idx}] trend_trailing_stop_ratio 须在 (0,1]，"
                    f"收到 {s.trend_trailing_stop_ratio}")
        if s.trend_max_positions is not None and s.trend_max_positions < 1:
            return (f"子策略[{idx}] trend_max_positions 须 ≥ 1，"
                    f"收到 {s.trend_max_positions}")
        if not (0 < s.capital_ratio <= 1):
            return f"子策略[{idx}] capital_ratio 必须在 (0,1]，收到 {s.capital_ratio}"
        # 数值字段范围校验（max_positions/开平仓比例/风控比例）
        num_msg = _validate_strategy_numerics(s, f"子策略[{idx}] ")
        if num_msg:
            return num_msg
        # 加仓阈值：-1=特殊值（任何价格都加），0=不涨即加，正常 (0,1]
        if s.add_position_threshold != -1 and not (0 <= s.add_position_threshold <= 1):
            return f"子策略[{idx}] 加仓阈值须为 -1（任何价都加）或 [0,1]，收到 {s.add_position_threshold}"
        if not (0 <= s.max_add_count <= 10):
            return f"子策略[{idx}] 加仓次数须在 [0,10]（0=禁加仓），收到 {s.max_add_count}"
        # 实盘执行配置（批次1）
        exec_msg = _validate_execution_config(s, f"子策略[{idx}] ")
        if exec_msg:
            return exec_msg
        if not db.query(Formula).filter(Formula.id == s.formula_id).first():
            return f"子策略[{idx}] 公式 id={s.formula_id} 不存在"
        # XB-2：外部信号绑定校验（仅 engine=external 生效，默认不触发）：
        # 方向只允许买入语义 + 同一公式名在本批内只允许一条绑定（别名提示）。
        _f = db.query(Formula).filter(Formula.id == s.formula_id).first()
        _bind_msg = _external_binding_validate(db, _f, None)
        if _bind_msg:
            return f"子策略[{idx}] {_bind_msg}"
        from core.engine.live.external_binding import (
            alias_hint as _alias_hint, is_external_formula as _is_ext,
        )
        if _f is not None and _is_ext(_f):
            if _f.name in _ext_binding_names:
                return (
                    f"子策略[{idx}] 公式「{_f.name}」在组合内重复绑定：同一 "
                    f"(公式名, 方向, 周期) 只允许一条绑定。{_alias_hint(_f.name)}")
            _ext_binding_names.add(_f.name)
        # 主从配置期校验
        if s.role == "slave":
            if s.master_strategy_id is None:
                return f"子策略[{idx}] role=slave 必须指定主策略（master_strategy_id）"
            if s.master_strategy_id < 0:
                return f"子策略[{idx}] master_strategy_id 非法：负数（正数=本批索引）"
            if s.slave_exit_mode not in VALID_SLAVE_EXIT_MODES:
                return f"子策略[{idx}] slave_exit_mode 必须为 {sorted(VALID_SLAVE_EXIT_MODES)}，收到 {s.slave_exit_mode}"
        else:  # master / independent
            if s.master_strategy_id is not None:
                return f"子策略[{idx}] role={s.role} 的 master_strategy_id 必须为空"
            if s.slave_exit_mode != "independent":
                return f"子策略[{idx}] role={s.role} 的 slave_exit_mode 必须为 independent"
        # 策略级股票池校验
        if s.stock_pool_id is not None and not db.query(StockPool).filter(StockPool.id == s.stock_pool_id).first():
            return f"子策略[{idx}] 股票池 id={s.stock_pool_id} 不存在"
    # slave 的 master 指向必须是同批 master 角色（master_strategy_id=0..N 指本批索引）
    for idx, s in enumerate(req.strategies):
        if s.role == "slave" and s.master_strategy_id is not None and s.master_strategy_id >= 0:
            target_idx = s.master_strategy_id
            if target_idx >= len(req.strategies):
                return f"子策略[{idx}] 主策略索引 {target_idx} 超出范围"
            target = req.strategies[target_idx]
            if target.role != "master":
                return f"子策略[{idx}] 指向的主策略[{target_idx}] 角色为 {target.role}，必须为 master"
    # slave 池 ⊆ master 池（越界 → 该股 slave 永久无法开仓，静默失效）
    for idx, s in enumerate(req.strategies):
        if s.role == "slave" and s.master_strategy_id is not None and 0 <= s.master_strategy_id < len(req.strategies):
            target = req.strategies[s.master_strategy_id]
            _pool_ids = normalize_pool_ids(
                getattr(req, "stock_pool_ids", None), req.stock_pool_id)
            msg = _check_slave_pool_subset(
                db, _pool_ids, s.stock_pool_id, target.stock_pool_id,
                label=f"子策略[{idx}] ",
            )
            if msg:
                return msg
    return None


@router.get("")
def list_portfolios(db: Session = Depends(get_db)):
    return ok(_svc_list_portfolios(db))


@router.get("/{pid}")
def get_portfolio(pid: int, db: Session = Depends(get_db)):
    data = _svc_get_portfolio(db, pid)
    if data is None:
        return err(404, "组合策略不存在")
    return ok(data)


@router.post("")
def create_portfolio(req: PortfolioCreate, db: Session = Depends(get_db)):
    err_msg = _validate_portfolio(req, db)
    if err_msg:
        return err(400, err_msg)
    return ok(_svc_create_portfolio(db, req), warnings=_portfolio_config_warnings(req))


@router.put("/{pid}")
def update_portfolio(pid: int, req: PortfolioCreate, db: Session = Depends(get_db)):
    # 校验参数（400）→ 再调 service（内部判 404 + 应用 + 提交）。
    # service 把「判存在 + 应用 + 提交」合并后，须先校验避免把非法字段写库；
    # 「不存在 id + 非法参数」无测试覆盖且语义上 400 更合理。
    err_msg = _validate_portfolio(req, db)
    if err_msg:
        return err(400, err_msg)
    # 组合级池变更会影响 slave 继承的有效池 → 重校既有主从对的子集约束。
    _pool_ids = normalize_pool_ids(
        getattr(req, "stock_pool_ids", None), req.stock_pool_id)
    sub_msg = _check_portfolio_slaves_subset(db, pid, _pool_ids)
    if sub_msg:
        return err(400, sub_msg)
    data = _svc_update_portfolio(db, pid, req)
    if data is None:
        return err(404, "组合策略不存在")
    return ok(data, warnings=_portfolio_config_warnings(req))


@router.delete("/{pid}")
def delete_portfolio(pid: int, db: Session = Depends(get_db)):
    try:
        if not _svc_delete_portfolio(db, pid):
            return err(404, "组合策略不存在")
    except IntegrityError:
        db.rollback()
        return err(409, "该组合策略被回测记录或实盘 session 引用，无法删除")
    return ok()


# ===========================================================================
# 独立子策略 CRUD — /api/portfolios/{pid}/strategies
# 两层设计：组合与子策略分开管理。此组端点管理单个子策略。
# slave 的 master_strategy_id 是已存在的同组合 master 的 strategy id（正整数）。
# ===========================================================================
class StrategyCreate(BaseModel):
    name: str
    formula_id: int
    period: str
    role: str
    master_strategy_id: int | None = None  # 已存在的同组合 master id
    stock_pool_id: int | None = None  # None=继承组合级
    slave_exit_mode: str = "independent"  # independent|follow_master（仅 slave 有意义）
    # 默认值与前端新建弹窗对齐（2026-12-22）：1.0/20/0.05 自洽（20×5%=100%）。
    # add_position_threshold=-1（默认）：ADD 信号跳过「回撤阈值」闸门，任何价都加；
    # 参数扰动（sensitivity）不生成该字段，避免 -1 被当成数值参与扰动。
    # 裁定来源：2026-12-22 本轮核查——保留 -1 为默认，仅在此写明含义与出处。
    capital_ratio: float = 1.0
    max_positions: int = 20
    single_open_ratio: float = 0.05
    stop_loss_ratio: float = 0.05
    take_profit_ratio: float = 0.15
    trailing_stop_ratio: float = 0.03
    add_position_threshold: float = -1
    max_add_count: int = 2
    add_position_ratio: float = 0.1
    reduce_position_ratio: float = 0.3
    # B4 OPEN 择优轮动（默认关）：满槽时强信号轮出最弱持仓换入新信号股
    rotation_enabled: bool = False
    rotation_momentum_bars: int = 20
    rotation_hysteresis: float = 0.05
    # B5 市场状态闸（默认关）：基准周线 bull 态用 trend_* 覆盖参数
    regime_filter_enabled: bool = False
    trend_trailing_stop_ratio: float | None = None
    trend_max_positions: int | None = None
    # E3 策略级门控覆盖（inherit=跟随组合（默认）/off=本策略不受门控/on=组合未开也强制）
    market_gate_mode: str | None = None
    # #3 策略级敞口上限（默认关）：回测 BUY 审批卡策略总持仓市值 ≤ capital_ratio × 初始资金
    exposure_cap_enabled: bool = False
    # 策略级单笔最大买入金额（元，None=不限）：BUY 审批金额超此值缩量到整手股数
    # （回测/实盘双端生效）
    max_order_amount: float | None = None
    # 单笔权益比例上限（0~1，None=不限）：单笔 ≤ 比例 × 策略资金（capital_ratio ×
    # 动态净值，受 equity_cap 封顶），与 max_order_amount 取小 → 「随净值等比」档
    max_order_pct_equity: float | None = None
    # 不设持仓上限 + 动态等权（默认关）：开启后跳过 max_positions /
    # trend_max_positions / 组合 max_holdings 三闸，按执行批次可用现金等权定量
    unlimited_equal_weight_enabled: bool = False
    single_position_cap_pct: float = 0.10
    single_position_cap_enforcement: str = "alert"
    equal_weight_min_position_amount: float = 2000.0
    equal_weight_batch_version: str = "eqw_v1"
    # 实盘执行配置（批次1，默认关/保守默认）
    requote_enabled: bool = False
    requote_max_attempts: int = 2
    # H4 自适应追价：tick=固定一档（默认）/ adaptive=按最新价追
    requote_price_mode: str = "tick"
    requote_max_slippage_ticks: int = 5
    # 风控卖单追价（仅 STOP_LOSS/TAKE_PROFIT/TRAILING_STOP 的 SELL）
    risk_chase_ticks: int | None = None
    risk_chase_max_attempts: int | None = None
    split_order_enabled: bool = False
    split_order_threshold: float = 500000.0
    # H3 切片增强（None/0 = 按阈值默认推导）
    split_order_count: int | None = None
    split_order_min_qty: int | None = None
    split_order_interval_seconds: float | None = None
    split_order_interval_jitter: bool = False
    split_order_volume_pct: float | None = None
    risk_timing: str = "next_day"
    reversal_disposition: str = "close_next_open"
    signal_frequency: str | None = None
    signal_at: str | None = None
    signal_weekday: int | None = None
    signal_data_end: str | None = None
    # 风控评估周期集合（A，2026-12-25）：逗号分隔周期串，None/空 = 跟随 period
    risk_eval_periods: str | None = None


def _validate_risk_eval_periods(raw, label: str = "") -> str | None:
    """风控评估周期集合校验（A，2026-12-25）。

    None/空串 = 跟随策略周期（合法，等价改动前行为）；非空须是 ``VALID_PERIODS``
    内的逗号分隔周期。落库前由 service 归一（去空白/去重/剔非法），此处只拦非法值，
    避免「拼错的周期」静默变成空集合（= 风控悄悄退回日线口径）。
    """
    if raw is None:
        return None
    text = str(raw)
    if not text.strip():
        return None
    tokens = []
    for token in text.replace(";", ",").replace("，", ",").replace("\t", ",").split(","):
        item = "".join(token.split())
        if not item:
            continue
        if item not in VALID_PERIODS:
            return (f"{label}risk_eval_periods 存在非法周期 {item!r}，"
                    f"必须为 {sorted(VALID_PERIODS)} 的子集（逗号分隔，留空=跟随 period）")
        tokens.append(item)
    if not tokens:
        return None
    normalized = ",".join(dict.fromkeys(tokens))
    if len(normalized) > 32:
        return (f"{label}risk_eval_periods 过长（{len(normalized)} 字符，上限 32）："
                f"{normalized}")
    return None


def _validate_strategy(
    req: StrategyCreate, db: Session, pid: int, sid: int | None = None
) -> str | None:
    """单个子策略校验。master_strategy_id 必须是同组合下 role=master 的已存在 strategy。

    sid 非空（编辑场景）：额外校验"改主策略/降级"对既有主从关系的影响。
    """
    if not req.name.strip():
        return "策略名称不能为空"
    if req.role not in VALID_ROLES:
        return f"role 必须为 {sorted(VALID_ROLES)}，收到 {req.role}"
    if req.period not in VALID_PERIODS:
        return f"period 必须为 {sorted(VALID_PERIODS)}，收到 {req.period}"
    # B5：全局周期-执行语义取值必须显式合法，不再静默回退；再复核该周期是否适配。
    raw_mode = period_sem.raw_configured_mode()
    mode_msg = period_sem.validate_configured_mode(raw_mode)
    if mode_msg:
        return mode_msg
    resolved_mode = period_sem.resolve_strategy_mode(req.period, raw_mode, False)
    mode_msg = period_sem.validate_mode(req.period, resolved_mode)
    if mode_msg:
        return mode_msg
    sig_msg = validate_signal_config(
        req.period, req.signal_frequency, req.signal_at,
        req.signal_weekday, req.signal_data_end,
    )
    if sig_msg:
        return sig_msg
    # A（2026-12-25）：风控评估周期集合（None/空=跟随 period；非法周期入口拦截）
    eval_msg = _validate_risk_eval_periods(
        getattr(req, "risk_eval_periods", None))
    if eval_msg:
        return eval_msg
    if not (0 < req.capital_ratio <= 1):
        return f"capital_ratio 必须在 (0,1]，收到 {req.capital_ratio}"
    # 数值字段范围校验（max_positions/开平仓比例/风控比例）
    num_msg = _validate_strategy_numerics(req)
    if num_msg:
        return num_msg
    # 加仓阈值：-1=特殊值（任何价格都加），0=不涨即加，正常 (0,1]
    if req.add_position_threshold != -1 and not (0 <= req.add_position_threshold <= 1):
        return f"加仓阈值须为 -1（任何价都加）或 [0,1]，收到 {req.add_position_threshold}"
    if not (0 <= req.max_add_count <= 10):
        return f"加仓次数须在 [0,10]（0=禁加仓），收到 {req.max_add_count}"
    # B4/B5 可选增强字段校验（仅在取值越界时拒绝，默认关不校验 trend_*）
    if not (1 <= req.rotation_momentum_bars <= 250):
        return f"rotation_momentum_bars 须在 [1,250]，收到 {req.rotation_momentum_bars}"
    if not (0 <= req.rotation_hysteresis <= 1):
        return f"rotation_hysteresis 须在 [0,1]，收到 {req.rotation_hysteresis}"
    if req.trend_trailing_stop_ratio is not None and not (0 < req.trend_trailing_stop_ratio <= 1):
        return f"trend_trailing_stop_ratio 须在 (0,1]，收到 {req.trend_trailing_stop_ratio}"
    if req.trend_max_positions is not None and req.trend_max_positions < 1:
        return f"trend_max_positions 须 ≥ 1，收到 {req.trend_max_positions}"
    # 实盘执行配置（批次1）
    exec_msg = _validate_execution_config(req)
    if exec_msg:
        return exec_msg
    if not db.query(Formula).filter(Formula.id == req.formula_id).first():
        return f"公式 id={req.formula_id} 不存在"
    # XB-2：外部信号绑定保存期校验（仅 engine=external 生效，默认不触发）
    _formula = db.query(Formula).filter(Formula.id == req.formula_id).first()
    _bind_msg = _external_binding_validate(db, _formula, pid, sid)
    if _bind_msg:
        return _bind_msg
    if req.role == "slave":
        if req.master_strategy_id is None:
            return "role=slave 必须指定主策略（master_strategy_id）"
        if req.slave_exit_mode not in VALID_SLAVE_EXIT_MODES:
            return f"slave_exit_mode 必须为 {sorted(VALID_SLAVE_EXIT_MODES)}，收到 {req.slave_exit_mode}"
        # master 必须是同组合下 role=master 的已存在策略
        master = db.query(Strategy).filter(Strategy.id == req.master_strategy_id).first()
        if not master:
            return f"主策略 id={req.master_strategy_id} 不存在"
        if master.portfolio_id != pid:
            return "主策略不属于本组合"
        if sid is not None and req.master_strategy_id == sid:
            return "主策略不能指向自身"
        if master.role != "master":
            return "主策略角色必须为 master"
        # slave 有效池必须 ⊆ master 有效池（越界 → 该股永久无法开仓）
        ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
        from core.services.portfolio_pool_service import portfolio_pool_ids
        portfolio_pool_set = portfolio_pool_ids(db, ps)
        msg = _check_slave_pool_subset(
            db, portfolio_pool_set, req.stock_pool_id, master.stock_pool_id,
        )
        if msg:
            return msg
    else:  # master / independent
        if req.master_strategy_id is not None:
            return f"role={req.role} 的 master_strategy_id 必须为空"
        if req.slave_exit_mode != "independent":
            return f"role={req.role} 的 slave_exit_mode 必须为 independent"
    # 策略级股票池校验
    if req.stock_pool_id is not None and not db.query(StockPool).filter(StockPool.id == req.stock_pool_id).first():
        return f"股票池 id={req.stock_pool_id} 不存在"
    # 编辑场景：改主策略 / 降级对既有主从关系的影响
    if sid is not None:
        slaves = db.query(Strategy).filter(Strategy.master_strategy_id == sid).all()
        if slaves and req.role != "master":
            return "该主策略被从策略引用，role 不能改为 %s" % req.role
        # 编辑的是 master：其股票池变更后，各 slave 有效池仍须 ⊆ 新 master 池
        if req.role == "master":
            ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).first()
            from core.services.portfolio_pool_service import portfolio_pool_ids
            portfolio_pool_set = portfolio_pool_ids(db, ps)
            for slave in slaves:
                msg = _check_slave_pool_subset(
                    db, portfolio_pool_set, slave.stock_pool_id, req.stock_pool_id,
                    label=f"从策略 {slave.name} ",
                )
                if msg:
                    return msg
    return None


@router.get("/{pid}/strategies")
def list_strategies(pid: int, db: Session = Depends(get_db)):
    if not _svc_portfolio_exists(db, pid):
        return err(404, "组合策略不存在")
    return ok(_svc_list_strategies(db, pid))


@router.post("/{pid}/strategies")
def create_strategy(pid: int, req: StrategyCreate, db: Session = Depends(get_db)):
    if not _svc_portfolio_exists(db, pid):
        return err(404, "组合策略不存在")
    err_msg = _validate_strategy(req, db, pid)
    if err_msg:
        return err(400, err_msg)
    warnings = _strategy_context_warnings(db, pid, req)
    return ok(_svc_create_strategy(db, pid, req), warnings=warnings)


@router.put("/{pid}/strategies/{sid}")
def update_strategy(pid: int, sid: int, req: StrategyCreate, db: Session = Depends(get_db)):
    # 校验参数（400）→ 再调 service（判 404 + 应用 + 提交），同 update_portfolio。
    err_msg = _validate_strategy(req, db, pid, sid)
    if err_msg:
        return err(400, err_msg)
    warnings = _strategy_context_warnings(db, pid, req, exclude_sid=sid)
    data = _svc_update_strategy(db, pid, sid, req)
    if data is None:
        return err(404, "子策略不存在")
    return ok(data, warnings=warnings)


@router.delete("/{pid}/strategies/{sid}")
def delete_strategy(pid: int, sid: int, db: Session = Depends(get_db)):
    s = _svc_get_strategy(db, pid, sid)
    if not s:
        return err(404, "子策略不存在")
    # 删 master 前 check 无 slave 引用
    if s.role == "master":
        if _svc_count_slave_strategies(db, sid) > 0:
            return err(400, "该主策略被从策略引用，无法删除")
    # 子策略可能被 backtest_trades / live_trades / live_orders 引用（历史交易记录，
    # strategy_id FK 默认 RESTRICT）。直删触发 IntegrityError → 拦截返回可读错误，
    # 不破坏历史数据；用户需先删相关回测/实盘记录才能删该子策略。
    try:
        _svc_delete_strategy(db, pid, sid)
    except IntegrityError:
        db.rollback()
        return err(
            400,
            "该子策略被回测或实盘交易记录引用，无法删除。请先删除相关的回测记录或实盘会话。",
        )
    return ok()
