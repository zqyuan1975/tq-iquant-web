from typing import Callable, Dict, List, Optional, Set
from decimal import Decimal

from .position import Position
from .event import SignalEvent, BarEvent
from .risk_manager import StrategyRiskManager
from .regime import REGIME_BULL
from tq_iquant_shared.constants import SignalType

#: 池外已持仓标的仍放行的公式信号（减仓类）：只给仓位出口，不开新仓/不加仓。
_REDUCE_SIGNAL_TYPES = frozenset({SignalType.REDUCE, SignalType.CLOSE})

#: 风控评估周期白名单（与 ``api.strategies.VALID_PERIODS`` / 策略 period 同源）。
VALID_RISK_EVAL_PERIODS = ("1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mon")


def parse_risk_eval_periods(raw) -> List[str]:
    """``strategies.risk_eval_periods``（逗号分隔串）→ 有序去重周期列表。

    空值/全空白 → ``[]``（= 跟随策略自身周期，等价改动前行为）。分隔符兼容
    中英文逗号/分号/空白；非法 token 由 API 入口拦截，此处只做解析（回测/实盘
    读到历史脏值时按「忽略不认识的 token」降级，不抛错打断回测）。
    """
    if raw is None:
        return []
    text = str(raw).replace(";", ",").replace("；", ",").replace("，", ",")
    out: List[str] = []
    for token in text.replace("\t", ",").split(","):
        item = "".join(token.split())
        if not item or item in out:
            continue
        if item not in VALID_RISK_EVAL_PERIODS:
            continue
        out.append(item)
    return out


class StrategyContext:
    def __init__(
        self,
        strategy_id: int,
        period: str,
        capital_ratio: Decimal,
        # 槽位上限（该组合策略自己的参数，来自 strategies.max_positions）；
        # None = 参数缺失/未配置——实盘调用方跳过槽位闸并告警，不回落任何默认数字。
        max_positions: Optional[int],
        *,
        single_open_ratio: Decimal = Decimal("0.1"),
        add_position_threshold: Decimal = Decimal("0.05"),
        max_add_count: int = 2,
        add_position_ratio: Decimal = Decimal("0.1"),
        reduce_position_ratio: Decimal = Decimal("0.3"),
        role: str = "independent",
        master_strategy_id: Optional[int] = None,
        stock_pool: Optional[Set[str]] = None,
        slave_exit_mode: str = "independent",
        # B4 OPEN 择优轮动（默认关）：满槽时强信号可轮动替换最弱持仓
        rotation_enabled: bool = False,
        rotation_momentum_bars: int = 20,
        rotation_hysteresis: Decimal = Decimal("0.05"),
        # B5 市场状态闸（默认关）：bull 态用 trend_* 覆盖参数，其余态用原参数
        regime_filter_enabled: bool = False,
        trend_trailing_stop_ratio: Optional[Decimal] = None,
        trend_max_positions: Optional[int] = None,
        # E3 策略级门控覆盖（默认 inherit=跟随组合）：off=本策略不受门控 /
        # on=组合未开总开关时也强制对本策略生效
        market_gate_mode: str = "inherit",
        # #3 策略级敞口上限（默认关）：BUY 审批加卡策略总持仓市值
        # ≤ capital_ratio × 组合初始资金（回测/实盘成交步传入生效）
        exposure_cap_enabled: bool = False,
        # 策略级单笔最大买入金额（元，可选，None=不限）：BUY 审批金额封顶，
        # 超限缩量到该金额能买的整手股数（回测/实盘双端 cap_quantity 生效）
        max_order_amount: Optional[Decimal] = None,
        # 单笔权益比例上限（0~1，可选，None=不限）：单笔 ≤ 比例 × 策略资金
        # （capital_ratio × 动态净值，受 equity_cap 封顶），与 max_order_amount
        # 取小；用于「随净值等比伸缩」的单笔上限（2026-12-05）
        max_order_pct_equity: Optional[Decimal] = None,
        # 不设持仓上限 + 动态等权（2026-12-23，默认关）：开启后跳过风格三道人名额
        # 闸（max_positions / trend_max_positions / 组合 max_holdings），改为在执行
        # 批次里按「可用现金 ÷ 本批可执行 OPEN 数」动态等权定量
        unlimited_equal_weight_enabled: bool = False,
        single_position_cap_pct: Decimal = Decimal("0.10"),
        single_position_cap_enforcement: str = "alert",
        equal_weight_min_position_amount: Decimal = Decimal("2000"),
        equal_weight_batch_version: str = "eqw_v1",
        # 资金池策略额度（0021 B2，默认 None=未接入）：本窗口可持有的策略总市值
        # 上限（0019 §1.2 Entitlement_j）。None 时不改变任何现有行为；由资金池
        # 侧显式注入后才生效，不写回 capital_ratio。
        capital_budget: Optional[Decimal] = None,
        # 实盘执行配置（批次1，全部默认关/保守默认，关闭时行为与原逻辑一致）
        requote_enabled: bool = False,
        requote_max_attempts: int = 2,
        # H4 自适应追价：tick=固定一档（默认）/adaptive=按最新价追
        requote_price_mode: str = "tick",
        requote_max_slippage_ticks: int = 5,
        # 风控卖单追价（2026-11-25，仅风控 SELL）：让价跳数 + 撤单重下次数上限
        # 默认 0/0 = 关闭，保持「按触发价委托、不做人为让价」的原行为
        risk_chase_ticks: int = 0,
        risk_chase_max_attempts: int = 0,
        split_order_enabled: bool = False,
        split_order_threshold: Decimal = Decimal("500000"),
        # H3 切片增强（None/0 = 沿用按阈值推导）
        split_order_count: Optional[int] = None,
        split_order_min_qty: Optional[int] = None,
        split_order_interval_seconds: Optional[float] = None,
        split_order_interval_jitter: bool = False,
        split_order_volume_pct: Optional[float] = None,
        risk_timing: str = "next_day",
        # 14:50 反转处置档（规范 3.6，默认 close_next_open）。hold = 只标记不撤单。
        reversal_disposition: str = "close_next_open",
        signal_frequency: Optional[str] = None,
        signal_at: Optional[str] = None,
        signal_weekday: Optional[int] = None,
        signal_data_end: Optional[str] = None,
        formula_name: str = "",
        formula_id: Optional[int] = None,
        # 信号来源（XB-2）：internal_formula=平台公式计算（默认，历史行为）/
        # external_file=来源=外部文件（预警文件注入，回测不计算）。默认值保证
        # 未配置绑定的会话/回测行为与改动前逐字一致。
        signal_source: str = "internal_formula",
        # 风控评估周期集合（A，2026-12-25，默认 None=跟随 period）：逗号分隔
        # 周期串（如 "1m,5m"）。非空时风控在这些周期的 bar 上评估（只跑风控、
        # 不跑公式信号），信号仍按 period 计算。
        risk_eval_periods: Optional[str] = None,
    ):
        self.strategy_id = strategy_id
        self.period = period
        # 原文保留（序列化/快照回显一致）；解析失败/空 → 空集合。
        self.risk_eval_periods = (str(risk_eval_periods).strip()
                                  if risk_eval_periods else None)
        _eval_periods = parse_risk_eval_periods(self.risk_eval_periods)
        # 显式配置的集合（空 = 未配置 → 运行时回落 {period}，见
        # effective_risk_eval_periods；不预先固化 period，避免 ctx.period 被
        # 测试/装配后改写时集合仍是旧周期）。
        self._risk_eval_periods: frozenset = frozenset(_eval_periods)
        self.signal_frequency = signal_frequency
        self.signal_at = signal_at
        self.signal_weekday = signal_weekday
        self.signal_data_end = signal_data_end
        self.formula_name = formula_name
        self.formula_id = formula_id
        # 信号来源：external_file = 该策略的公式标了「来源=外部文件」（一条绑定）
        self.signal_source = signal_source or "internal_formula"
        self.capital_ratio = capital_ratio
        self.max_positions = max_positions
        # 下单量参数（对应策略表字段，默认值同表默认）
        self.single_open_ratio = single_open_ratio
        self.add_position_threshold = add_position_threshold
        self.max_add_count = max_add_count
        self.add_position_ratio = add_position_ratio
        self.reduce_position_ratio = reduce_position_ratio
        # 主从角色（independent/master/slave）
        self.role = role
        self.master_strategy_id = master_strategy_id
        # 从策略卖出模式（仅 role=slave 时有意义）
        self.slave_exit_mode = slave_exit_mode
        # 本策略可交易股票池（组合的 stock_pool_id 对应成分；None=不限，回测单池/旧调用）
        self.stock_pool: Optional[Set[str]] = stock_pool
        # B4/B5 可选增强开关（全部默认关/None，关闭时行为与原逻辑一致）
        self.rotation_enabled = rotation_enabled
        self.rotation_momentum_bars = rotation_momentum_bars
        self.rotation_hysteresis = rotation_hysteresis
        self.regime_filter_enabled = regime_filter_enabled
        self.trend_trailing_stop_ratio = trend_trailing_stop_ratio
        self.trend_max_positions = trend_max_positions
        # E3 策略级门控覆盖（inherit/off/on）
        self.market_gate_mode = market_gate_mode or "inherit"
        # #3 策略级敞口上限开关（默认关，关闭时审批行为与原逻辑一致）
        self.exposure_cap_enabled = exposure_cap_enabled
        # 单笔最大买入金额（None=不限，关闭时审批行为与原逻辑一致）
        self.max_order_amount = max_order_amount
        # 单笔权益比例上限（None=不限）：与 max_order_amount 取小的「等比」档
        self.max_order_pct_equity = max_order_pct_equity
        # 不设持仓上限 + 动态等权（默认关；关闭时所有闸门/定量与改动前逐位一致）
        self.unlimited_equal_weight_enabled = bool(unlimited_equal_weight_enabled)
        self.single_position_cap_pct = single_position_cap_pct
        self.single_position_cap_enforcement = (
            single_position_cap_enforcement or "alert")
        self.equal_weight_min_position_amount = equal_weight_min_position_amount
        self.equal_weight_batch_version = equal_weight_batch_version or "eqw_v1"
        # 资金池策略额度（None=未接入，默认路径不加任何约束）
        self.capital_budget = capital_budget
        # 实盘执行配置（批次1）：撤单追价重下 / TDX 大额拆单（批次2接线）/ 风控时点
        self.requote_enabled = requote_enabled
        self.requote_max_attempts = requote_max_attempts
        self.requote_price_mode = requote_price_mode
        self.requote_max_slippage_ticks = requote_max_slippage_ticks
        self.risk_chase_ticks = risk_chase_ticks
        self.risk_chase_max_attempts = risk_chase_max_attempts
        self.split_order_enabled = split_order_enabled
        self.split_order_threshold = split_order_threshold
        self.split_order_count = split_order_count
        self.split_order_min_qty = split_order_min_qty
        self.split_order_interval_seconds = split_order_interval_seconds
        self.split_order_interval_jitter = split_order_interval_jitter
        self.split_order_volume_pct = split_order_volume_pct
        self.risk_timing = risk_timing
        self.reversal_disposition = reversal_disposition or "close_next_open"
        self.positions: Dict[str, Position] = {}
        # 策略风控（assemble_portfolio 注入；未注入 → _check_risks 跳过并告警，不静默）
        self.strategy_risk: Optional[StrategyRiskManager] = None
        # 公式信号配置：[{"signal_name", "signal_type": SignalType, "trigger_value": int}]
        self.formula_signals: List[dict] = []

    def get_signal(
        self,
        bar: BarEvent,
        signal_cache: Optional[Dict] = None,
        tq_compute: Optional[Callable] = None,
    ) -> List[SignalEvent]:
        """取本策略在当前 bar 的公式信号。cache 优先，miss 调 tq_compute 兜底。

        cache key: (strategy_id, stock_code, bar_time)
        cache value: [{"name": str, "value": int}]
        按 formula_signals 配置（signal_name + trigger_value）匹配，转 SignalEvent。
        """
        signal_cache = signal_cache if signal_cache is not None else {}
        signals: List[SignalEvent] = []
        for stock_code in bar.stocks:
            # 股票池过滤（2026-12-24 修正）：非池内股票默认不产生公式信号（实盘多
            # 组合共享行情 bar，杜绝跨池开仓）。但持仓被调出池后，公式的减仓/清仓
            # 信号若一并被吃掉，仓位就再没有策略出口（只剩风控线兜底）。
            # 因此：已持仓标的放行**减仓类**（REDUCE/CLOSE）信号，加仓类仍按池过滤；
            # 风控信号本就不走这里（_check_risks 走持仓，已有持仓必须可卖）。
            out_of_pool = (
                self.stock_pool is not None and stock_code not in self.stock_pool)
            if out_of_pool:
                position = self.positions.get(stock_code)
                if position is None or position.quantity <= 0:
                    continue
            key = (self.strategy_id, stock_code, bar.bar_time)
            if key in signal_cache:
                outputs = signal_cache[key]
            elif tq_compute is not None:
                outputs = tq_compute(stock_code, self.period, bar)
                signal_cache[key] = outputs
            else:
                outputs = []
            matched = self._match_signals(outputs, stock_code, bar.bar_time)
            if out_of_pool:
                matched = [s for s in matched if s.signal_type in _REDUCE_SIGNAL_TYPES]
            signals.extend(matched)
        return signals

    def _match_signals(
        self, outputs: List[dict], stock_code: str, bar_time
    ) -> List[SignalEvent]:
        """公式输出按 formula_signals 配置匹配 trigger_value，转 SignalEvent。

        输出条目可选带 `signal_type` 覆盖配置的动作类型（外部信号链路用：
        预警文件不携带减仓比例，REDUCE 按清仓执行时以 CLOSE 覆盖，不另写
        判定路径）。TQ 公式输出不带该键，行为不变。
        """
        result: List[SignalEvent] = []
        # 公式输出名 → 输出条目（保留可选覆盖键）
        output_map = {o["name"]: o for o in outputs}
        for cfg in self.formula_signals:
            name = cfg["signal_name"]
            out = output_map.get(name)
            if out is None:
                continue
            if out["value"] != cfg["trigger_value"]:
                continue
            sig_type = cfg["signal_type"]
            override = out.get("signal_type")
            if override:
                try:
                    sig_type = SignalType(override)
                except ValueError:
                    pass  # 非法覆盖值：回落配置动作（不猜测）
            result.append(SignalEvent(
                strategy_id=self.strategy_id,
                stock_code=stock_code,
                signal_name=name,
                signal_type=sig_type,
                bar_time=bar_time,
            ))
        return result

    def effective_risk_eval_periods(self) -> frozenset:
        """风控评估周期的生效集合（A：风控与信号周期解耦）。

        默认（未配置 ``risk_eval_periods``）= ``{period}``——与改动前「只有策略
        自身周期的 bar 才评估风控」逐字等价；显式配置（如 ``{"5m"}``）= 风控在这些
        周期的 bar 上评估，信号仍只按 ``period`` 计算。
        """
        return self._risk_eval_periods or frozenset({self.period})

    def effective_max_positions(self, regime: Optional[str]) -> Optional[int]:
        """当前市场状态下的生效槽位上限。仅在开关打开、状态为 bull 且配置了
        trend_max_positions 时用覆盖值，其余一律回落 max_positions（默认行为不变）。

        None = 该策略自身没有配置槽位上限（参数缺失）：调用方自行决定兜底，
        实盘按「跳过槽位闸（不限）」处理并告警——不同组合策略的 max_positions
        各不相同（成长组合 5 只是它自己的回测值），不能拿 5 当全局默认。
        """
        if (
            self.regime_filter_enabled
            and regime == REGIME_BULL
            and self.trend_max_positions is not None
        ):
            return self.trend_max_positions
        return self.max_positions

    def effective_trailing_stop(self, regime: Optional[str]) -> Optional[Decimal]:
        """当前市场状态下的生效移动止损比例。基准值取 strategy_risk 的
        trailing_stop_ratio；仅在开关打开、状态为 bull 且配置了覆盖值时替换。
        strategy_risk 未注入时返回 None（调用方按未配置移动止损处理）。"""
        base = (
            self.strategy_risk.trailing_stop_ratio
            if self.strategy_risk is not None
            else None
        )
        if (
            self.regime_filter_enabled
            and regime == REGIME_BULL
            and self.trend_trailing_stop_ratio is not None
        ):
            return self.trend_trailing_stop_ratio
        return base
