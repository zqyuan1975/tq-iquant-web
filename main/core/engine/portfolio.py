from typing import Callable, List, Dict, Optional, Set
from decimal import Decimal
from datetime import date, datetime, time
from contextlib import nullcontext
import hashlib
import logging

from .account import Account
from .strategy_context import StrategyContext
from .position import Position, lot_size_for
from .risk_manager import PortfolioRiskManager
from .event import BarEvent, SignalEvent, OrderEvent
from .decision import NULL_RECORDER
from .format import fmt_money, fmt_pct, fmt_price
from .industry_gate import INDUSTRY_MODES, INDUSTRY_RELIEF, INDUSTRY_STRICT
from .live.snapshot_bars import STALE_PRICE_MAX_AGE_SECONDS
from .market_rules import trading_days_between
from tq_iquant_shared.constants import SignalType, TradeType

logger = logging.getLogger(__name__)

# 公式信号类型优先级（同策略内）：CLOSE > REDUCE > ADD > OPEN
_FORMULA_PRIORITY = {
    SignalType.CLOSE: 0,
    SignalType.REDUCE: 1,
    SignalType.ADD: 2,
    SignalType.OPEN: 3,
}
# 风控信号优先级（高于所有公式信号）
_RISK_PRIORITY = {
    SignalType.STOP_LOSS: -1,
    SignalType.TAKE_PROFIT: -1,
    SignalType.TRAILING_STOP: -1,
}
# 全平类信号：生成订单后标记该股票清仓，抑制同 bar 后续信号
_FULL_CLOSE_TYPES = {
    SignalType.CLOSE, SignalType.STOP_LOSS,
    SignalType.TAKE_PROFIT, SignalType.TRAILING_STOP,
}
# 日线及以上周期：日线 bar 的 bar_time 为当日 00:00，close 在收盘后才确认。
# 此类 bar 触发的信号订单须延迟到 t.date() > signal_bar_date 的下一交易日成交，避免未来函数。
_DAILY_PERIODS: set = {"1d", "1w", "1mon"}

# 开仓名额分配口径（P0，2026-12-07；见 ``_allocate_open_slots``）：
#   code_order      = 保持信号到达顺序（= 池内代码升序，默认，旧行为可复现）
#   random          = 固定种子哈希打散（可复现的随机对照臂）
#   industry        = 行业领先天数↓ → 行业强度↓ → 个股信号持续天数↓ → 信号时间↑ → 代码↑
#   signal_strength = 个股信号持续天数↓ → 行业领先天数↓ → 行业强度↓ → 信号时间↑ → 代码↑
#                     （2026-12-18 新增：以个股信号强度为主序，行业仅作次级仲裁；
#                       行业数据不可用时退化为 信号天数→时间→代码，仍确定性）
OPEN_RANK_CODE = "code_order"
OPEN_RANK_RANDOM = "random"
OPEN_RANK_INDUSTRY = "industry"
OPEN_RANK_SIGNAL = "signal_strength"
OPEN_RANK_MODES = (
    OPEN_RANK_CODE, OPEN_RANK_RANDOM, OPEN_RANK_INDUSTRY, OPEN_RANK_SIGNAL)
#: random 档默认种子（固定值 → 同池同信号每次得到同一组股票，可复现对照）
DEFAULT_OPEN_RANK_SEED = 20261207


def _signal_bar_date_for(period: str, bar: BarEvent) -> Optional[date]:
    """订单的未来函数闸门日期（None = 下一根 bar 即可成交）。

    判别维度 = 触发 bar 时间戳（而非仅策略周期）：日线策略仅在 bar_time 为
    当日 00:00 的日线 bar 触发时打 signal_bar_date（close 未确认，延至次日）；
    分钟 bar 触发的订单（含日线策略的风控/轮动/跟随单）不打——分钟 bar 的
    close 在该 bar 结束时已确认，下一根 bar open 成交严格因果、无未来函数，
    且止损不再无谓延至次日（混合周期回测止损滑点过大，#4）。

    例外：14:50「提前收盘价」轮次（bar.advance_close=True）不打 signal_bar_date
    ——该轮用 14:50 合成收盘价定价、14:52 起始 1m bar 开盘价报单，语义就是当日
    尾盘提交成交（用户口径），若仍顺延次日则「提前收盘价」失去意义。
    收盘落定轮次（1d/1w/1mon）与 B 关闭时的 1d 轮次不受影响。
    """
    if getattr(bar, "advance_close", False):
        return None
    if period in _DAILY_PERIODS and bar.bar_time.time() == time(0, 0):
        return bar.bar_time.date()
    return None


def _order_price(bar: BarEvent, code: str, close):
    """委托价：优先用 ``bar.exec_prices`` 覆盖（B 提前轮次的 14:52/14:51 1m bar 开盘价）。

    仅影响委托价；数量/资金/仓位计算仍用 bar 收盘价 ``close``（与回测「信号 bar
    收盘定规模、下一 bar 开盘成交」一致）。持仓成本由成交回填/券商快照决定，
    与本函数无关。
    """
    override = getattr(bar, "exec_prices", None)
    if not override:
        return close
    px = override.get(code)
    if px is None:
        return close
    try:
        return Decimal(str(px))
    except Exception:  # noqa: BLE001
        return close


def _signal_priority(signal_type: SignalType) -> int:
    if signal_type in _RISK_PRIORITY:
        return _RISK_PRIORITY[signal_type]
    return _FORMULA_PRIORITY.get(signal_type, 99)


class Portfolio:
    def __init__(
        self,
        portfolio_id: int,
        initial_capital: Decimal,
        risk_manager: PortfolioRiskManager,
        cost_params: Optional[Dict] = None,
        recorder=None,
        position_sizing: str = "dynamic",
    ):
        self.portfolio_id = portfolio_id
        self.account = Account(initial_capital)
        self.risk_manager = risk_manager
        self.strategies: List[StrategyContext] = []
        # 策略级独立现金账（2026-12-26）：strategy_id → 本策略现金余额。
        # 期初 = 组合初始资金 × capital_ratio / Σcapital_ratio（见
        # ``strategy_initial_cash``），之后按成交逐笔增减（买入扣减、卖出回流、
        # 交易费用归属本策略）。只供策略层净值口径消费（回测策略快照/评估）；
        # 组合层唯一购买力口径仍是 ``account.cash``。跨策略共用组合现金时本账
        # 可为负——如实记录、不截断（截断会破坏 Σ策略现金 == 组合现金）。
        self._strategy_cash: Dict[int, Decimal] = {}
        self.benchmark_value: Optional[Decimal] = None
        # W2 仓位模型：dynamic（默认）按组合当前总净值分配策略资金；fixed 按初始资金。
        self.position_sizing: str = position_sizing
        # 本 bar 组合总净值（on_bar 顶部刷新），供 _strategy_fund；未处理 bar 时为 None。
        self._bar_equity: Optional[Decimal] = None
        # W2 现金管理增强（预留触发点，默认关）：命中阈值仅记决策事件，不产生订单。
        self.cash_enhance_enabled: bool = False
        self.cash_enhance_equity_threshold: Optional[Decimal] = None
        self.cash_enhance_position_ratio_threshold: Optional[Decimal] = None
        self._cash_enhance_last_date = None
        # W3 容量上限（可选，默认 None）：dynamic 资金 = capital_ratio × min(净值, 上限)。
        # 净值超上限后仓位封顶、超额现金闲置（等价"超容量撤回/封盘"），
        # 封堵 20%×增长净值 在长周期复利下开出不可实现的天文仓位。fixed 不受影响。
        self.equity_cap: Optional[Decimal] = None
        # 会话级「计划使用资金」（可选，默认 None）：实盘批量报单等场景下用户先设定
        # 计划动用的资金（如账户 97 万、计划用 50 万），与 equity_cap 一起封顶
        # 下单量基准；None 时本属性不参与任何计算，行为与改动前逐字一致。
        self.planned_capital: Optional[Decimal] = None
        # 资金池（0021 B3）：组合级目标利用率（None=按 0.95 缺省），仅被额度推导
        # 读取，不参与任何现有交易/风控计算；未注入时行为与改动前逐位一致。
        self.target_utilization: Optional[Decimal] = None
        # W3 上限处理模式：cap（默认，只封顶新开仓定量，与旧行为逐位一致）/
        # distribute（回测日终把「总资产 − cap」当外部流出扣出现金，不强制减仓）。
        self.equity_cap_mode: str = "cap"
        # 资金池（0021 B3）：本 bar 内已排队买单的额度占用（strategy_id → 金额）。
        # 只在 capital_budget 非 None 时写入；每根 bar 开头清空（上一 bar 的挂单
        # 已在成交步落账，本 bar 的持仓市值已包含），避免同 bar 多信号超额。
        self._budget_committed: Dict[int, Decimal] = {}
        # 决策闸门采集器（调参可观测性）：默认空采集器，set_recorder 注入。
        # 同步给 risk_manager（熔断/恢复在其内判定，需同一 recorder）。
        self.recorder = recorder or NULL_RECORDER
        self.risk_manager.recorder = self.recorder
        self.risk_manager.portfolio_id = portfolio_id
        # 实盘账本锁（P0-2，默认 None=回测无锁）：LiveEngine 装配时注入引擎级
        # _book_lock（RLock）。deals 回填池在另一线程插入新仓/镜像 quantity·avg_cost
        # 时持同一把锁；本类所有「遍历 positions + 读数量/成本」的短临界区经
        # _book_guard() 取锁 → 不会撞上 dict changed size during iteration，
        # 止损/减仓数量也取自一致快照（不会读到半更新持仓）。
        # 注意：只包内存读写的短段（风控判定/额度计算/市值合计），绝不包公式
        # 求值或任何 I/O —— deals 回填不能被阻塞。
        self.book_lock = None
        # 卖出范围口径（config.tq_trade.live_sell_scope）：full=按整仓卖（默认，
        # 与改动前逐字一致）；platform_only=只卖 Position.platform_quantity 那部分，
        # 纯外部仓不下单（记 gate=sell_scope 决策事件）。回测不读配置 → 恒 full；
        # 且回测 platform_quantity 与 quantity 等价，两种口径结果一致。
        self.sell_scope: str = "full"
        # platform_only 下「仅外部持仓不代卖」事件的去重键 (strategy_id, stock_code, date)，
        # 同一组合策略同一只票每个交易日只记一条（跨日重记，便于每日核对）。
        self._sell_scope_skipped: set = set()
        # 实盘注入：风控已触发但被 sell_scope 跳过时的显式告警回调
        # 签名 (sig, pos, bar, requested_qty, price, amplitude_pct)；回测保持 None。
        self.scope_skip_notify = None
        # 显式告警去重键 (stock_code, trade_date)：按 (会话, 代码, 交易日) 每日首条。
        self._scope_skip_notified: set = set()
        # 按标的授权代卖（live_position_scope.enabled=1 的代码集合）：命中则
        # platform_only 下不再把数量夹到平台仓，按整仓可卖量放行；空集合（默认）
        # 与旧行为逐字一致。实盘引擎每轮 tick 注入；回测恒空。
        self.sell_scope_authorized: Set[str] = set()
        # 持仓最新价快照（code → close）。BarPoller 逐票完成会发残缺 bar，
        # 实盘分钟 bar 只含本轮新完成的股票；停牌股整天无 bar。估值必须对所有
        # 持仓用最近已知价，不能把缺席持仓当 0（否则组合总市值瞬间塌掉误触发
        # max_drawdown 熔断，见 2026-08-25 对账）。每根 bar 用其有效 close 刷新。
        # 跨日不清理（=「最后已知价，跨日持久」，P1-8 三级兜底第一级）。
        self._price_snapshot: Dict[str, Decimal] = {}
        # 前收快照（P1-8 三级兜底第三级）：跨日滚动时把上一交易日结束时的最新价
        # 拷进来，仅当「最后已知价 → 成本」两级都取不到时使用。
        self._prev_close_snapshot: Dict[str, Decimal] = {}
        self._valuation_date: Optional[date] = None
        # 本轮无法估值的持仓代码（三级全缺 → 按 0 计市值）：引擎据此记 WARNING +
        # risk 事件（gate=valuation_missing_price），避免「零估值就地静默」。
        self._unpriced_codes: set = set()
        self._unpriced_warned: set = set()
        # 交易成本参数（来自组合表），供 BacktestEngine 构建 dispatcher 时透传
        self.cost_params: Dict = cost_params or {}
        # B5 市场状态闸：当前市场状态标签，由引擎在 on_bar 前注入（None=无状态，
        # ctx.effective_* 全部回落原参数，行为与旧逻辑一致）
        self.current_regime: Optional[str] = None
        # 市场多空门控（2026-11-18）：组合级基准指数状态查询器（MarketGateTracker），
        # 由引擎在 on_bar 前注入（None=未启用门控，行为与旧逻辑逐字一致）。
        # 语义：空头状态只禁止**开仓/加仓**（OPEN/ADD），持仓不强平——
        # CLOSE/REDUCE/止损/止盈/移动止损一律不受影响。查询一律右移一日
        # （昨日收盘状态管今日开仓），见 core/engine/market_gate.py。
        self.current_market_gate = None
        # E3 空头减仓档（组合级，默认 0=关闭）：空头连续段内每只持仓减仓一次。
        # 0 时零开销、行为与接线前逐字一致。
        self.gate_bear_reduce_ratio: Decimal = Decimal("0")
        # {(strategy_id, code)}：本空头连续段内已减过仓的持仓，转多/未定时清空。
        self._gate_bear_episode: set = set()
        # 行业层决策（2026-11-22，全部默认关闭）：行业状态轴（IndustryTracker，由
        # 引擎每日/每轮回测注入）+ 组合级开关。关闭时 _gate_decision 不读行业，
        # 行为与接线前逐位一致。
        self.current_industry_gate = None
        self.industry_gate_mode: str = "off"   # off | industry_relief | industry_strict
        self.industry_rank_enabled: bool = False
        # 开仓名额分配口径（P0，2026-12-07）：code_order=保持到达顺序（默认，
        # 旧行为可复现）；random=固定种子打散（对照臂）；industry=按行业强弱排序；
        # signal_strength=按信号持续天数优先（行业作次级仲裁）。
        # 与 industry_rank_enabled 解耦：后者现在只控制「同行业持仓上限」。
        self.open_rank_mode: str = OPEN_RANK_CODE
        self.open_rank_seed: int = DEFAULT_OPEN_RANK_SEED
        # 名额分配事件是否逐 bar 记录（含单候选）：回测开启（P2 漏斗需要完整分母），
        # 实盘默认关闭——实盘决策事件要落库，逐 bar 记单候选会灌表。
        self.record_all_allocations: bool = False
        self.industry_max_per_industry: int = 0  # 0=不限（仅排序开启时生效）
        self.industry_weight_enabled: bool = False
        self.industry_overbought_block: bool = False
        self.industry_trail_tighten_enabled: bool = False
        self.industry_trail_tighten_ratio: Decimal = Decimal("0.015")
        self.industry_bear_reduce_ratio: Decimal = Decimal("0")
        self.industry_divergence_hint: bool = False
        # 行业数据缺失 WARNING 去重（每只股票每进程只告警一次）
        self._industry_missing_warned: set = set()
        # B 跨策略排序（默认关）：个股 OPEN 信号持续天数（首次出现日记起，缺席即清）
        # 仅排序开启时读写；关闭时零开销。
        self._open_signal_first_seen: Dict[tuple, date] = {}
        self._open_signal_seen: set = set()
        # 公司行为（2026-11-18，J1/J2）：手工事件时间线，None = 未启用（默认）。
        # 由 backtest_service / live_service 在组合开关打开时注入；注入后
        # BacktestEngine / LiveEngine 每交易日调一次 corporate_actions.apply_day。
        self.corporate_timeline = None
        self.corporate_actions_enabled: bool = False
        self.dividend_reinvest_enabled: bool = False
        self.suspension_dispose_days: int = 0
        self.delist_force_close_enabled: bool = False
        # 分红记账口径（J4，2026-11-18）：backtest=复权价 + 比例分红（默认）；
        # backtest_raw=不复权原始价空间（exact 档），优先按每股金额入账。
        self.corporate_action_mode: str = "backtest"
        # 当日停牌代码集合（apply_day 每日刷新）：只拦 OPEN/ADD（持仓不强平，
        # 卖出/风控照常）。默认空集合 → 闸门无任何副作用。
        self.suspended_codes: frozenset = frozenset()
        # 当日除权除息代码集合（2026-11-22 口径切换）：只拦 OPEN/ADD——除权日价格
        # 跳空会制造假突破，开仓/加仓一律次日按新价重评；CLOSE/REDUCE/止损止盈照常。
        # 默认空集合 + data_ok=None（未接线）→ 闸门无副作用（fail-open）。
        self.ex_dividend_codes: frozenset = frozenset()
        # None=未接线/未知，True=事件表可读，False=取不到数据 → fail-open 放行，
        # 但每组合每日至多记一条 ex_dividend_data_unavailable（不得静默）。
        self.ex_dividend_data_ok = None
        self._ex_div_noted_days: set = set()
        # 长期停牌处置的幂等键集合（(code, suspend_ex_date)），防每日重复发强平。
        self._ca_disposed: set = set()
        # 时点股票池（J7，2026-11-18）：None = 未启用（默认）。
        # 注入后只拦 OPEN/ADD；该交易日无任何成员记录时 fail-open 放行（回落
        # 当前池），每组合每日记一条 pool_pit_uncovered 事件。
        self.pool_timeline = None
        self.pool_pit_enabled: bool = False
        self._pool_pit_noted_days: set = set()
        # 持仓被调出成分（2026-12-12，pool_exit_policy=risk_only）：只留痕、
        # 不强平。键 = (strategy_id, stock_code)，每票只记一次。
        self._pool_exit_noted: set = set()
        # B4 择优轮动：收盘价历史（code → 最近 N 根有效 close）与去重时间戳
        self._price_history: Dict[str, List[Decimal]] = {}
        self._price_hist_last_t: Dict[str, datetime] = {}
        # #1 涨跌停校验（默认开）：回测成交步拦截"涨停买入/跌停卖出"（由
        # BacktestEngine 判定，仿 no_market_data 延后重试）；实盘下单前置校验
        # （由 LiveEngine 调 dispatcher.check_price_limit，拒单落 rejected +
        # 决策事件）。类默认 True，与组合表 ORM/server 默认一致；builder 仍
        # 从组合表字段装配，用户显式关闭时按库值 False 跳过。
        self.price_limit_check_enabled: bool = True
        # 风控冷静期（2026-11-12）：止损/止盈/移动止损**成交后**，同一 (策略, 代码)
        # 在接下来 N 个交易日内禁止新开仓（当日算第 1 天，N=1=当日不再买回、次日
        # 恢复）；0=关闭（等价改动前行为）。类默认 1，与组合表 ORM/server 默认一致；
        # builder 从组合表装配。回测/实盘共用本层开仓闸，两端自动一致。
        self.risk_cooldown_days: int = 1
        # {(strategy_id, code): 最近一次风控卖出成交日}，由 note_trade 登记
        self._risk_cooldown: Dict[tuple, date] = {}
        # #2 成交量/流动性约束（可选，默认关）：
        # - volume_limit_ratio 为「日线流动性目标」：单笔 ≤ 前 5 个交易日日均量
        #   （股）× 本比例。回测与实盘统一口径，且严格只用 t 日之前的数据（无前视）。
        # - minute_volume_limit_ratio 为「实盘单次可下单量」：单次提交 ≤ 最近完成
        #   1m bar 量 × 本比例。仅实盘消费；回测无分钟执行，不读该字段。
        #   NULL/未配置回落到 volume_limit_ratio（现存组合=4%，与改动前一致）；
        #   10% 只能显式配置，不作为默认（放宽单次可吃比例等同改风险偏好）。
        # 缩量后的残量由实盘补单队列按后续 bar 续发（默认开启，无开关）；
        # 回测按 bar 顺延/残量切片。
        self.volume_limit_enabled: bool = False
        self.volume_limit_ratio: Decimal = Decimal("0.10")
        self.minute_volume_limit_ratio: Decimal = Decimal("0.04")
        # #4 自适应滑点（可选，默认关）：开启后回测成交步按订单量占当根 bar
        # 成交量比例动态加冲击成本（由 BacktestEngine 构造 dispatcher 时透传
        # bar_volumes + 系数）。类默认 False，直接构造 Portfolio 的引擎单测
        # 不受影响；builder 从组合表字段装配。
        self.adaptive_slippage_enabled: bool = False
        self.slippage_impact_coef: Decimal = Decimal("0.10")
        # 层 1 容量模型（默认 linear=旧口径）：sqrt 启用 v3 因果参与率预算 +
        # sqrt 冲击 + 残量按交易日顺延，替代 4% 成交量闸门。下列参数均可由
        # 组合表/run 请求覆盖；capacity_model != "sqrt" 时全部不生效（v1 逐位一致）。
        self.capacity_model: str = "linear"
        # 单日参与率：中小盘 0.5% / 大盘 1%（前 5 日均成交额 ≥ capacity_large_turnover）
        self.capacity_daily_ratio_small: Decimal = Decimal("0.005")
        self.capacity_daily_ratio_large: Decimal = Decimal("0.01")
        # 最近 5 个交易日累计参与率：中小盘 1.5% / 大盘 2%
        self.capacity_5d_ratio_small: Decimal = Decimal("0.015")
        self.capacity_5d_ratio_large: Decimal = Decimal("0.02")
        self.capacity_large_turnover: Decimal = Decimal("5000000000")
        # sqrt 冲击 = 组合 slippage + impact_base + k×√参与率；
        # impact_base 默认 0（消除与组合 slippage 的双重基础滑点），> impact_cap 判不可成交
        self.capacity_impact_base: Decimal = Decimal("0")
        self.capacity_impact_k: Decimal = Decimal("0.10")
        self.capacity_impact_cap: Decimal = Decimal("0.05")
        # 冲击参与率分母口径（仅 sqrt）：prev5d_avg=前 5 日均量（无前视，默认）
        self.capacity_volume_caliber: str = "prev5d_avg"
        # 残量顺延 TTL（交易日）：超期作废，不整单拒绝
        self.capacity_slice_ttl_bars: int = 3
        # 每日参与率 + 跨日累积成交模型（2026-12-23，全部默认关闭）：开启后 BUY
        # 按「日级参与率额度 + 日内 bar 分摊」切成多笔成交，残量跨交易日累积。
        # 关闭时引擎不创建 book、不读分钟文件，撮合逐位等于改动前行为。
        #   daily_participation_ratio：当日累计上限 = 该比例 × 前 5 个交易日日均量
        #     （v2 起日级是**唯一**约束，默认 10%）；
        #   participation_bar_share：单根 bar 最多吃掉「当日剩余额度」的比例
        #     （v3 默认 0.4%，即日内分摊，不再与 bar 自身量二次相乘）；
        #   participation_bar_volume_factor：单根 bar 的**物理上限**系数 k
        #     （v3 新增，默认 1.0 = 单切片 ≤ k × 该 bar 自身成交量；0=关闭）；
        #   intraday_granularity：日内成交粒度 "5m"（默认，读 .lc5）或 "1m"（.lc1）；
        #   participation_max_days：残量最多顺延几个交易日（v3 默认 2 = 信号次日
        #     + 再顺延一个交易日；1 = 只在信号次日成交；0=不限）；
        #   participation_min_slice_amount：单笔切片最小金额（默认 2 万元，避免
        #     最低佣金把过碎切片成本打爆）。
        self.daily_participation_enabled: bool = False
        self.daily_participation_ratio: Decimal = Decimal("0.10")
        self.participation_bar_share: Decimal = Decimal("0.004")
        self.participation_bar_volume_factor: Decimal = Decimal("1.0")
        self.intraday_granularity: str = "5m"
        self.participation_max_days: int = 2
        self.participation_min_slice_amount: Decimal = Decimal("20000")
        #: 本地分钟根目录（vipdoc 或其父目录）；None = 由 run_options.minute_root
        #: 或服务层配置提供。参与率模型只读该目录，不发起任何网络/接口取数。
        self.minute_root: Optional[str] = None
        # 费用预留（可选，默认关）：开启后买入资金审批含佣金，防现金为负。
        # 经 setter 同步 account.buy_fee_cfg（见下方 property）。
        self._fee_reserve_enabled: bool = False
        # 可转债 run 级可选开关（仅回测装配，默认关=原行为）：
        # bond_t0_enabled：转债当日买入当日可卖（T+0 回转，股票仍强制 T+1）；
        # bond_lot_enabled：转债最小交易单位 10 张（股票仍 100 股）。
        self.bond_t0_enabled: bool = False
        self.bond_lot_enabled: bool = False
        # 组合级最大持仓数（组合表字段，历史死配置首次接线）：OPEN 开新仓前按
        # 组合全部策略持仓去重股票数判定，≥ 上限拒绝新开仓。0=不限（直接构造
        # Portfolio 的引擎单测默认不受限）；builder 从组合表装配。
        self.max_holdings: int = 0
        # 柜台（账户全仓）持仓只数：仅实盘引擎在账户快照采集后写入，回测恒 None。
        # 只用于槽位闸的解释性文案（「平台仓 N / 账户全仓 M」）——槽位口径本身
        # 仍只数 platform_quantity>0，绝不用它参与判定（否则外部/手工仓会占名额）。
        self.counter_position_count: Optional[int] = None
        # 单票集中度上限 / 现金留存下限（组合表字段，**仅实盘接线**，回测恒 None）：
        # max_single_position_pct = 买入后该代码组合市值 ÷ 组合总资产 ≤ 阈值；
        # min_cash_reserve_pct   = 买入后剩余现金 ÷ 组合总资产 ≥ 阈值。
        # None 或 <=0 = 不设限（与接线前行为逐字一致）。回测口径冻结：本类只提供
        # 默认值，装配端由 live_service.build_engine 按组合行显式注入，回测调用点
        # （backtest_service/incremental_backtest）**不读这两列**。
        self.max_single_position_pct: Optional[Decimal] = None
        self.min_cash_reserve_pct: Optional[Decimal] = None
        # 组合交易时段（full/am/pm，组合表字段，历史死配置首次接线）：
        # am=09:30–11:30、pm=13:00–15:00、full=不筛（默认）。回测按 bar 时间、
        # 实盘按墙钟过滤（窗口定义见 market_rules.session_allows）。
        self.trading_session: str = "full"
        # 累计外部净流入（③，正=净入金）：入金/出金/分红/其他流水之和。
        # 虚拟现金随台账增减（入金加现金），但净值/收益率/回撤必须剔除外部
        # 现金流 → 风险口径统一用 risk_value()/risk_equity()（总市值 − 本值）。
        # 回测无外部现金流，恒 0，行为与改动前逐字一致。
        self.external_net_inflow: Decimal = Decimal("0")
        # 峰值持久化钩子（方案 E，2026-11-12）：只在实盘引擎注入
        # ``LiveEngine._note_peak_raised``，把「持仓期最高价」在被抬高时落库
        # （live_position_peaks），重启后 recover 优先读表。回测保持 None → 零影响。
        # 签名：hook(portfolio_id, stock_code, highest_price, bar_time)。
        self.peak_persist_hook: Optional[Callable] = None
        # 峰值「下调」回调（2026-11-25）：现金分红除息时峰值随价格空间同减，
        # 与抬峰 hook 的「只升不降」语义相反，必须走独立入口强制落库。
        # 仅实盘注入；回测不注入（峰值只在内存里）。
        self.peak_adjust_hook: Optional[Callable] = None
        # 日线风控两段式裁定 sink（2026-11-25）：仅实盘日线轮次注入。
        # 签名 sink(phase, ctx, stock_code, pos, close, condition, threshold, bar)；
        # phase = 'preliminary'（15:05，只留档不下单）/ 'final'（16:00，照常下单）。
        self.risk_judgement_sink: Optional[Callable] = None
        # 快照陈旧价闸（2026-12-25，默认开 + 120s）：bar 的 ``stale_prices`` 携带
        # 「平价且成交量不前进」已持续秒数（仅数据源可证时才出现）。超过阈值 →
        # 该持仓**跳过本 bar 全部风控判定**（止损/止盈/移动止损/时间止损）且
        # **不刷新 peak、不落 peak 表**：冻结价既不能触发卖出，也不能把陈旧高价
        # 写成持仓期最高价。只作用于"可证陈旧"，1 分钟级波动绝不命中。
        # 无标记（回测 / TQ 原生 / 自有库 bar）时零读取、行为与接线前逐字一致。
        self.risk_stale_price_guard_enabled: bool = True
        self.risk_stale_price_max_age_seconds: float = STALE_PRICE_MAX_AGE_SECONDS
        # 等权模式「名额闸已跳过」留痕去重（每 bar 每策略一条，避免逐信号刷屏）
        self._eqw_noted: set = set()
        # B（2026-12-25）：T+1 待平仓状态机（默认关）。背景：风控触发的卖单在提交时
        # 被 T+1 可卖量闸整单拒掉（不足一手 → 拒；有余不足整单 → 缩量），引擎不记忆
        # 「风控已触发」，下一根 bar 重新评估；若价格回升、条件不再满足，这笔止损就
        # 永远不执行。开启后：T+1 阻塞时落一个待平仓状态（触发时间/价/原因/目标数量），
        # 次一可卖时点无条件执行且**不再重新评估阈值**；成交或撤单后清除。
        # 关闭（默认）时本状态机全程零写入/零读取，行为与改动前逐字一致。
        self.pending_risk_close_enabled: bool = False
        # {(strategy_id, stock_code): {"trigger_time", "trigger_price", "reason",
        #  "target_qty", "last_update"}}；target_qty 为仍需平掉的股数。
        self._pending_risk_close: Dict[tuple, dict] = {}

    # ---------------- B：T+1 待平仓状态机 ----------------

    def mark_pending_risk_close(
        self, *, strategy_id, stock_code, trigger_time, trigger_price,
        reason, target_qty, signal_type=None,
    ) -> Optional[dict]:
        """登记「风控已触发但 T+1 可卖不足」的待平仓状态（开关关 → 直接返回 None）。

        同键重复登记只抬高目标数量（并发信号/残量），**保留首次触发的时间与价格**
        ——那是「风控判定成立」的时点凭证，不随后续 bar 改写。
        """
        if not self.pending_risk_close_enabled:
            return None
        try:
            qty = int(target_qty or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            return None
        key = (int(strategy_id), str(stock_code))
        item = self._pending_risk_close.get(key)
        if item is None:
            item = {
                "strategy_id": int(strategy_id),
                "stock_code": str(stock_code),
                "trigger_time": trigger_time,
                "trigger_price": trigger_price,
                "reason": reason or "",
                "signal_type": signal_type,
                "target_qty": qty,
                "last_update": trigger_time,
            }
            self._pending_risk_close[key] = item
        else:
            item["target_qty"] = max(int(item.get("target_qty") or 0), qty)
            item["last_update"] = trigger_time
        return item

    def pending_risk_close_items(self) -> List[dict]:
        """全部待平仓项（按 (策略, 代码) 稳定排序，便于逐字段复现）。"""
        return [self._pending_risk_close[k] for k in sorted(self._pending_risk_close)]

    def pending_risk_close_codes(self) -> Dict[int, Set[str]]:
        """{策略 → {代码}}：供引擎把这些代码并入「在途风控卖单」抑制重复触发。"""
        out: Dict[int, Set[str]] = {}
        for item in self._pending_risk_close.values():
            out.setdefault(int(item["strategy_id"]), set()).add(item["stock_code"])
        return out

    def pending_risk_closes_due(self, day) -> List[dict]:
        """触发日**早于** ``day`` 的待平仓项（次一可卖时点；当日触发当日不平）。

        触发时间缺失（历史脏数据）视为到期——宁可早平，不可丢止损。
        """
        due = []
        for item in self.pending_risk_close_items():
            trig = item.get("trigger_time")
            trig_date = getattr(trig, "date", lambda: trig)()
            if trig_date is None or trig_date < day:
                due.append(item)
        return due

    def reduce_pending_risk_close(self, strategy_id, stock_code,
                                  filled_qty) -> Optional[dict]:
        """成交后递减目标数量；减到 0 即清除状态，返回剩余项（None=已清）。"""
        key = (int(strategy_id), str(stock_code))
        item = self._pending_risk_close.get(key)
        if item is None:
            return None
        try:
            left = int(item.get("target_qty") or 0) - int(filled_qty or 0)
        except (TypeError, ValueError):
            left = 0
        if left <= 0:
            self._pending_risk_close.pop(key, None)
            return None
        item["target_qty"] = left
        return item

    def clear_pending_risk_close(self, strategy_id, stock_code,
                                 reason: str = "") -> bool:
        """清除待平仓状态（成交完/撤单/持仓归零/标的不再持有）。"""
        key = (int(strategy_id), str(stock_code))
        item = self._pending_risk_close.pop(key, None)
        if item is None:
            return False
        logger.info(
            "pending risk close cleared: portfolio=%s strategy=%s code=%s "
            "target=%s trigger=%s reason=%s",
            self.portfolio_id, strategy_id, stock_code, item.get("target_qty"),
            item.get("trigger_time"), reason or "-")
        return True

    def restore_pending_risk_close(self, items) -> int:
        """跨重启恢复待平仓状态（只填状态，不做任何交易动作）。"""
        if not self.pending_risk_close_enabled:
            return 0
        n = 0
        for raw in items or []:
            try:
                item = self.mark_pending_risk_close(
                    strategy_id=raw["strategy_id"],
                    stock_code=raw["stock_code"],
                    trigger_time=raw.get("trigger_time"),
                    trigger_price=raw.get("trigger_price"),
                    reason=raw.get("reason"),
                    target_qty=raw.get("target_qty"),
                )
            except Exception:  # noqa: BLE001 — 坏数据不阻断启动
                continue
            if item is not None:
                n += 1
        return n

    def set_recorder(self, recorder) -> None:
        """注入决策采集器（回测/实盘引擎在装配后调用），同步给 risk_manager。"""
        self.recorder = recorder or NULL_RECORDER
        self.risk_manager.recorder = self.recorder
        self.risk_manager.portfolio_id = self.portfolio_id

    # ---------------- 策略级独立现金账（2026-12-26） ----------------

    def strategy_initial_cash(self) -> Dict[int, Decimal]:
        """每策略期初现金 = 组合初始资金 × capital_ratio / Σcapital_ratio。

        与历史策略层资金分配口径逐字一致（Σratio=0 的极端配置退化为均分），
        区别只在后续：本策略的买卖只动本策略现金，不再按比例切分组合现金。
        """
        total = self.account.initial_capital
        sum_ratio = sum((ctx.capital_ratio for ctx in self.strategies), Decimal("0"))
        n = max(len(self.strategies), 1)
        return {
            ctx.strategy_id: (
                total * (ctx.capital_ratio / sum_ratio) if sum_ratio > 0
                else total / Decimal(n)
            )
            for ctx in self.strategies
        }

    def strategy_cash_ledger(self) -> Dict[int, Decimal]:
        """策略级现金账（懒初始化 + 幂等）：返回内部字典本身，调用方只读。

        首次访问（或策略晚于账本创建被追加）时按 ``strategy_initial_cash``
        补齐缺失策略的期初现金；之后只由 ``_apply_strategy_cash`` 增减。
        """
        for sid, amount in self.strategy_initial_cash().items():
            self._strategy_cash.setdefault(sid, amount)
        return self._strategy_cash

    def _apply_strategy_cash(self, trade) -> None:
        """把一笔成交的现金影响记入所属策略的独立现金账。

        口径与 ``Account.apply_trade`` 完全一致（买入扣 金额+佣金+印花税+过户费，
        卖出加 金额−各项费用），保证「Σ策略现金变动 == 组合现金变动」；不属于
        本组合任何策略的成交（跨组合/外部流水）不记账，差异由快照残差口径补齐。
        """
        sid = getattr(trade, "strategy_id", None)
        if sid is None:
            return
        ledger = self.strategy_cash_ledger()
        if sid not in ledger:
            return
        amount = getattr(trade, "amount", None)
        if amount is None:
            return
        fees = (getattr(trade, "commission", Decimal("0"))
                + getattr(trade, "stamp_duty", Decimal("0"))
                + getattr(trade, "transfer_fee", Decimal("0")))
        if getattr(trade, "trade_type", None) == TradeType.BUY:
            ledger[sid] -= amount + fees
        else:
            ledger[sid] += amount - fees

    def credit_strategy_cash(self, strategy_id, amount) -> None:
        """非成交流水（现金分红等）记入所属策略的独立现金账。

        与 ``_apply_strategy_cash`` 同一本账：组合现金由调用方（公司行为/台账）
        先行落账，这里只做策略归属，保证策略层净值不受组合级按比例分摊影响。
        """
        if strategy_id is None or amount is None:
            return
        ledger = self.strategy_cash_ledger()
        if strategy_id not in ledger:
            return
        ledger[strategy_id] += Decimal(str(amount))

    def note_trade(self, trade) -> None:
        """成交回填钩子（回测/实盘共用），两件事：

        1. 把成交现金影响记入该策略的独立现金账（``_apply_strategy_cash``，
           买扣/卖加/费用归属本策略）——策略层净值口径的唯一数据源；
        2. 风控类卖出成交后登记冷静期起算日。只登记止损/止盈/移动止损
           （``_RISK_PRIORITY`` 三类）；公式 CLOSE/REDUCE 不触发冷静期（属策略
           主动调仓，不是风控出场）。登记粒度 = (策略, 代码)，与开仓闸
           ``_risk_cooldown_block`` 同键。

        调用点（均为「成交已记账」之后）：
        - ``BacktestEngine.run`` 成交步 ``engine.execute`` 返回成交后；
        - 实盘 ``OrderMachine._apply_fill`` 回填后；
        - ``LiveEngine.recover`` 从 ``live_trades`` 重放时（重启后冷静期不丢）。
        """
        if trade is None:
            return
        # 策略级独立现金账：任何方向的成交都先记到所属策略（买扣/卖加/费用归属），
        # 策略层净值 = 本策略现金 + 本策略持仓市值，不再由组合现金按比例派生。
        self._apply_strategy_cash(trade)
        if getattr(trade, "trade_type", None) != TradeType.SELL:
            return
        # B（2026-12-25）：持仓已归零 → 待平仓状态随之清除（成交/撤单/外部清仓同口径，
        # 避免状态残留后再次无条件卖出）。开关关闭时本段不执行。
        if self.pending_risk_close_enabled and self._pending_risk_close:
            _key = (getattr(trade, "strategy_id", None),
                    getattr(trade, "stock_code", None))
            if _key in self._pending_risk_close:
                _ctx = self.find_strategy(_key[0]) if _key[0] is not None else None
                _pos = (_ctx.positions.get(_key[1]) if _ctx is not None else None)
                if _pos is None or int(getattr(_pos, "quantity", 0) or 0) <= 0:
                    self.clear_pending_risk_close(
                        _key[0], _key[1], reason="持仓已归零")
        if getattr(trade, "signal_type", None) not in _RISK_PRIORITY:
            return
        t = getattr(trade, "trade_time", None)
        if t is None:
            return
        self._risk_cooldown[(getattr(trade, "strategy_id", None),
                             getattr(trade, "stock_code", None))] = t.date()

    def _risk_cooldown_block(
        self, ctx: StrategyContext, sig: SignalEvent, bar: BarEvent,
    ) -> bool:
        """风控冷静期闸（开新仓路径）：命中返回 True（已记决策事件）。

        按**交易日**推进（``trading_days_between``，周末/节假日正确）。当日卖出
        当日 elapsed=0 → N=1 时拦当日、次日 elapsed=1 放行（「当日算第 1 天」）。
        """
        days = int(self.risk_cooldown_days or 0)
        if days <= 0:
            return False
        last = self._risk_cooldown.get((ctx.strategy_id, sig.stock_code))
        if last is None:
            return False
        elapsed = trading_days_between(last, bar.bar_time.date())
        if elapsed >= days:
            return False
        self._rec("risk_cooldown", "signal_gate", "block", ctx, sig, bar,
                  param_name="risk_cooldown_days",
                  param_value=float(days),
                  actual_value=float(elapsed),
                  message="风控冷静期：%s 于 %s 风控卖出，已过 %d 个交易日 / 剩余 %d 天"
                          "（需 ≥%d 个交易日），不开新仓"
                          % (sig.stock_code, last, elapsed, days - elapsed, days))
        return True

    def _gate_decision(self, trade_time, ctx=None, stock_code=None):
        """开仓/加仓闸门判定：None=放行 / "market"=大盘空头 / "industry"=行业非多头。

        大盘门控语义不变（右移一日、策略级 off 豁免、异常 fail-open）。
        行业门控（2026-11-22，默认关闭）：
        - ``industry_relief``：仅当大盘空头时生效——行业多头放行、行业非多头封堵；
          大盘非空头时不读行业（与关闭时逐位一致）。
        - ``industry_strict``：常开——行业非多头一律封堵；行业多头不覆盖大盘空头。
        行业数据缺失（含个股无法映射）一律 fail-open 放行，并留 WARNING + 决策事件。
        """
        if ctx is not None and getattr(ctx, "market_gate_mode", "inherit") == "off":
            return None
        day = trade_time.date() if hasattr(trade_time, "date") else trade_time
        tracker = self.current_market_gate
        market_blocked = False
        if tracker is not None:
            try:
                market_blocked = bool(tracker.blocks(day))
            except Exception:  # noqa: BLE001
                # 门控查询异常一律放行（fail-open）：不能让基准状态问题变成"永不开仓"
                logger.warning("市场门控查询异常，本次放行（fail-open）", exc_info=True)
                market_blocked = False

        mode = self.industry_gate_mode
        ind = self.current_industry_gate
        if mode == "off" or stock_code is None or ind is None:
            return "market" if market_blocked else None
        if mode == INDUSTRY_RELIEF and not market_blocked:
            return None
        try:
            is_bull = ind.is_bull_for_stock(stock_code, day)
        except Exception:  # noqa: BLE001
            logger.warning("行业状态查询异常，本次放行（fail-open）：%s",
                           stock_code, exc_info=True)
            is_bull = None
        if is_bull is None:
            self._note_industry_missing(stock_code, day, trade_time, ind)
            return "market" if market_blocked else None
        if mode == INDUSTRY_RELIEF:
            return None if is_bull else "industry"
        # industry_strict：大盘空头仍优先，行业多头不覆盖
        if market_blocked:
            return "market"
        return None if is_bull else "industry"

    def _gate_blocks(self, trade_time, ctx=None, stock_code=None) -> bool:
        """市场多空门控闸（含可选行业门控）：True=禁止开仓/加仓。"""
        return self._gate_decision(trade_time, ctx, stock_code) is not None

    def _industry_block_message(self, stock_code, bar, action: str) -> str:
        """行业门控拦截事件文案（含所属行业与当日方向，便于回溯）。"""
        ind = self.current_industry_gate
        if ind is None:
            return "行业门控：行业数据不可用，%s" % action
        day = bar.bar_time.date() if hasattr(bar.bar_time, "date") else bar.bar_time
        code = ind.industry_of(stock_code) or "未知"
        state = ind.state_for_stock(stock_code, day)
        direction = state.direction if state is not None else 0
        return "行业门控(%s)：%s 所属行业 %s 非多头（方向 %d），%s" % (
            self.industry_gate_mode, stock_code, code, direction, action)

    def _industry_state(self, stock_code, bar):
        """个股所属行业的当日生效状态（缺失/异常 → None，调用方按放行处理）。"""
        ind = self.current_industry_gate
        if ind is None:
            return None
        try:
            day = (bar.bar_time.date() if hasattr(bar.bar_time, "date")
                   else bar.bar_time)
            return ind.state_for_stock(stock_code, day)
        except Exception:  # noqa: BLE001
            logger.warning("行业状态查询异常：%s", stock_code, exc_info=True)
            return None

    def _industry_open_weight(self, stock_code, bar) -> Decimal:
        """C 行业强度仓位权重（默认关）：0.5 + 强度/100，夹取 [0.5, 1.5]。

        仅在行业多头时生效；行业非多头/数据缺失 → 1（中性，不放大不缩小）。
        """
        if not self.industry_weight_enabled:
            return Decimal("1")
        state = self._industry_state(stock_code, bar)
        if state is None or not state.is_bull:
            return Decimal("1")
        try:
            weight = Decimal("0.5") + Decimal(str(state.strength)) / Decimal("100")
        except Exception:  # noqa: BLE001
            return Decimal("1")
        return min(Decimal("1.5"), max(Decimal("0.5"), weight))

    def _note_industry_missing(self, stock_code, day, trade_time, tracker) -> None:
        """行业数据缺失留痕（fail-open）：每只股票每进程一条 WARNING + 决策事件。"""
        if stock_code in self._industry_missing_warned:
            return
        if len(self._industry_missing_warned) < 5000:
            self._industry_missing_warned.add(stock_code)
        reason = tracker.missing_for_stock(stock_code, day) or "行业数据缺失"
        logger.warning("行业门控数据缺失，按 fail-open 放行：%s（%s）",
                       stock_code, reason)
        try:
            self.recorder.record(
                gate="industry_gate_missing",
                layer="signal_gate",
                action="skip",
                portfolio_id=self.portfolio_id,
                stock_code=stock_code,
                bar_time=trade_time,
                message=f"行业数据缺失，fail-open 放行：{reason}",
            )
        except Exception:  # noqa: BLE001
            logger.debug("行业门控缺失事件记录失败", exc_info=True)

    def configure_industry(self, settings) -> None:
        """装配组合级行业开关（默认全部关闭 = 不改变任何既有结果）。"""
        cfg = dict(settings or {})
        mode = str(cfg.get("industry_gate_mode") or "off").strip().lower()
        self.industry_gate_mode = mode if mode in INDUSTRY_MODES else "off"
        self.industry_rank_enabled = bool(cfg.get("industry_rank_enabled", False))
        # 名额分配口径（P0，2026-12-07）：缺省 code_order（= 旧行为可复现）；
        # 非法值一律回落默认，杜绝拼写错误静默变成别的分配口径。
        _rank_mode = str(cfg.get("open_rank_mode") or OPEN_RANK_CODE).strip().lower()
        self.open_rank_mode = (
            _rank_mode if _rank_mode in OPEN_RANK_MODES else OPEN_RANK_CODE)
        try:
            self.open_rank_seed = int(
                cfg.get("open_rank_seed", DEFAULT_OPEN_RANK_SEED))
        except (TypeError, ValueError):
            self.open_rank_seed = DEFAULT_OPEN_RANK_SEED
        try:
            self.industry_max_per_industry = max(
                0, int(cfg.get("industry_max_per_industry", 0) or 0))
        except (TypeError, ValueError):
            self.industry_max_per_industry = 0
        self.industry_weight_enabled = bool(cfg.get("industry_weight_enabled", False))
        self.industry_overbought_block = bool(
            cfg.get("industry_overbought_block", False))
        self.industry_trail_tighten_enabled = bool(
            cfg.get("industry_trail_tighten_enabled", False))
        try:
            self.industry_trail_tighten_ratio = Decimal(
                str(cfg.get("industry_trail_tighten_ratio", "0.015")))
        except Exception:  # noqa: BLE001
            self.industry_trail_tighten_ratio = Decimal("0.015")
        try:
            self.industry_bear_reduce_ratio = Decimal(
                str(cfg.get("industry_bear_reduce_ratio", "0") or "0"))
        except Exception:  # noqa: BLE001
            self.industry_bear_reduce_ratio = Decimal("0")
        self.industry_divergence_hint = bool(
            cfg.get("industry_divergence_hint", False))

    def configure_stale_price_guard(self, settings) -> None:
        """装配快照陈旧价闸（``live.risk_stale_price``，默认开 + 120s）。

        键：``enabled``（默认 True）、``max_age_seconds``（默认
        ``STALE_PRICE_MAX_AGE_SECONDS``=120，最小夹到 1s）。缺省/非法一律回落
        默认值——本闸只跳过"已被证明陈旧"的价，配置错误不得放宽或收紧既有口径。
        """
        cfg = dict(settings or {})
        raw_enabled = cfg.get("enabled", True)
        if isinstance(raw_enabled, str):
            self.risk_stale_price_guard_enabled = raw_enabled.strip().lower() in (
                "1", "true", "yes", "on")
        else:
            self.risk_stale_price_guard_enabled = bool(raw_enabled)
        try:
            max_age = float(cfg.get("max_age_seconds", STALE_PRICE_MAX_AGE_SECONDS))
        except (TypeError, ValueError):
            max_age = STALE_PRICE_MAX_AGE_SECONDS
        self.risk_stale_price_max_age_seconds = max(1.0, max_age)

    def _gate_bear_reduce_signals(self, ctx: StrategyContext, bar: BarEvent) -> List[SignalEvent]:
        """空头减仓档：空头连续段内每只持仓减仓一次（默认 0=关闭）。

        大盘档（E3，gate_bear_reduce_ratio）与行业档（F，industry_bear_reduce_ratio）
        共用本入口：同一持仓同日同时命中取 **max(ratio)**，绝不叠加；行业档默认
        关。与开仓闸同源（tracker 右移一日）；策略级 market_gate_mode="off" 跳过。
        只产生 REDUCE 信号，实际数量/整手/T+1/卖出范围仍走既有卖出路径。
        """
        tracker = self.current_market_gate
        market_ratio = self.gate_bear_reduce_ratio or Decimal("0")
        industry_ratio = self.industry_bear_reduce_ratio or Decimal("0")
        ind = self.current_industry_gate
        use_market = tracker is not None and market_ratio > 0
        use_industry = ind is not None and industry_ratio > 0
        if not use_market and not use_industry:
            return []
        if getattr(ctx, "market_gate_mode", "inherit") == "off":
            return []
        market_bear = False
        if use_market:
            try:
                market_bear = bool(tracker.blocks(bar.bar_time.date()))
            except Exception:  # noqa: BLE001
                logger.warning("市场门控减仓查询异常，本 bar 跳过减仓（fail-open）",
                               exc_info=True)
                return []
        if not market_bear and not use_industry:
            # 空头段结束：下次再进空头重新计一次（大盘档单独启用时的原行为）
            self._gate_bear_episode.clear()
            return []
        out: List[SignalEvent] = []
        visited: set = set()
        for stock_code, pos in self._iter_positions(ctx):
            if pos.quantity <= 0 or stock_code not in bar.stocks:
                continue
            key = (ctx.strategy_id, stock_code)
            visited.add(key)
            # 有效减仓比例 = max(大盘档命中, 行业档命中)；禁止叠加。
            ratio = Decimal("0")
            source = None
            if market_bear and market_ratio > 0:
                ratio, source = market_ratio, "market"
            if use_industry and industry_ratio > 0:
                state = self._industry_state(stock_code, bar)
                if (state is not None and state.is_bear
                        and industry_ratio > ratio):
                    ratio, source = industry_ratio, "industry"
            if ratio <= 0:
                # 该持仓已不在任何空头段：下次再进空头重新计一次
                self._gate_bear_episode.discard(key)
                continue
            if key in self._gate_bear_episode:
                continue
            self._gate_bear_episode.add(key)
            sig = SignalEvent(
                strategy_id=ctx.strategy_id,
                stock_code=stock_code,
                signal_name="gate_bear_reduce",
                signal_type=SignalType.REDUCE,
                bar_time=bar.bar_time,
                reduce_ratio=ratio,
            )
            out.append(sig)
            if source == "industry":
                self._rec("industry_bear_reduce", "signal_gate", "reduce",
                          ctx, sig, bar,
                          param_name="industry_bear_reduce_ratio",
                          param_value=float(ratio),
                          message="行业门控空头：本段首次按 %s 减仓" % fmt_pct(ratio))
            else:
                self._rec("market_gate_bear_reduce", "signal_gate", "reduce",
                          ctx, sig, bar,
                          param_name="market_gate_bear_reduce_ratio",
                          param_value=float(ratio),
                          message="市场门控空头：本段首次按 %s 减仓" % fmt_pct(ratio))
        if use_industry:
            # 已清仓的旧键清掉，避免同一股票日后重新买入时被"本段已减"误抑制
            for stale in [k for k in self._gate_bear_episode
                          if k[0] == ctx.strategy_id and k not in visited]:
                self._gate_bear_episode.discard(stale)
        return out

    def _book_guard(self):
        """账本锁上下文（P0-2）：实盘返回注入的 RLock，回测返回 nullcontext。

        只用于包裹「遍历 positions + 读持仓字段」的短临界区；公式求值、下单、
        决策事件落库一律在锁外，避免阻塞 deals 回填。
        """
        lock = self.book_lock
        return lock if lock is not None else nullcontext()

    def _iter_positions(self, ctx: StrategyContext):
        """并发安全的持仓键值快照（P0-2）。

        实盘 deals 池在另一线程插入新仓/镜面数量，直接迭代 dict 会抛
        ``RuntimeError: dictionary changed size during iteration``（被 _on_bar 的
        宽 except 吞成一行 handle_bar error，整批信号与风控丢失）。持账本锁拷
        ``list(...)`` 拿稳定视图；回测无锁时只做拷贝（开销与原来同量级）。
        """
        lock = self.book_lock
        if lock is None:
            return list(ctx.positions.items())
        with lock:
            return list(ctx.positions.items())

    @property
    def fee_reserve_enabled(self) -> bool:
        return self._fee_reserve_enabled

    @fee_reserve_enabled.setter
    def fee_reserve_enabled(self, enabled: bool) -> None:
        """开关与账户买入费率原子同步：置 True 从 cost_params 写入 buy_fee_cfg
        （缺一不写，保持不启用）；置 False 清回 None（审批恢复仅价×量原行为）。

        与 execution_engine 的费用感知兜底（_fit_buy_qty_to_cash）不冲突：
        前者让 approve_order 审批即含佣（更早、更精确），后者是成交前最终
        兜底钳制（防任何路径遗漏）。"""
        self._fee_reserve_enabled = bool(enabled)
        if enabled:
            min_comm = self.cost_params.get("min_commission")
            buy_rate = self.cost_params.get("buy_commission_rate")
            if min_comm is not None and buy_rate is not None:
                self.account.buy_fee_cfg = (min_comm, buy_rate)
                # 过户费（双向）与成交计费同口径，避免审批额度少算费用
                self.account.buy_transfer_fee_rate = Decimal(str(
                    self.cost_params.get("transfer_fee_rate", 0) or 0))
        else:
            self.account.buy_fee_cfg = None
            self.account.buy_transfer_fee_rate = Decimal("0")

    def _lot(self, stock_code: str) -> int:
        """本组合当前配置下该标的的交易手数（转债 10 张 / 股票 100 股）。"""
        return lot_size_for(stock_code, self.bond_lot_enabled)

    def _rec(self, gate: str, layer: str, action: str, ctx: StrategyContext,
             sig: SignalEvent, bar: BarEvent, **kw) -> None:
        """记录一条信号/风控层闸门事件（带策略/股票/bar 时间公共字段）。"""
        self.recorder.record(
            gate=gate, layer=layer, action=action,
            portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
            stock_code=sig.stock_code, bar_time=bar.bar_time, **kw,
        )

    def sell_unauthorized(self, stock_code: str, pos) -> bool:
        """该持仓的卖出是否会被「未授权代卖」收窄为 0（只记录不下单）。

        与 ``_scope_sell_quantity`` 的判定条件保持一致，供风控裁定留档使用：终审
        表必须能看出「触发了但按口径不卖」，否则 16:00 终审显示「已触发」而实际
        没有委托，运维无法区分「漏单」与「未授权只记录」。
        """
        if self.sell_scope != "platform_only":
            return False
        if stock_code in self.sell_scope_authorized:
            return False
        return max(0, int(getattr(pos, "platform_quantity", 0) or 0)) <= 0

    def _scope_sell_quantity(
        self, ctx: StrategyContext, sig: SignalEvent, bar: BarEvent,
        pos: Position, intent: int,
    ) -> int:
        """按卖出范围口径收窄意图数量（full 原样返回 / platform_only 夹到平台仓）。

        - full（默认）：返回意图量，行为与改动前逐字一致。
        - platform_only：若该代码在 ``sell_scope_authorized`` 内（按标的授权代卖，
          见 live_position_scope 表）→ 原样返回意图量（整仓可卖量）；否则返回
          min(意图量, Position.platform_quantity)——只卖平台自己买入且尚未平掉的
          部分；platform_quantity<=0（纯外部/手工仓）返回 0，并记一条
          gate=sell_scope / action=skip 决策事件（同一组合策略同一只票每交易日
          只记一条，避免每根 bar 刷屏）+ 每日首条 warn 告警。
        阈值判定（止损/止盈/移动止损）仍在 _check_risks 按整仓成本计算，本方法只
        收窄卖出数量（已知偏差：可能出现「按整仓成本触发、只卖平台那部分」）。
        """
        intent = max(0, int(intent))
        if self.sell_scope != "platform_only":
            return intent
        if sig.stock_code in self.sell_scope_authorized:
            # 已授权代卖：按整仓可卖量放行；T+1/涨跌停/审批/时点等下游闸门照旧
            return intent
        platform = max(0, getattr(pos, "platform_quantity", 0))
        if platform <= 0:
            day = bar.bar_time.date() if getattr(bar, "bar_time", None) else None
            price = self._bar_close(bar, sig.stock_code)
            amplitude = self._price_amplitude(pos, price)
            rule = self._signal_rule(sig)
            key = (ctx.strategy_id, sig.stock_code, day)
            if key not in self._sell_scope_skipped:
                self._sell_scope_skipped.add(key)
                self._rec(
                    "sell_scope", "signal_gate", "skip", ctx, sig, bar,
                    requested_qty=intent,
                    final_qty=0,
                    actual_value=amplitude,
                    message=(
                        "风控已触发但未代卖：规则=%s，触发价=%s，整仓成本=%.3f，"
                        "触发幅度=%s，整仓=%d 股，请求卖出=%d 股；"
                        "live_sell_scope=platform_only、平台仓=0 且该标的未授权"
                        "代卖，下单前数量收窄为 0（可在持仓表开启「代卖授权」）"
                        % (rule or "—",
                           "%.3f" % price if price is not None else "—",
                           float(getattr(pos, "avg_cost", 0) or 0),
                           "%+.2f%%" % amplitude if amplitude is not None else "—",
                           int(getattr(pos, "quantity", 0) or 0), intent)
                    ),
                )
            # 显式告警：按 (会话, 代码, 交易日) 每日首条（信号事件本身可能每 bar 重触发）
            if day is not None and self.scope_skip_notify is not None:
                nkey = (sig.stock_code, day)
                if nkey not in self._scope_skip_notified:
                    self._scope_skip_notified.add(nkey)
                    try:
                        self.scope_skip_notify(sig, pos, bar, intent, price, amplitude)
                    except Exception:  # noqa: BLE001 — 告警失败不影响风控/交易
                        logger.warning("sell_scope 跳过告警发送失败", exc_info=True)
            return 0
        return min(intent, platform)

    @staticmethod
    def _signal_rule(sig: SignalEvent) -> str:
        """信号规则名（STOP_LOSS / TRAILING_STOP / TAKE_PROFIT…），供告警与事件展示。"""
        rule = getattr(sig, "signal_type", "")
        return str(getattr(rule, "value", rule) or "")

    @staticmethod
    def _bar_close(bar: BarEvent, stock_code: str) -> Optional[float]:
        """本根 bar 该票收盘价（实盘残缺 bar 可能不含该票 → None）。"""
        stocks = getattr(bar, "stocks", None) or {}
        row = stocks.get(stock_code) or {}
        try:
            close = row.get("close")
            return float(close) if close is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _price_amplitude(pos: Position, price: Optional[float]) -> Optional[float]:
        """相对整仓成本价（avg_cost）的触发幅度（%）。"""
        avg = float(getattr(pos, "avg_cost", 0) or 0)
        if price is None or avg <= 0:
            return None
        return round((price / avg - 1.0) * 100.0, 2)

    def on_bar(
        self,
        bar: BarEvent,
        signal_cache: Optional[Dict] = None,
        period: Optional[str] = None,
        inflight_opens: Optional[Dict[int, set]] = None,
        mismatched_risk: bool = False,
        inflight_risk_sells: Optional[Dict[int, set]] = None,
        risk_only: bool = False,
        skip_external_risk: bool = False,
    ) -> List[OrderEvent]:
        """处理一根 bar：取信号 + 风控检查 + 优先级排序 → 返回待执行订单列表。

        订单在下一个 bar 的 open 成交（由 BacktestEngine 调度）。
        信号优先级：风控（止损/止盈/移动止损）> 公式；公式内 CLOSE>REDUCE>ADD>OPEN。
        风控清仓后公式信号不再执行。
        period：C6 按周期节拍驱动——非 None 时只处理 period 相同的策略
        （实盘 5m 边界 bar 不触发 1m 策略，避免风控单串周期）；None=全部（回测/旧调用）。
        inflight_opens：strategy_id → 在途未成交 BUY 的股票集合（实盘引擎从
        _pending_orders 注入）。OPEN 闸门把在途单也计入 max_positions；
        回测不传（上一 bar 队列已在成交步全部落账/丢弃），本 bar 内
        排队的 OPEN 由内部累计跟踪。
        mismatched_risk：错周期 bar 是否跑风控。False 时周期不匹配的策略只更新
        价格快照，不评估止损/止盈/移动止损（周线/月线同样只在自身周期边界评估）。
        默认 False：回测与实盘同口径（实盘由会话三态
        `live_sessions.intraday_mismatched_risk_enabled` 解析后传入：NULL（未显式设置）
        一律为关闭，不因会话内存在分钟策略自动开启；显式值优先。
        14:51 提前收盘价轮次同样显式传 False）。
        risk_only：只跑风控、不跑公式信号（2026-11-25 日线 16:00 终审专用）：
        终审重算风控时不得重复产生公式单/资金占用变化，故 include_signals=False。
        inflight_risk_sells：strategy_id → 在途未结清的风控卖单股票集合（回测
        BacktestEngine 从 deferred 队列注入，含缩量未成交残量）。命中时该票本 bar
        只刷新峰值、不再评估风控、不重复产生 trigger 事件与订单——残量由原单在
        后续 bar 继续分批成交（对齐实盘 `inflight_sell` 去重语义）。默认 None=旧行为。
        skip_external_risk：外部信号单合成 bar 专用（2026-11-30）——只驱动公式
        信号，不跑止损/止盈/移动止损。信号价来自通达信预警（可能落后数分钟），
        若拿它做风控判定会当天误触移动止损/止盈；风控留给下一根真实行情 bar 按
        真实价评估。默认 False=行为逐字不变（回测/公式信号路径不受影响）。
        """
        # 工作副本：本 bar 处理过程中每排一个 OPEN 就地登记，同 bar 后续信号可见
        inflight: Dict[int, set] = {
            sid: set(codes) for sid, codes in (inflight_opens or {}).items()
        }
        # 资金池：本 bar 的额度占用从零开始（默认无额度时该 dict 恒空，零开销）。
        self._budget_committed.clear()
        # 等权模式留痕去重：每 bar 重置（每策略每 bar 至多一条「名额闸已跳过」）
        self._eqw_noted.clear()
        # W2 动态仓位：本 bar 组合总净值（现金 + 持仓按最近已知价市值），
        # _strategy_fund 据此按 capital_ratio 分配策略资金（fixed 模式不使用）。
        self._bar_equity = self.total_value(bar)
        # 时点池：持仓被调出只留痕（每票一次），退出交给风控/公式卖出，不强平。
        self.note_pool_exits(bar)
        # B4：任一策略开启择优轮动时，逐股票积累收盘价历史供动量计算（未开启零开销
        # 跳过）。close<=0 为停牌/无数据伪影，不采用。cap 取各策略窗口最大值 +2。
        rot_cap = max(
            (c.rotation_momentum_bars for c in self.strategies if c.rotation_enabled),
            default=0,
        )
        if rot_cap:
            self._feed_price_history(bar, rot_cap + 2)
        # 终审重算（risk_only）不重复消费熔断处置单：15:05 轮次已消费，重算只补风控
        orders: List[OrderEvent] = (
            [] if risk_only else self._breaker_disposal_orders(bar))
        # P0（2026-12-07）：开仓名额分配统一入口。所有策略的 OPEN 先收集，全部
        # 策略处理完后按 open_rank_mode 统一排序并分配名额；不再依赖
        # industry_rank_enabled 才收集（该开关现在只控制「同行业持仓上限」）。
        deferred_opens: list = []
        processed_ids: set = set()
        for ctx in self.strategies:
            skip_risk = (inflight_risk_sells or {}).get(ctx.strategy_id) or set()
            if period is not None and ctx.period != period:
                # 周期不匹配：默认只更新价格快照，公式信号仍锁策略周期（W4 防
                # 混合周期前视语义不变）。mismatched_risk=True 时才按当前 bar 价
                # 盘中核算风控（实盘会话可显式打开）：实盘快照合成 1m bar → 日线
                # 策略持仓获得盘中风控；回测日线数据无 1m bar → 行为与历史一致。
                # 默认 False 两端同口径（AGENTS「错周期风控默认关闭」）。
                # A（2026-12-25）：风控评估周期与信号周期解耦——当前 bar 周期命中
                # 该策略的 risk_eval_periods（默认 = 策略自身周期，故默认下此判断
                # 恒不成立）时，同样只跑风控、不跑公式信号。信号仍锁 ctx.period。
                if mismatched_risk or period in ctx.effective_risk_eval_periods():
                    orders.extend(self._process_strategy(
                        ctx, bar, signal_cache, inflight, include_signals=False,
                        skip_risk_codes=skip_risk))
                continue
            strat_orders = self._process_strategy(
                ctx, bar, signal_cache, inflight, skip_risk_codes=skip_risk,
                open_sink=deferred_opens, include_signals=not risk_only,
                include_risks=not skip_external_risk)
            orders.extend(strat_orders)
            if not risk_only:
                processed_ids.add(ctx.strategy_id)
            # follow_master 状态镜像：slave 处理完自身信号后，对"master 已不再持有"的
            # 持仓股全平（本 bar 已自行卖出的股票去重）。以 master 的已成交持仓为准，
            # 故重启安全、跨周期闭环、REDUCE 不触发（master 仍持仓）。
            # risk_only（16:00 终审重算）跳过：该轮只补风控裁定，不重复生成镜像单
            # （15:05 已生成过，重复生成只会撞 deferred 去重、徒增噪音）。
            if (not risk_only and ctx.role == "slave"
                    and ctx.slave_exit_mode == "follow_master"):
                already_sold = {
                    o.stock_code for o in strat_orders
                    if o.trade_type == TradeType.SELL
                }
                orders.extend(self._follow_master_state(ctx, bar, already_sold))
        # P0：全部策略收集完成后统一排序 + 分配名额（max_holdings/max_positions/
        # 数量/额度闸门仍在 _signal_to_order 内逐条生效，失败不占位、自动回补）。
        if deferred_opens:
            orders.extend(self._allocate_open_slots(deferred_opens, bar, inflight))
        # 信号持续天数轴每 bar 滚动：本 bar 未再出现的 OPEN 记录即失效
        # （只清理本 bar 实际处理过的策略：实盘按 period 过滤时，未处理的策略
        #  信号天数不得被清零）
        self._prune_open_signals(processed_ids)
        # 主从同 bar 时序守卫：slave 的 OPEN 门禁查的是 master 的"已成交"持仓
        # （_has_position），当 master 在本 bar 也决定清仓某股时（其 SELL 尚未成交，
        # 门禁误判 master 仍持有）→ slave 会买入 master 正卖出的同一只股票，违背
        # "从策略只能买入主策略当前持有的同一只股票"。此处按"本 bar 生成的订单"后扫：
        # master 全平某股（CLOSE/止损/止盈/移动止损）→ 剥掉同 bar slave 的 OPEN BUY。
        # 覆盖 master 先于/后于 slave 处理的任意顺序（订单已全部生成，顺序无关）。
        if orders:
            master_full_sells = set()
            for o in orders:
                if (
                    o.trade_type == TradeType.SELL
                    and o.signal_type in _FULL_CLOSE_TYPES
                ):
                    oc = self._find_strategy_by_id(o.strategy_id)
                    if oc is not None and oc.role == "master":
                        master_full_sells.add(o.stock_code)
            if master_full_sells:
                kept: List[OrderEvent] = []
                for o in orders:
                    if (
                        o.trade_type == TradeType.BUY
                        and o.signal_type == SignalType.OPEN
                        and o.stock_code in master_full_sells
                    ):
                        ctx = self._find_strategy_by_id(o.strategy_id)
                        if ctx is not None and ctx.role == "slave":
                            self.recorder.record(
                                gate="slave_master_selling", layer="signal_gate",
                                action="block",
                                portfolio_id=self.portfolio_id,
                                strategy_id=o.strategy_id,
                                stock_code=o.stock_code, bar_time=o.bar_time,
                                param_name="master_strategy_id",
                                param_value=ctx.master_strategy_id,
                                message="从策略 OPEN 拦截：主策略本 bar 同步清仓 %s，"
                                        "禁止同 bar 买入" % o.stock_code,
                            )
                            continue
                    kept.append(o)
                orders = kept
        # 熔断/日内亏损暂停期间：剥掉新开仓 BUY，保留 SELL（止损/止盈/CLOSE/REDUCE）。
        # §88：熔断期间不清仓，仅暂停新开仓。DEBUG——熔断期每 bar 每 BUY 都会触发，
        # INFO 会刷屏；DEBUG 供排查"为何 BUY 信号没下单"（被剥的 BUY 不进返回列表，
        # 上层 live_engine 的 signal SSE 也不会发，故此处是唯一可见点）。
        if self.risk_manager.is_trading_halted():
            stripped = [o for o in orders if o.trade_type == TradeType.BUY]
            if stripped:
                logger.debug(
                    "portfolio %s 熔断/日内暂停中：剥掉 %d 个 BUY 新开仓 "
                    "(保留 SELL 止损/平仓)：%s",
                    self.portfolio_id, len(stripped),
                    ", ".join("%s/%s" % (o.stock_code, o.signal_name) for o in stripped),
                )
                # 区分根因熔断（max_drawdown）还是日内亏损暂停，挂对应调参名
                if self.risk_manager.circuit_breaker_active:
                    p_name, p_val = "max_drawdown", float(self.risk_manager.max_drawdown)
                else:
                    p_name, p_val = "daily_loss_limit", float(self.risk_manager.daily_loss_limit)
                for o in stripped:
                    self.recorder.record(
                        gate="halted_buy_strip", layer="portfolio_risk", action="strip",
                        portfolio_id=self.portfolio_id, strategy_id=o.strategy_id,
                        stock_code=o.stock_code, bar_time=o.bar_time,
                        param_name=p_name, param_value=p_val,
                        requested_qty=o.quantity,
                        message="熔断/日内暂停中剥掉 BUY 新开仓 %s（%s）" % (
                            o.stock_code, o.signal_name),
                    )
            orders = [o for o in orders if o.trade_type != TradeType.BUY]
        return orders

    def _breaker_disposal_orders(self, bar: BarEvent) -> List[OrderEvent]:
        """D4（2026-11-18）：熔断/日亏触发后的减半仓或清仓处置单。

        只在 risk_manager.pending_disposal 被置位后的第一根 bar 生成一次；
        `half` 按整手向下取半（100 股一手，转债按组合 lot），不足一手跳过；
        `liquidate` 全平。默认 halt/notify 不生成，行为与改动前一致。
        回测按下一 bar open 成交，实盘当根提交，两端同源。
        """
        action = getattr(self.risk_manager, "pending_disposal", None)
        if action not in ("half", "liquidate"):
            return []
        self.risk_manager.pending_disposal = None
        orders: List[OrderEvent] = []
        for ctx in self.strategies:
            for stock_code, pos in self._iter_positions(ctx):
                quantity = int(getattr(pos, "quantity", 0) or 0)
                if quantity <= 0:
                    continue
                lot = self._lot(stock_code)
                if action == "liquidate":
                    sell_qty = quantity
                else:
                    sell_qty = ((quantity // 2) // lot) * lot
                    if sell_qty <= 0:
                        continue
                close = (bar.stocks.get(stock_code) or {}).get("close")
                price = _order_price(bar, stock_code, close)
                if price is None or price <= 0:
                    # 取价梳理 F6：无价跳过必须留痕（旧实现静默 continue，
                    # 熔断清仓会表现为「什么都没发生」，复盘无法区分行情缺失
                    # 与策略未触发；不改变控制流）。
                    self.recorder.record(
                        gate="breaker_action", layer="portfolio_risk",
                        action="skip", portfolio_id=self.portfolio_id,
                        strategy_id=ctx.strategy_id, stock_code=stock_code,
                        bar_time=bar.bar_time, param_name="breaker_action",
                        value=close,
                        message="熔断处置跳过：无有效价格（close=%r），"
                                "无法生成本次 %s 卖单" % (close, action),
                    )
                    continue
                orders.append(OrderEvent(
                    strategy_id=ctx.strategy_id,
                    portfolio_id=self.portfolio_id,
                    stock_code=stock_code,
                    trade_type=TradeType.SELL,
                    signal_type=SignalType.CLOSE,
                    signal_name="breaker_%s" % action,
                    quantity=sell_qty,
                    price=price,
                    bar_time=bar.bar_time,
                    period=bar.period,
                ))
                self.recorder.record(
                    gate="breaker_action", layer="portfolio_risk",
                    action=action, portfolio_id=self.portfolio_id,
                    strategy_id=ctx.strategy_id, stock_code=stock_code,
                    bar_time=bar.bar_time, param_name="breaker_action",
                    requested_qty=quantity, final_qty=sell_qty,
                    message="熔断/日亏触发处置（%s）：%s %s → %d 股" % (
                        action, ctx.strategy_id, stock_code, sell_qty),
                )
        if orders:
            logger.warning(
                "portfolio %s 熔断处置 %s：生成 %d 个卖出单",
                self.portfolio_id, action, len(orders))
        return orders

    def _note_open_signal(self, ctx: StrategyContext, sig: SignalEvent,
                          bar: BarEvent) -> None:
        """登记本 bar 出现的 OPEN 信号（用于「个股信号持续天数」排序键）。"""
        key = (ctx.strategy_id, sig.stock_code)
        day = bar.bar_time.date()
        self._open_signal_first_seen.setdefault(key, day)
        self._open_signal_seen.add(key)

    def _open_signal_age(self, strategy_id: int, code: str, day: date) -> int:
        first = self._open_signal_first_seen.get((strategy_id, code))
        return max(0, (day - first).days) if first is not None else 0

    def _prune_open_signals(self, strategy_ids: Optional[set] = None) -> None:
        """清理本 bar 未再出现的信号持续天数，避免旧记录把天数虚高。

        ``strategy_ids``：本 bar 实际处理过的策略集合（实盘按 period 过滤时，
        未处理的策略不许被清空——否则日线策略的信号天数会被每根 1m bar 重置为 0）。
        None=全部（回测/旧调用）。
        """
        stale = [k for k in self._open_signal_first_seen
                 if (strategy_ids is None or k[0] in strategy_ids)
                 and k not in self._open_signal_seen]
        for key in stale:
            self._open_signal_first_seen.pop(key, None)
        self._open_signal_seen.clear()

    def _industry_exposure(self, ind, inflight) -> Dict[str, int]:
        """当前行业敞口（已有持仓 + 在途买单），用于同行业上限计数。"""
        codes = set()
        for ctx in self.strategies:
            for code, pos in self._iter_positions(ctx):
                if pos.quantity > 0:
                    codes.add(code)
        for pending in (inflight or {}).values():
            codes.update(pending)
        counts: Dict[str, int] = {}
        for code in codes:
            industry = ind.industry_of(code)
            if industry:
                counts[industry] = counts.get(industry, 0) + 1
        return counts

    def _portfolio_held_codes(self) -> set:
        """组合口径已持仓代码（跨策略按代码去重，主从同票只计一次）。"""
        return {
            code for c in self.strategies
            for code, pos in self._iter_positions(c) if pos.quantity > 0
        }

    def _open_rank_key(self, ctx: StrategyContext, sig: SignalEvent,
                       bar: BarEvent, day: date, ind, mode: str):
        """名额分配排序键。

        - code_order      ：保持信号到达顺序（= 池内代码升序，旧行为）；
        - random          ：固定种子哈希打散（可复现的「随机」对照臂，无前视）；
        - industry        ：行业领先天数↓ → 行业强度↓ → 个股信号持续天数↓ →
                            信号时间↑ → 代码↑；
        - signal_strength ：个股信号持续天数↓ → 行业领先天数↓ → 行业强度↓ →
                            信号时间↑ → 代码↑（行业数据仅作次级仲裁）。
        末两级始终保证全序、结果确定。
        """
        if mode == OPEN_RANK_CODE:
            return 0
        if mode == OPEN_RANK_RANDOM:
            seed = self.open_rank_seed
            raw = ("%s:%s" % (seed, sig.stock_code)).encode("utf-8")
            return hashlib.sha256(raw).hexdigest()
        lead, strength = 0, 0.0
        if ind is not None:
            try:
                lead = ind.bull_dur_for_stock(sig.stock_code, day)
                strength = ind.strength_for_stock(sig.stock_code, day)
            except Exception:  # noqa: BLE001
                lead, strength = 0, 0.0
        age = self._open_signal_age(ctx.strategy_id, sig.stock_code, day)
        tail = (getattr(sig, "bar_time", bar.bar_time), sig.stock_code)
        if mode == OPEN_RANK_SIGNAL:
            return (-age, -lead, -strength) + tail
        return (-lead, -strength, -age) + tail

    def _rec_open_slots(self, ordered: list, bar: BarEvent, allocated: int,
                        capacity: Optional[int], ind, day: date,
                        taken: Optional[list] = None,
                        rank_of: Optional[dict] = None) -> None:
        """名额分配汇总事件（每 bar 至多一条）。

        携带 rank/candidates/slot_capacity/allocated 四要素：actual_value=已分配数，
        param_value=组合剩余容量，message 内含候选数、排序前 3 名及其排序键，以及
        落选者的位次（回答「n 选 k，这只排第 r」）。

        只在「本 bar 至少 1 个候选」时记录（回测）：单候选 bar 也要计入漏斗分母，
        否则 ``allocated``（只统计竞争 bar）与 ``open_fills``（统计全部成交）跨口径，
        会算出 >100% 的「名额→成交率」。实盘（``record_all_allocations`` 默认关）
        仍只在 ≥2 个候选时记录，避免逐 bar 单候选事件灌库。逐 bar 一条而非逐候选。
        """
        if not ordered:
            return
        if len(ordered) < 2 and not self.record_all_allocations:
            return
        top = []
        for ctx, sig in ordered[:3]:
            age = self._open_signal_age(ctx.strategy_id, sig.stock_code, day)
            lead, strength = 0, 0.0
            if ind is not None:
                try:
                    lead = ind.bull_dur_for_stock(sig.stock_code, day)
                    strength = ind.strength_for_stock(sig.stock_code, day)
                except Exception:  # noqa: BLE001
                    lead, strength = 0, 0.0
            top.append("%s(领先%sd/强度%.0f/信号%sd)"
                       % (sig.stock_code, lead, strength, age))
        missed = ""
        if taken is not None and rank_of:
            rejected = [("%s#%d" % (sig.stock_code, rank_of.get(id(sig), 0)))
                        for ctx, sig in ordered
                        if sig.stock_code not in taken][:6]
            if rejected:
                missed = "；落选 " + "、".join(rejected)
        self.recorder.record(
            gate="open_slot_allocation", layer="signal_gate", action="allocate",
            portfolio_id=self.portfolio_id, bar_time=bar.bar_time,
            param_name="open_rank_mode",
            param_value=None if capacity is None else float(capacity),
            actual_value=float(allocated),
            # 本事件的两个 qty 字段表示「候选数/分配数」（不是股数），供 P2 漏斗
            # 直接聚合；其他 gate 仍保持股数语义（summarize_decisions 已排除该
            # gate 的数量汇总，避免污染调参统计表）。
            requested_qty=len(ordered), final_qty=allocated,
            # 2026-12-18：同股多策略各持一仓是「独立虚拟持仓」的正常语义，
            # allocated 记的是订单数、taken 可能含重复代码。补一项「去重只数」，
            # 让「实得 20 单但只有 18 只不同股票」可解释，不改任何分配行为。
            message="名额分配[%s]：候选 %d / 组合剩余容量 %s / 实得 %d 单（%d 只不同股票）；"
                    "排序前 %d：%s%s"
                    % (self.open_rank_mode, len(ordered),
                       "不限" if capacity is None else capacity,
                       allocated, len(set(taken)),
                       len(top), "、".join(top), missed),
        )

    def _allocate_open_slots(self, candidates: list, bar: BarEvent,
                             inflight: Dict[int, set]) -> List[OrderEvent]:
        """开仓名额分配的**唯一入口**（P0，2026-12-07；普通/行业排序两路径合并）。

        旧实现有两条互不一致的路径：默认按池内代码升序逐条转单（max_holdings
        只数已成交持仓、不数同 bar 已分配 → 可超开），开启 industry_rank 时另走
        ``_execute_ranked_opens`` 又自己维护一套持仓集合（与 max_positions 闸口径
        不一致）。且「名额先于可成交性」：量不足/额度不足的单占位后不回补。

        本入口统一为：先按 open_rank_mode 排序，再逐条交给 ``_signal_to_order``
        （max_holdings/max_positions/数量/额度闸门都在其内，且只有真正产出订单
        才登记 inflight）→ 失败不占位、后续候选自动回补名额。

        open_rank_mode：
        - code_order（默认）：保持到达顺序 = 池内代码升序（旧行为可复现）；
        - random：固定种子哈希打散（可复现的随机对照臂）；
        - industry：行业领先天数↓ → 行业强度↓ → 个股信号持续天数↓ → 信号时间↑
          → 代码↑。行业数据不可用时前三项恒为 0，退化为后两级 —— 确定性，
          不是随机。
        同行业持仓上限仍由 ``industry_rank_enabled`` 显式开启（该开关原有语义）。
        """
        if not candidates:
            return []
        ind = self.current_industry_gate
        day = bar.bar_time.date()
        mode = self.open_rank_mode
        cap = (int(self.industry_max_per_industry or 0)
               if self.industry_rank_enabled and ind is not None else 0)
        counts = self._industry_exposure(ind, inflight) if cap > 0 else {}

        if mode in (OPEN_RANK_INDUSTRY, OPEN_RANK_SIGNAL):
            ordered = sorted(
                candidates,
                key=lambda item: self._open_rank_key(
                    item[0], item[1], bar, day, ind, mode))
        else:
            ordered = sorted(
                enumerate(candidates),
                key=lambda pair: (self._open_rank_key(
                    pair[1][0], pair[1][1], bar, day, ind, mode), pair[0]))
            ordered = [item for _, item in ordered]

        held_codes = self._portfolio_held_codes()
        capacity = (max(0, int(self.max_holdings) - len(held_codes))
                    if self.max_holdings else None)

        orders: List[OrderEvent] = []
        allocated = 0
        taken: List[str] = []
        rank_of = {id(sig): idx + 1 for idx, (ctx, sig) in enumerate(ordered)}
        for ctx, sig in ordered:
            industry = ind.industry_of(sig.stock_code) if ind is not None else None
            if cap > 0 and industry and counts.get(industry, 0) >= cap:
                self._rec(
                    "industry_cap", "signal_gate", "block", ctx, sig, bar,
                    param_name="industry_max_per_industry",
                    param_value=float(cap),
                    actual_value=float(counts.get(industry, 0)),
                    message="同行业持仓上限：行业 %s 已持有/在途 %d ≥ %d，%s 不开新仓"
                            % (industry, counts.get(industry, 0), cap, sig.stock_code),
                )
                continue
            new_orders = self._signal_to_order(ctx, sig, bar, inflight, set())
            if not new_orders:
                # 未产出订单（持仓/名额/数量/额度任一闸拒绝）→ 不占名额，后续候选回补
                continue
            orders.extend(new_orders)
            allocated += 1
            taken.append(sig.stock_code)
            if industry:
                counts[industry] = counts.get(industry, 0) + 1
        self._rec_open_slots(ordered, bar, allocated, capacity, ind, day,
                             taken=taken, rank_of=rank_of)
        return orders

    def forced_close_orders(
        self, bar: BarEvent, mapping: Dict[int, Set[str]],
        new_open_qty: Optional[Dict[int, Dict[str, int]]] = None,
    ) -> List[OrderEvent]:
        """反转平仓（规范 3.6 ``close_next_open``）：按策略生成 SELL 订单。

        只生成 SELL，不评估公式信号与风控——调用方在 14:50 收盘复核后单独驱动，
        并以 ``post_close=True`` 提交，由既有 deferred 机制在下一交易日首根 bar
        放行（A 股 T+1，次日开盘为最早可卖时点）。三源去重（风控 > 策略 > 反转）
        由调用方在提交前完成；本方法只按持仓生成卖单，不叠加数量。

        护栏①（2026-11-23）：只撤「本轮新开仓」。``new_open_qty`` 为调用方按
        当日 BUY 成交汇总的 (策略 → 代码 → 股数)；缺省时退化为当日持仓分桶
        ``pos._lots[today]``。当日之前就有的既有仓一律不动，可卖量为 0 则跳过。
        """
        orders: List[OrderEvent] = []
        if not mapping:
            return orders
        self._bar_equity = self.total_value(bar)
        bar_day = (bar.bar_time.date()
                   if getattr(bar, "bar_time", None) is not None else None)
        for strategy_id, codes in mapping.items():
            ctx = self.find_strategy(strategy_id)
            if ctx is None or not codes:
                continue
            for code in sorted(codes):
                if code not in bar.stocks:
                    continue
                pos = ctx.positions.get(code)
                if pos is None or pos.quantity <= 0:
                    continue
                if new_open_qty is not None:
                    new_qty = int(
                        (new_open_qty.get(strategy_id) or {}).get(code, 0) or 0)
                else:
                    new_qty = int(
                        (getattr(pos, "_lots", {}) or {}).get(bar_day, 0) or 0)
                if new_qty <= 0:
                    logger.debug(
                        "反转平仓跳过 %s/%s：当日无新开仓（既有仓不动）",
                        strategy_id, code,
                    )
                    continue
                sig = SignalEvent(
                    strategy_id=strategy_id,
                    stock_code=code,
                    signal_name="reversal_close",
                    signal_type=SignalType.CLOSE,
                    bar_time=bar.bar_time,
                )
                orders.extend(self._signal_to_order(
                    ctx, sig, bar, {}, set(), quantity_cap=new_qty))
        return orders

    def _process_strategy(
        self, ctx: StrategyContext, bar: BarEvent, signal_cache,
        inflight: Dict[int, set], include_signals: bool = True,
        skip_risk_codes: Optional[set] = None,
        open_sink: Optional[list] = None,
        include_risks: bool = True,
    ) -> List[OrderEvent]:
        """单策略 bar 处理：公式信号 + 风控检查 → 合并排序 → 转订单。

        include_signals=False（周期解耦盘中风控）：跳过公式信号评估，仅产出
        风控单——非本策略周期的 bar 到来时按当前 bar 价核算止损/止盈/移动止损
        （实盘快照合成 1m bar 盘中风控；信号周期锁不受影响）。
        include_risks=False（外部信号单合成 bar）：只驱动公式信号，不评估风控，
        避免陈旧信号价当天误触止损/止盈/移动止损（风控由下一根真实 bar 评估）。
        skip_risk_codes：在途风控卖单未结清的股票（含缩量残量）→ 跳过风控评估，
        避免同一持仓重复触发；峰值仍由 _check_risks_locked 内部刷新。
        open_sink：非 None 时（B 跨策略排序开启）把 OPEN 信号收集到该列表，
        由 on_bar 在全部策略处理完后统一排序下单；其它类型信号仍即时转订单。
        """
        signals = (
            ctx.get_signal(bar, signal_cache=signal_cache)
            if include_signals else []
        )
        # 风控检查：对每只持仓股票检查止损/止盈/移动止损
        risk_signals = (
            self._check_risks(ctx, bar, skip_codes=skip_risk_codes)
            if include_risks else []
        )

        # E3 空头减仓档（默认关）：每空头连续段内每只持仓只减一次
        bear_signals = (
            self._gate_bear_reduce_signals(ctx, bar) if include_signals else []
        )
        # 合并并按优先级排序：风控优先，公式按 CLOSE>REDUCE>ADD>OPEN
        all_signals = risk_signals + signals + bear_signals
        all_signals.sort(key=lambda s: _signal_priority(s.signal_type))

        orders: List[OrderEvent] = []
        # 本 bar 已生成全平订单的股票集合：清仓后抑制该股票后续信号
        cleared: set = set()
        for sig in all_signals:
            if sig.stock_code in cleared:
                # 该股票已清仓，跳过后续公式信号（风控信号不会重复，仍跳过）
                continue
            if open_sink is not None and sig.signal_type == SignalType.OPEN:
                # B 跨策略排序：延迟到全部策略处理完，按行业强弱统一排序下单
                open_sink.append((ctx, sig))
                self._note_open_signal(ctx, sig, bar)
                continue
            new_orders = self._signal_to_order(ctx, sig, bar, inflight, cleared)
            if not new_orders:
                continue
            orders.extend(new_orders)
            # 全平类 SELL（含轮动 rotation_exit）落单后，抑制该股本 bar 后续信号
            for o in new_orders:
                if o.trade_type == TradeType.SELL and o.signal_type in _FULL_CLOSE_TYPES:
                    cleared.add(o.stock_code)
        return orders

    def _check_risks(self, ctx: StrategyContext, bar: BarEvent,
                     skip_codes: Optional[set] = None) -> List[SignalEvent]:
        """风控检查入口：整段持组合账本锁（P0-2）。

        风控判定读 ``quantity/avg_cost/highest_price`` 并写 ``update_high``，必须
        与 deals 回填的镜面更新互斥——否则可能读到半更新持仓（数量已改、成本未改），
        算出的止损卖出数量与账本不一致。本段纯内存计算（无 I/O、无公式求值），
        持锁时间微秒级，不会阻塞回填。
        """
        with self._book_guard():
            return self._check_risks_locked(ctx, bar, skip_codes=skip_codes)

    def _check_risks_locked(self, ctx: StrategyContext, bar: BarEvent,
                            skip_codes: Optional[set] = None) -> List[SignalEvent]:
        """对策略持仓检查止损/止盈/移动止损，返回风控 SignalEvent。

        口径固化（2026-11-11）：峰值 ``highest_price`` 更新与三类风控判定
        **一律只用 ``bar.stocks[code].close``**（缺价则跳过该票）。禁止改成
        high/low/均价：high 是影线极值，会把「持仓期最高价」抬高并放大回撤，
        让移动止损/止损在 close 未触及时误触发；low 反之会漏触发。回测与实盘
        共用本函数，改口径等于同时改两端历史结果，必须走独立评审。

        快照陈旧价闸（2026-12-25）：``bar.stale_prices`` 里被数据源证明「平价且
        成交量不前进」超阈值的票，本 bar 直接跳过（不判风控、不刷 peak）——见
        函数内注释与 ``configure_stale_price_guard``。
        """
        risk_manager = getattr(ctx, "strategy_risk", None)
        if risk_manager is None:
            # #29：风控未注入不能静默跳过（止损/止盈/移动止损全失效无痕迹）。
            # 告警让失效可见；不 raise 以免中断同组合其他策略的 on_bar。
            logger.warning(
                "strategy %s has no strategy_risk, risk checks skipped",
                ctx.strategy_id,
            )
            self.recorder.record(
                gate="missing_strategy_risk", layer="signal_gate", action="block",
                portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                bar_time=bar.bar_time,
                message="策略 %s 未注入 strategy_risk，止损/止盈/移动止损全部跳过"
                        % ctx.strategy_id,
            )
            return []
        risks: List[SignalEvent] = []
        # 快照陈旧价证据：{code: 平价且量不前进已持续秒数}（无标记 → 空，零开销）
        stale_ages = getattr(bar, "stale_prices", None) or {}
        for stock_code, pos in self._iter_positions(ctx):
            if pos.quantity == 0 or stock_code not in bar.stocks:
                continue
            close = bar.stocks[stock_code]["close"]
            if close <= Decimal("0"):
                # 停牌/无数据 bar（TQ NaN → close=0）：先算盈亏会得到 -100% 的
                # 假止损并污染信号流（2026-11-06 实测 601989/000939/002013）。
                # 在风控计算之前拦截，只留一条可见的「跳过」记录。
                self.recorder.record(
                    gate="risk_skip_no_price", layer="strategy_risk", action="skip",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=stock_code, bar_time=bar.bar_time,
                    message="跳过风控：%s 无有效价格（close=%s），不计算盈亏、不发信号"
                            % (stock_code, fmt_price(close)),
                )
                continue
            # 快照陈旧价闸（2026-12-25）：数据源已证明该价「平价且成交量不前进」
            # 超过阈值（快照源冻结，如 2026-12-25 11:13–11:29 全市场冻结 1777 只）
            # → 本 bar 对该票**跳过全部风控判定**，且 **不刷新 peak / 不落 peak 表**：
            # 冻结价既不能触发止损/止盈/移动止损，也不能把陈旧高价写成持仓期最高价。
            # 必须在 update_high 之前 continue（位置敏感，不要下移）。
            if self.risk_stale_price_guard_enabled:
                stale_age = stale_ages.get(stock_code)
                if (stale_age is not None
                        and stale_age >= self.risk_stale_price_max_age_seconds):
                    self.recorder.record(
                        gate="risk_skip_stale_price", layer="strategy_risk",
                        action="skip",
                        portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                        stock_code=stock_code, bar_time=bar.bar_time,
                        param_name="risk_stale_price_max_age_seconds",
                        param_value=float(self.risk_stale_price_max_age_seconds),
                        actual_value=float(stale_age),
                        message=("跳过风控：%s 价格已平价且成交量不前进 %ss ≥ 阈值 %ss"
                                 "（可证陈旧，close=%s 不作为有效价，不刷新峰值）"
                                 % (stock_code, int(stale_age),
                                    int(self.risk_stale_price_max_age_seconds),
                                    fmt_price(close))),
                    )
                    continue
            # 日线风控两段式裁定（2026-11-25）：bar 上带 risk_judgement 时
            # （'preliminary' 15:05 / 'final' 16:00），逐票把判定结果交给 sink 留档；
            # 预判阶段同时撤销刚生成的风控信号 → 只写状态与事件，不产生可执行单。
            judgement_phase = getattr(bar, "risk_judgement", None)
            risk_start = len(risks)
            # 移动止损基准：持仓期间最高价随每根 bar 收盘价刷新（只升不降）
            prev_high = pos.highest_price
            pos.update_high(close)
            # 方案 E：峰值被抬高时落库（仅实盘注入 hook；回测 None 零开销）。
            # 只升不降语义由 hook 实现侧再校验一次（多策略同代码取 max）。
            if self.peak_persist_hook is not None and pos.highest_price > prev_high:
                try:
                    self.peak_persist_hook(
                        self.portfolio_id, stock_code, pos.highest_price,
                        bar.bar_time,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "peak persist hook failed: portfolio=%s code=%s",
                        self.portfolio_id, stock_code, exc_info=True,
                    )
            # B5：移动止损阈值按市场状态解析（未开闸/非趋势态回落策略风控原值，行为不变）
            eff_trailing = ctx.effective_trailing_stop(self.current_regime)
            # E 行业转空：该行业持仓移动止损收紧到配置比例（默认关；不改变
            # 止损/止盈的判定顺序，只在原移动止损阈值上收紧）。
            if (self.industry_trail_tighten_enabled
                    and self.current_industry_gate is not None):
                industry_state = self._industry_state(stock_code, bar)
                if industry_state is not None and industry_state.is_bear:
                    eff_trailing = self.industry_trail_tighten_ratio
            if skip_codes and stock_code in skip_codes:
                # 在途风控卖单（含缩量未成交残量）未结清：本 bar 不重复评估/不重复
                # 发 trigger，残量由原单在后续 bar 继续分批成交（对齐实盘
                # `inflight_sell` 去重：一次触发 + 缩量分批，而非逐日重复触发）。
                # 峰值刷新在其上方完成，移动止损基准不丢。
                continue
            condition = ""
            threshold = None
            # 退出模式（回测 run 级 / 实盘会话级，NULL=live）：按 mode 屏蔽三段判定分支。
            # live 下 allows_* 全 True → 判定与改动前逐字一致；signal 关全部
            # 三段只留时间止损；trailing 仅移动止损；hybrid 三段 + 时间止损。
            # 时间止损复用 CLOSE 类型（已在 _FULL_CLOSE_TYPES 内，生成全平卖单），
            # 以 signal_name='time_stop' 区分归因，不改跨 py3.6/3.13 的枚举。
            _bar_date = bar.bar_time.date() if bar.bar_time is not None else None
            if (risk_manager.allows_stop_loss()
                    and risk_manager.check_stop_loss(pos, close)):
                condition = "stop_loss"
                threshold = risk_manager.stop_loss_ratio
                loss = (pos.avg_cost - close) / pos.avg_cost if pos.avg_cost else Decimal("0")
                risks.append(SignalEvent(
                    strategy_id=ctx.strategy_id, stock_code=stock_code,
                    signal_name="stop_loss", signal_type=SignalType.STOP_LOSS,
                    bar_time=bar.bar_time,
                ))
                self.recorder.record(
                    gate="stop_loss", layer="strategy_risk", action="trigger",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=stock_code, bar_time=bar.bar_time,
                    param_name="stop_loss_ratio",
                    param_value=float(risk_manager.stop_loss_ratio),
                    actual_value=float(loss),
                    message="止损：整仓成本 %s 现价 %s 亏 %s%s" % (
                        fmt_price(pos.avg_cost), fmt_price(close), fmt_pct(loss),
                        pos.cost_note()),
                )
            elif (risk_manager.allows_take_profit()
                  and risk_manager.check_take_profit(pos, close)):
                condition = "take_profit"
                threshold = risk_manager.take_profit_ratio
                profit = (close - pos.avg_cost) / pos.avg_cost if pos.avg_cost else Decimal("0")
                risks.append(SignalEvent(
                    strategy_id=ctx.strategy_id, stock_code=stock_code,
                    signal_name="take_profit", signal_type=SignalType.TAKE_PROFIT,
                    bar_time=bar.bar_time,
                ))
                self.recorder.record(
                    gate="take_profit", layer="strategy_risk", action="trigger",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=stock_code, bar_time=bar.bar_time,
                    param_name="take_profit_ratio",
                    param_value=float(risk_manager.take_profit_ratio),
                    actual_value=float(profit),
                    message="止盈：整仓成本 %s 现价 %s 盈 %s%s" % (
                        fmt_price(pos.avg_cost), fmt_price(close), fmt_pct(profit),
                        pos.cost_note()),
                )
            elif (risk_manager.allows_trailing_stop()
                  and risk_manager.check_trailing_stop(pos, close, ratio=eff_trailing)):
                condition = "trailing_stop"
                threshold = (eff_trailing if eff_trailing is not None
                             else risk_manager.trailing_stop_ratio)
                drawdown = (
                    (pos.highest_price - close) / pos.highest_price
                    if pos.highest_price else Decimal("0")
                )
                risks.append(SignalEvent(
                    strategy_id=ctx.strategy_id, stock_code=stock_code,
                    signal_name="trailing_stop", signal_type=SignalType.TRAILING_STOP,
                    bar_time=bar.bar_time,
                ))
                self.recorder.record(
                    gate="trailing_stop", layer="strategy_risk", action="trigger",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=stock_code, bar_time=bar.bar_time,
                    param_name="trailing_stop_ratio",
                    param_value=float(
                        eff_trailing if eff_trailing is not None
                        else risk_manager.trailing_stop_ratio
                    ),
                    actual_value=float(drawdown),
                    message="移动止损：整仓成本 %s 最高 %s 现价 %s 回撤 %s%s" % (
                        fmt_price(pos.avg_cost), fmt_price(pos.highest_price),
                        fmt_price(close), fmt_pct(drawdown), pos.cost_note()),
                )
            elif risk_manager.check_time_stop(pos, _bar_date):
                # 时间止损（hybrid/signal）：持有满 time_stop_bars 个交易日强制平仓。
                # 复用 CLOSE（已在 _FULL_CLOSE_TYPES → 全平卖单），signal_name
                # =time_stop 仅供成交归因统计；live/trailing 模式永不进入本分支。
                condition = "time_stop"
                threshold = Decimal(risk_manager.time_stop_bars)
                # 与 check_time_stop 同口径：首次建仓日（不被账户快照镜像改写）
                held = trading_days_between(
                    getattr(pos, "first_buy_date", None), _bar_date)
                risks.append(SignalEvent(
                    strategy_id=ctx.strategy_id, stock_code=stock_code,
                    signal_name="time_stop", signal_type=SignalType.CLOSE,
                    bar_time=bar.bar_time,
                ))
                self.recorder.record(
                    gate="time_stop", layer="strategy_risk", action="trigger",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=stock_code, bar_time=bar.bar_time,
                    param_name="time_stop_bars",
                    param_value=float(risk_manager.time_stop_bars),
                    actual_value=float(held),
                    message="时间止损：持有 %d 个交易日 ≥ %d%s" % (
                        held, risk_manager.time_stop_bars, pos.cost_note()),
                )
            if self.risk_judgement_sink is not None and judgement_phase:
                try:
                    self.risk_judgement_sink(
                        judgement_phase, ctx, stock_code, pos, close,
                        condition, threshold, bar,
                        unauthorized=self.sell_unauthorized(stock_code, pos),
                    )
                except Exception:  # noqa: BLE001 — 留档失败绝不影响实盘主链路
                    logger.warning(
                        "risk judgement sink failed: portfolio=%s code=%s phase=%s",
                        self.portfolio_id, stock_code, judgement_phase,
                        exc_info=True,
                    )
                if judgement_phase == "preliminary" and condition:
                    # 15:05 预判只写事件与状态：撤销刚生成的风控信号，不产生可执行单
                    del risks[risk_start:]
        return risks

    def maybe_cash_enhancement(self, bar: BarEvent, total_value: Decimal) -> None:
        """现金管理增强（预留触发点）：命中阈值仅记决策事件，不产生任何订单。

        触发条件（OR，阈值非 None 才判）：
        - 组合净资产 total_value ≥ cash_enhance_equity_threshold；
        - 持仓占比 holdings_value / total_value ≤ cash_enhance_position_ratio_threshold。
        每交易日最多记一次（_cash_enhance_last_date 去重）。
        """
        if not self.cash_enhance_enabled:
            return
        day = bar.bar_time.date() if bar.bar_time is not None else None
        if day is not None and self._cash_enhance_last_date == day:
            return
        eq_hit = (
            self.cash_enhance_equity_threshold is not None
            and total_value >= self.cash_enhance_equity_threshold
        )
        ratio_hit = False
        if self.cash_enhance_position_ratio_threshold is not None and total_value > 0:
            ratio = self._holdings_value() / total_value
            ratio_hit = ratio <= self.cash_enhance_position_ratio_threshold
        if not (eq_hit or ratio_hit):
            return
        if day is not None:
            self._cash_enhance_last_date = day
        self.recorder.record(
            gate="cash_enhance_trigger", layer="portfolio_risk", action="trigger",
            portfolio_id=self.portfolio_id,
            bar_time=bar.bar_time,
            actual_value=float(total_value),
            message="现金管理增强为预留接口，待实现",
        )

    def capital_base(self) -> Decimal:
        """组合配置资金口径（起账资金）。

        真实侧占比缩量（live_engine._capital_share）与 G1 资金强制共用同一
        口径；借据净额（借入/贷出）由引擎在此基数上叠加，不回写本方法。
        """
        return self.account.initial_capital

    def _strategy_fund(self, ctx: StrategyContext) -> Decimal:
        """策略可分配资金（下单量基准）。

        dynamic（默认）：capital_ratio × min(组合当前总净值, 容量上限)（随盈亏伸缩，
        但不超过 equity_cap——超出部分视作已撤回/封盘，不再放大仓位，防止长周期
        复利开出不可实现的天文仓位）；fixed（旧行为）：capital_ratio × 组合初始资金。
        _bar_equity 为 None（未处理 bar，如直接调 _signal_to_order 的单测）→ 回落初始资金。
        """
        if self.position_sizing == "fixed":
            equity = self.account.initial_capital
        else:
            equity = self._bar_equity
            if equity is None:
                equity = self.account.initial_capital
            if self.equity_cap is not None:
                equity = min(equity, self.equity_cap)
        # 计划使用资金（实盘会话级）：与容量上限共同封顶算量基数，
        # 保证批量报单预览股数与真实下单股数完全一致。
        if self.planned_capital is not None:
            equity = min(equity, self.planned_capital)
        return ctx.capital_ratio * equity

    def _note_eqw_limits_skipped(self, ctx: StrategyContext,
                                 sig: SignalEvent, bar: BarEvent) -> None:
        """等权模式：名额三闸跳过留痕（每 bar 每策略一条）。"""
        key = (bar.bar_time, ctx.strategy_id)
        if key in self._eqw_noted:
            return
        self._eqw_noted.add(key)
        self._rec(
            "equal_weight_limits_skipped", "signal_gate", "notice", ctx, sig, bar,
            param_name="unlimited_equal_weight_enabled", param_value=1.0,
            message="等权模式：跳过组合 max_holdings / 策略 max_positions / "
                    "trend_max_positions 名额闸，改按执行批次可用现金等权定量"
                    "（单仓上限 %s）" % fmt_pct(ctx.single_position_cap_pct),
        )

    def _apply_capital_budget(
        self, ctx: StrategyContext, sig: SignalEvent, bar: BarEvent,
        quantity: int, close: Decimal, lot: int,
    ) -> int:
        """资金池策略额度闸（0021 B2）：本窗口策略总市值 ≤ ``ctx.capital_budget``。

        默认 ``None``（未接入）→ 原样返回，不记事件、零行为变化。
        接入后按「额度 − 当前策略持仓市值」反推可买整手数：超出缩量，
        剩余不足一手直接拦截；不放大、不跨策略借额度（借入由 B3/E 建模）。
        """
        budget = getattr(ctx, "capital_budget", None)
        if budget is None:
            return quantity
        if not isinstance(budget, Decimal):
            try:
                budget = Decimal(str(budget))
            except Exception:  # noqa: BLE001 - 非法额度按 0 处理（保守）
                budget = Decimal(0)
        held = (self._holdings_value(ctx)
                + self._budget_committed.get(ctx.strategy_id, Decimal(0)))
        remaining = budget - held
        if remaining <= 0:
            self._rec("capital_quota_exhausted", "capital_gate", "block",
                      ctx, sig, bar,
                      param_name="capital_budget", param_value=float(budget),
                      actual_value=float(held),
                      message="策略额度 %s 已用尽（当前市值 %s），禁止新开仓/加仓"
                              % (fmt_money(budget), fmt_money(held)))
            return 0
        cap_qty = int(remaining / close / lot) * lot
        if cap_qty < lot:
            self._rec("capital_quota_below_lot", "capital_gate", "block",
                      ctx, sig, bar,
                      param_name="capital_budget", param_value=float(budget),
                      actual_value=float(remaining),
                      message="策略额度剩余 %s 不足一手（价 %s × %d 股），跳过本单"
                              % (fmt_money(remaining), fmt_price(close), lot))
            return 0
        if quantity <= cap_qty:
            self._budget_committed[ctx.strategy_id] = (
                self._budget_committed.get(ctx.strategy_id, Decimal(0))
                + close * quantity)
            return quantity
        self._rec("capital_quota_shrink", "capital_gate", "shrink",
                  ctx, sig, bar,
                  param_name="capital_budget", param_value=float(budget),
                  actual_value=float(cap_qty), requested_qty=int(quantity),
                  message="策略额度 %s 已用 %s，本单 %d 股缩量至 %d 股"
                          % (fmt_money(budget), fmt_money(held),
                             int(quantity), int(cap_qty)))
        self._budget_committed[ctx.strategy_id] = (
            self._budget_committed.get(ctx.strategy_id, Decimal(0))
            + close * cap_qty)
        return cap_qty

    def note_pool_exits(self, bar: BarEvent) -> None:
        """持仓被调出时点成分：留痕，不强平（pool_exit_policy=risk_only）。

        逐 bar 扫持仓做「当日已覆盖、但本票不在成分内」的翻转检测（持仓数受
        max_positions 约束，基本零开销），每策略每票只记一条 ``pool_exit_holding``
        notice：**此后禁止开仓/加仓（PIT 闸），已持仓的卖出、止损、止盈、移动
        止损照旧执行**——退出完全交给风控与公式卖出，引擎不产生任何额外订单。
        未覆盖的交易日不判（fail-open，与 ``_signal_to_order`` 的 PIT 闸同口径）。
        """
        timeline = self.pool_timeline
        if timeline is None or not self.pool_pit_enabled:
            return
        bar_day = getattr(bar, "bar_time", None)
        bar_day = bar_day.date() if bar_day is not None else None
        if bar_day is None or not timeline.covered(bar_day):
            return
        for ctx in self.strategies:
            for code, pos in ctx.positions.items():
                if int(getattr(pos, "quantity", 0) or 0) <= 0:
                    continue
                key = (ctx.strategy_id, code)
                if key in self._pool_exit_noted:
                    continue
                if timeline.contains(code, bar_day):
                    continue
                self._pool_exit_noted.add(key)
                self.recorder.record(
                    gate="pool_exit_holding", layer="signal_gate", action="notice",
                    portfolio_id=self.portfolio_id, strategy_id=ctx.strategy_id,
                    stock_code=code, bar_time=bar.bar_time,
                    param_name="pool_pit_enabled", param_value=float(1),
                    message="持仓已调出指数成分（%s）：此后禁止加仓，卖出/风控照旧"
                            "执行（risk_only，不强平）" % bar_day.isoformat(),
                )

    def _signal_to_order(
        self, ctx: StrategyContext, sig: SignalEvent, bar: BarEvent,
        inflight: Optional[Dict[int, set]] = None,
        cleared: Optional[set] = None,
        quantity_cap: Optional[int] = None,
    ) -> List[OrderEvent]:
        """信号转 OrderEvent 列表（B4 轮动一单进两单出）。下单量按策略表参数计算（非硬编码）。
        - 全平类（CLOSE/止损/止盈/移动止损）：量 = 持仓全量
        - REDUCE：量 = 持仓 × reduce_position_ratio
        - OPEN：量 = single_open_ratio × 策略资金 / 价（受 max_positions 约束）
        - ADD：需现价较成本下跌 ≥ add_position_threshold 且 add_count < max_add_count，
               量 = add_position_ratio × 策略资金 / 价
        资金审批（现金/策略上限）仍在 ExecutionEngine 缩减。
        cleared：本 bar 已生成全平订单的股票集合（轮动选轮出候选时排除）。"""
        pos = ctx.positions.get(sig.stock_code)
        close = bar.stocks[sig.stock_code]["close"]
        # 停牌/无数据 bar：close 经 TQ NaN 规整为 0 → 无法计算下单量（除零）
        # 也无有效成交价 → 跳过该 bar 所有订单
        if close <= Decimal("0"):
            self._rec("halted_bar_no_price", "signal_gate", "block", ctx, sig, bar,
                      message="停牌/无数据 bar close=0，无法定价/计算下单量")
            return []
        # 停牌闸（J2，默认集合为空 → 无副作用）：停牌期间禁止开新仓/加仓，
        # 卖出与风控一律不受影响（停牌本想卖也卖不掉，交给柜台/复牌后处理）。
        if (self.suspended_codes
                and sig.stock_code in self.suspended_codes
                and sig.signal_type in (SignalType.OPEN, SignalType.ADD)):
            self._rec("corporate_suspend", "signal_gate", "block", ctx, sig, bar,
                      message="停牌期间禁止开仓/加仓（corporate_actions.suspend）")
            return []
        # 除权除息日闸（2026-11-22）：当日除权的票跳过 OPEN/ADD（不排队、次日按
        # 新价重评）；CLOSE/REDUCE/止损止盈不受影响。取不到事件数据时 fail-open
        # 放行并记一条 ex_dividend_data_unavailable（每日至多一条，不误拦）。
        if sig.signal_type in (SignalType.OPEN, SignalType.ADD):
            bar_day = getattr(bar, "bar_time", None)
            bar_day = bar_day.date() if bar_day is not None else None
            if self.ex_dividend_data_ok is False and bar_day is not None:
                if bar_day not in self._ex_div_noted_days:
                    self._ex_div_noted_days.add(bar_day)
                    self._rec("ex_dividend_data_unavailable", "signal_gate", "notice",
                              ctx, sig, bar,
                              message="除权事件数据不可用，已 fail-open 放行（请补跑公司行为同步）")
            if self.ex_dividend_codes and sig.stock_code in self.ex_dividend_codes:
                self._rec("corporate_ex_dividend", "signal_gate", "block", ctx, sig, bar,
                          message="除权除息日跳过开仓/加仓，次日按新价重评"
                                  "（corporate_actions.ex_date）")
                return []
        # 时点股票池闸（J7，默认 pool_timeline=None → 整段跳过）：
        # 只拦 OPEN/ADD；该交易日无任何成员记录时 fail-open 放行（回落当前池），
        # 每组合每日只记一条 pool_pit_uncovered，避免历史未录段把回测变零交易。
        if (self.pool_timeline is not None
                and sig.signal_type in (SignalType.OPEN, SignalType.ADD)):
            bar_day = getattr(bar, "bar_time", None)
            bar_day = bar_day.date() if bar_day is not None else None
            if bar_day is not None:
                if not self.pool_timeline.covered(bar_day):
                    if bar_day not in self._pool_pit_noted_days:
                        self._pool_pit_noted_days.add(bar_day)
                        self._rec("pool_pit_uncovered", "signal_gate", "notice",
                                  ctx, sig, bar,
                                  message="该交易日无时点成分记录，按当前池放行（fail-open）")
                elif not self.pool_timeline.contains(sig.stock_code, bar_day):
                    self._rec("pool_pit_out_of_pool", "signal_gate", "block",
                              ctx, sig, bar,
                              message="该交易日不在股票池时点成分内，禁止开仓/加仓"
                                      "（pool_pit_enabled）")
                    return []
        # 策略资金 = capital_ratio × 组合当前总净值（dynamic）或初始资金（fixed）
        strategy_fund = self._strategy_fund(ctx)

        # 主从联动（§89）：从策略 OPEN 只能买主策略当前持有的同一只股票；
        # 主策略清仓（含该股）后从策略不可新开仓。仅约束新开仓（OPEN），
        # ADD/REDUCE/全平类不受约束（存量可自行卖出/加减）。
        if sig.signal_type == SignalType.OPEN and ctx.role == "slave":
            master_ctx = self._find_strategy_by_id(ctx.master_strategy_id)
            if master_ctx is None or not self._has_position(master_ctx, sig.stock_code):
                self._rec("slave_master_block", "signal_gate", "block", ctx, sig, bar,
                          param_name="master_strategy_id",
                          param_value=ctx.master_strategy_id,
                          message="从策略 OPEN 需主策略持有同一只股票，主策略无持仓")
                return []

        if sig.signal_type in (SignalType.CLOSE, SignalType.STOP_LOSS,
                               SignalType.TAKE_PROFIT, SignalType.TRAILING_STOP):
            # 全平类：需有持仓
            if pos is None or pos.quantity == 0:
                return []
            # 卖出范围口径：platform_only 只卖平台仓（全平允许剩余零股，故不取整）
            # quantity_cap：反转平仓只撤当日新开仓（护栏①），在口径收窄前先夹总量。
            intent_qty = pos.quantity
            if quantity_cap is not None:
                intent_qty = min(intent_qty, max(0, int(quantity_cap)))
            quantity = self._scope_sell_quantity(ctx, sig, bar, pos, intent_qty)
            if quantity <= 0:
                return []
            trade_type = TradeType.SELL
        elif sig.signal_type == SignalType.REDUCE:
            if pos is None or pos.quantity == 0:
                return []
            lot = self._lot(sig.stock_code)
            # E3：信号级 reduce_ratio（空头减仓档）优先，否则用策略默认减仓比例
            reduce_ratio = (
                sig.reduce_ratio if getattr(sig, "reduce_ratio", None) is not None
                else ctx.reduce_position_ratio
            )
            # 卖出范围口径：先按意图量收窄（platform_only 夹到平台仓），再按整手向下取整
            intent = self._scope_sell_quantity(
                ctx, sig, bar, pos, int(pos.quantity * reduce_ratio))
            quantity = intent // lot * lot
            if quantity < lot:
                logger.debug(
                    "REDUCE 拦截:计算量 %d <%d（%s 持仓 %d × reduce_ratio %s）",
                    quantity, lot, sig.stock_code, pos.quantity, reduce_ratio,
                )
                self._rec("reduce_qty_too_small", "signal_gate", "block", ctx, sig, bar,
                          param_name="reduce_position_ratio",
                          param_value=float(reduce_ratio),
                          actual_value=float(quantity),
                          requested_qty=pos.quantity,
                          message="REDUCE 减仓比例 %s × 持仓 %d 向下取整后 %d 股 <%d"
                                  % (fmt_pct(reduce_ratio), pos.quantity,
                                     quantity, lot))
                return []
            trade_type = TradeType.SELL
        elif sig.signal_type == SignalType.OPEN:
            # OPEN = 开新仓（买入一只当前不持有的股票）。本票已持仓 → 忽略：
            # 加仓是 ADD 的职责（需满足回撤阈值 + max_add_count）。否则公式持续发
            # OPEN（电平信号）会对同一只票每根 bar 加仓一次（实盘 1m 刷屏下单根因）。
            if pos is not None and pos.quantity > 0:
                self._rec("open_already_holding", "signal_gate", "block", ctx, sig, bar,
                          message="OPEN 信号时本票已持仓 %d 股（加仓走 ADD），忽略开仓"
                                  % pos.quantity)
                return []
            # 风控冷静期（回测/实盘共用，2026-11-12）：止损/止盈/移动止损成交后 N 个
            # 交易日内禁止新开仓（当日算第 1 天）。放在 max_holdings/槽位闸之前，
            # 轮动换入（_try_rotation）同受此闸约束——两者都是「开新仓」。
            if self._risk_cooldown_block(ctx, sig, bar):
                return []
            # 市场多空门控（2026-11-18）：基准指数空头状态禁止开新仓（持仓不强平）。
            # 放在冷静期之后、max_holdings/槽位闸之前——与冷静期同属"开新仓"闸；
            # 轮动换入（_try_rotation）同样受此闸约束。
            gate_reason = self._gate_decision(bar.bar_time, ctx, sig.stock_code)
            if gate_reason is not None:
                if gate_reason == "industry":
                    self._rec("industry_gate", "signal_gate", "block", ctx, sig, bar,
                              message=self._industry_block_message(
                                  sig.stock_code, bar, "跳过开仓"))
                else:
                    self._rec("market_gate", "signal_gate", "block", ctx, sig, bar,
                              message="市场门控为空头，跳过开仓")
                return []
            # D 行业超买（z>=2.5）不开新仓（默认关）：只拦 OPEN，不强平已有持仓。
            if self.industry_overbought_block and self.current_industry_gate is not None:
                state = self._industry_state(sig.stock_code, bar)
                if state is not None and state.overbought:
                    self._rec(
                        "industry_overbought", "signal_gate", "block", ctx, sig, bar,
                        param_name="industry_overbought_z",
                        param_value=2.5,
                        actual_value=(None if state.bias_z is None
                                      else float(state.bias_z)),
                        message="行业超买（z=%s ≥ 2.5），%s 不开新仓"
                                % (state.bias_z, sig.stock_code),
                    )
                    return []
            # 组合级 max_holdings 闸（回测/实盘共用 on_bar，一处接线两端生效）：
            # 组合去重股票数（跨策略按 stock_code 去重，主从同票合并计数）+ 本 bar
            # 已分配/在途 ≥ max_holdings → 拒绝新开仓。ADD/减仓/清仓类不受影响；
            # max_holdings<=0 视为未启用（直接构造 Portfolio 默认不限）。
            # P0（2026-12-07）修复：旧实现只数已成交持仓，同 bar 齐发的 OPEN 不占位
            # → 20 只候选 / 上限 10 时可开出 20 只（与 max_positions 闸口径不一致）。
            # 等权模式（2026-12-23，默认关）：显式跳过组合级名额闸，改由执行批次
            # 按可用现金等权定量；关闭时逐位等同改动前。
            eqw = bool(getattr(ctx, "unlimited_equal_weight_enabled", False))
            port_codes = self._portfolio_held_codes()
            queued_port: set = set()
            for pending in (inflight or {}).values():
                queued_port.update(pending)
            queued_new = queued_port - port_codes
            port_occupied = len(port_codes) + len(queued_new)
            if (not eqw and self.max_holdings
                    and port_occupied >= self.max_holdings):
                self._rec("max_holdings", "portfolio", "block", ctx, sig, bar,
                          param_name="max_holdings",
                          param_value=float(self.max_holdings),
                          actual_value=float(port_occupied),
                          message="组合名额已满：持仓 %d + 本 bar 已分配/在途 %d = %d"
                                  " ≥ 上限 %d，%s 不开新仓"
                                  % (len(port_codes), len(queued_new), port_occupied,
                                     self.max_holdings, sig.stock_code))
                return []
            # 在途单计入（max_positions 超开修复，回测 id7 实测根因）：held 只数已成交
            # 持仓，同 bar 齐发的 OPEN / 实盘 submitted 未成交单不占位 → 超开后闸门
            # 永久拦截。inflight 含本 bar 已排队 + 上层注入的在途未成交 BUY。
            # 在途票若已持有（ADD 在途）不重复占位——held 已含它。
            # 同票在途重复 OPEN 不在此拦：实盘由 _handle_bar 的 inflight_skip 闸拦
            # （同向在途单未确认），回测上一 bar 队列已全部落账/丢弃不会重复。
            inflight_codes = (inflight or {}).get(ctx.strategy_id, set())
            # 槽位口径（方案 A，回测/实盘共用）：只数「平台自己买入成交过」的持仓
            # （platform_quantity>0）。回测所有持仓都来自平台成交，与原来数 quantity>0
            # 完全等价（行为不变）；实盘的外部/手工导入仓（platform_quantity=0）不占名额。
            held_positions = {
                c: p for c, p in self._iter_positions(ctx)
                if p.quantity > 0 and getattr(p, "platform_quantity", 0) > 0
            }
            held = len(held_positions)
            held_codes = set(held_positions)
            effective = held + len(inflight_codes - held_codes)
            # B5：槽位上限按市场状态解析（未开闸/非趋势态回落 max_positions，行为不变）；
            # None = 该策略未配置 → 跳过槽位闸（不限），实盘 _slot_limit 已告警
            pos_limit = ctx.effective_max_positions(self.current_regime)
            # 等权模式：显式跳过 max_positions / trend_max_positions 名额闸
            # （与组合 max_holdings 同口径），只留一条留痕。
            if eqw:
                self._note_eqw_limits_skipped(ctx, sig, bar)
            if not eqw and pos_limit is not None and effective >= pos_limit:
                # B4：开启择优轮动时，尝试以更强信号轮出最弱持仓腾槽位；
                # 未开启（默认）或轮动条件不满足时按原逻辑拦截
                if ctx.rotation_enabled:
                    return self._try_rotation(ctx, sig, bar, inflight, cleared)
                logger.debug(
                    "OPEN 拦截:max_positions 已满（持有 %d + 在途 %d >= 上限 %d，%s 不开新仓）",
                    held, len(inflight_codes - held_codes), pos_limit, sig.stock_code,
                )
                queued = len(inflight_codes - held_codes)
                # 文案口径（2026-11-30）：actual_value 是「已占名额」= 平台仓 +
                # 本 bar 已排队/在途，**不是持仓数**。空账户上单轮 18 个信号、
                # 上限 10 时，前 10 个先占位（本 bar 排队）→ 后 8 个被拦，
                # actual=10 而平台仓/全仓都是 0；只写「持股数已达上限」会让页面
                # 看起来凭空多了 10 个仓位，故三个数并排给出。
                counter = getattr(self, "counter_position_count", None)
                self._rec("max_positions_full", "signal_gate", "block", ctx, sig, bar,
                          param_name="max_positions",
                          param_value=float(pos_limit),
                          actual_value=float(effective),
                          message="名额已满：平台仓 %d / 上限 %d（账户全仓 %s，不占名额）；"
                                  "本 bar 已排队/在途 %d 只，%s 不开新仓"
                                  % (held, pos_limit,
                                     "未知" if counter is None else "%d 只" % counter,
                                     queued, sig.stock_code))
                return []
            lot = self._lot(sig.stock_code)
            # C 行业强度作仓位权重（默认关，weight=1 与改动前逐位一致）
            weight = self._industry_open_weight(sig.stock_code, bar)
            if eqw:
                # 等权模式：信号阶段**不锁量**（min 等权要等执行批次知道 N 与
                # 可用现金）。这里只放一手的占位量让订单通过 >0 过滤，真实数量
                # 由执行批次（回测成交步 / 实盘 _allocate_batch_buys）覆写；
                # 单仓占比与资金池额度闸都不参与等权定量（额度以「已用」形式
                # 从 avail 中扣减）。
                quantity = lot
            else:
                quantity = int(
                    ctx.single_open_ratio * strategy_fund * weight / close / lot) * lot
                if quantity < lot:
                    logger.debug(
                        "OPEN 拦截:计算量 %d <%d（%s ratio %s × 资金 %s / 价 %s）",
                        quantity, lot, sig.stock_code, ctx.single_open_ratio,
                        strategy_fund, close,
                    )
                    self._rec("open_qty_too_small", "capital_gate", "block", ctx, sig, bar,
                              param_name="single_open_ratio",
                              param_value=float(ctx.single_open_ratio),
                              actual_value=float(quantity),
                              message="OPEN 单笔开仓比例 %s × 策略资金 %s / 价 %s 取整后 %d 股 <%d"
                                      % (fmt_pct(ctx.single_open_ratio), fmt_money(strategy_fund),
                                         fmt_price(close), quantity, lot))
                    return []
                # 资金池策略额度闸（0021 B2，默认 None=不约束）
                quantity = self._apply_capital_budget(
                    ctx, sig, bar, quantity, close, lot)
                if quantity <= 0:
                    return []
            # 本 bar 排队登记：放到所有闸门之后——只有真正产出订单才占名额，
            # 量不足/额度不足被拒的候选不占位（P0：名额回补给后续候选）。
            if inflight is not None:
                inflight.setdefault(ctx.strategy_id, set()).add(sig.stock_code)
            trade_type = TradeType.BUY
        elif sig.signal_type == SignalType.ADD:
            # ADD：需有持仓，且未超 max_add_count。
            # 等权模式（2026-12-23）：ADD/轮动在该模式内禁用并留痕（旧仓不加仓），
            # 止损/止盈/移动止损/时间止损等卖出风控照旧。
            if getattr(ctx, "unlimited_equal_weight_enabled", False):
                self._rec("equal_weight_add_disabled", "signal_gate", "block",
                          ctx, sig, bar,
                          param_name="unlimited_equal_weight_enabled",
                          param_value=1.0,
                          message="等权模式内 ADD 加仓已禁用（旧仓不加、不参与 N）")
                return []
            # threshold=-1 特殊值 → 跳过 drop 检查（任何价格都加，含上涨/大涨）；
            # 否则现价较成本下跌 ≥ threshold 才加（逢跌加仓，正常取值 1%~20%）。
            # max_add_count 加仓次数上限始终生效（第一道闸）；资金审批/熔断在执行层兜底。
            if pos is None or pos.quantity == 0:
                return []
            # 成本未知（继承仓桥侧未给 cost 且市值不可用 → avg_cost=0）：ADD 不能走。
            # ① threshold 分支要除以 avg_cost，会抛 Decimal DivisionByZero，冒泡到
            #    live_engine._on_bar 的 per-portfolio 兜底 → 该组合本 bar 全部策略
            #    （含止损/止盈/移动止损）被整体跳过，信号存续时每根 bar 复现；
            # ② 即便 threshold=-1 跳过回撤判断，加仓也会把 0 成本摊进加权均价，
            #    之后止损/止盈基准失真。保守：记事件、不加仓。
            if pos.avg_cost <= 0:
                self._rec("add_cost_unknown", "signal_gate", "block", ctx, sig, bar,
                          message="ADD 跳过：持仓成本未知（avg_cost=0），"
                                  "无法判断回撤且加仓会污染加权成本")
                return []
            # 市场多空门控（2026-11-18）：基准指数空头状态禁止加仓（持仓不强平）。
            # 与 OPEN 同一闸；减仓/清仓/风控卖出不受影响。
            gate_reason = self._gate_decision(bar.bar_time, ctx, sig.stock_code)
            if gate_reason is not None:
                if gate_reason == "industry":
                    self._rec("industry_gate", "signal_gate", "block", ctx, sig, bar,
                              message=self._industry_block_message(
                                  sig.stock_code, bar, "跳过加仓"))
                else:
                    self._rec("market_gate", "signal_gate", "block", ctx, sig, bar,
                              message="市场门控为空头，跳过加仓")
                return []
            if ctx.add_position_threshold != Decimal("-1"):
                drop = (pos.avg_cost - close) / pos.avg_cost
                if drop < ctx.add_position_threshold:
                    self._rec("add_threshold_not_met", "signal_gate", "block", ctx, sig, bar,
                              param_name="add_position_threshold",
                              param_value=float(ctx.add_position_threshold),
                              actual_value=float(drop),
                              message="ADD 逢跌加仓：现价较成本回撤 %s < 阈值 %s（成本 %s 现价 %s）"
                                      % (fmt_pct(drop), fmt_pct(ctx.add_position_threshold),
                                         fmt_price(pos.avg_cost), fmt_price(close)))
                    return []
            if pos.add_count >= ctx.max_add_count:
                self._rec("add_count_exceeded", "signal_gate", "block", ctx, sig, bar,
                          param_name="max_add_count",
                          param_value=float(ctx.max_add_count),
                          actual_value=float(pos.add_count),
                          message="ADD 加仓次数已达上限 %d（已加 %d 次）"
                                  % (ctx.max_add_count, pos.add_count))
                return []
            lot = self._lot(sig.stock_code)
            quantity = int(ctx.add_position_ratio * strategy_fund / close / lot) * lot
            if quantity < lot:
                logger.debug(
                    "ADD 拦截:计算量 %d <%d（%s ratio %s × 资金 %s / 价 %s）",
                    quantity, lot, sig.stock_code, ctx.add_position_ratio,
                    strategy_fund, close,
                )
                self._rec("add_qty_too_small", "capital_gate", "block", ctx, sig, bar,
                          param_name="add_position_ratio",
                          param_value=float(ctx.add_position_ratio),
                          actual_value=float(quantity),
                          message="ADD 加仓比例 %s × 策略资金 %s / 价 %s 取整后 %d 股 <%d"
                                  % (fmt_pct(ctx.add_position_ratio), fmt_money(strategy_fund),
                                     fmt_price(close), quantity, lot))
                return []
            # 资金池策略额度闸（0021 B2，默认 None=不约束）
            quantity = self._apply_capital_budget(
                ctx, sig, bar, quantity, close, lot)
            if quantity <= 0:
                return []
            trade_type = TradeType.BUY
        else:
            return []
        order = OrderEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=self.portfolio_id,
            stock_code=sig.stock_code,
            trade_type=trade_type,
            signal_type=sig.signal_type,
            signal_name=sig.signal_name,
            quantity=quantity,
            price=_order_price(bar, sig.stock_code, close),
            bar_time=bar.bar_time,
            # 风控单（止损/止盈/移动止损）是保护性离场，**不走 risk_timing 顺延**：
            # 触发即当日提交（若 bar 已在 15:00 之后，仍由 _submit_one_order 的收盘
            # 守卫转 deferred——交易所已闭市）。普通信号单保持原有未来函数闸门口径。
            signal_bar_date=(
                None if sig.signal_type in _RISK_PRIORITY
                else _signal_bar_date_for(ctx.period, bar)
            ),
            period=bar.period,
        )
        if (trade_type == TradeType.BUY
                and sig.signal_type == SignalType.OPEN
                and getattr(ctx, "unlimited_equal_weight_enabled", False)):
            # 等权批次标记：数量在执行批次统一覆写（占位量=1 手，绝不按占位量成交）
            order._eqw_candidate = True
            order._eqw_lot = lot
            order._eqw_price = close
            order._eqw_cap_pct = ctx.single_position_cap_pct
        return [order]

    def _feed_price_history(self, bar: BarEvent, cap: int) -> None:
        """把本根 bar 各股票有效 close(>0) 追加进收盘历史（cap 截断）。

        同一 bar_time 重复喂入（实盘残缺 bar 分轮推送同票）只记一次，防动量失真。
        """
        for code, ohlcv in bar.stocks.items():
            close = ohlcv.get("close")
            if close is None or close <= 0:
                continue
            if self._price_hist_last_t.get(code) == bar.bar_time:
                continue
            self._price_hist_last_t[code] = bar.bar_time
            hist = self._price_history.setdefault(code, [])
            hist.append(close)
            if len(hist) > cap:
                del hist[: len(hist) - cap]

    def _momentum(self, code: str, bars: int) -> Optional[Decimal]:
        """近 bars 根 bar 动量 = 最新收盘 / bars 根前收盘 - 1；历史不足返回 None。"""
        hist = self._price_history.get(code)
        if hist is None or len(hist) < bars + 1:
            return None
        base = hist[-1 - bars]
        if base <= 0:
            return None
        return hist[-1] / base - 1

    def _try_rotation(
        self,
        ctx: StrategyContext,
        sig: SignalEvent,
        bar: BarEvent,
        inflight: Optional[Dict[int, set]],
        cleared: Optional[set],
    ) -> List[OrderEvent]:
        """B4 满槽择优轮动（rotation_enabled 时由 _signal_to_order 满槽分支调用）。

        新 OPEN 信号动量 ≥ 最弱持仓动量 + rotation_hysteresis →
        返回 [全平最弱持仓 SELL(rotation_exit), 新信号股 BUY(OPEN 原信号名)]；
        否则记 rotation_signal_weak 闸门事件并返回 []（不开新仓）。
        动量 = 近 rotation_momentum_bars 根 bar 收盘涨幅（历史不足则该侧不可比）。
        """
        new_mom = self._momentum(sig.stock_code, ctx.rotation_momentum_bars)
        # 候选轮出持仓：有量、非信号股、非本 bar 已清仓、本 bar 有有效价（能卖出）、
        # T+1 当日可卖、动量可算；取动量最小者
        weakest_code: Optional[str] = None
        weakest_mom: Optional[Decimal] = None
        cleared = cleared or set()
        bar_date = bar.bar_time.date()
        for code, p in self._iter_positions(ctx):
            if p.quantity == 0 or code == sig.stock_code or code in cleared:
                continue
            w_close = bar.stocks.get(code, {}).get("close")
            if w_close is None or w_close <= Decimal("0"):
                continue
            if p.available_shares_on(bar_date) < p.quantity:
                continue
            mom = self._momentum(code, ctx.rotation_momentum_bars)
            if mom is None:
                continue
            if weakest_mom is None or mom < weakest_mom:
                weakest_code, weakest_mom = code, mom
        if (
            weakest_code is None
            or new_mom is None
            or new_mom < weakest_mom + ctx.rotation_hysteresis
        ):
            self._rec(
                "rotation_signal_weak", "signal_gate", "block", ctx, sig, bar,
                param_name="rotation_hysteresis",
                param_value=float(ctx.rotation_hysteresis),
                actual_value=float(new_mom) if new_mom is not None else None,
                message="满槽轮动不成立：新信号 %s 动量 %s，最弱持仓 %s 动量 %s（需 ≥ 其 +%s）"
                        % (sig.stock_code,
                           fmt_pct(new_mom) if new_mom is not None else "N/A",
                           weakest_code or "无",
                           fmt_pct(weakest_mom) if weakest_mom is not None else "N/A",
                           fmt_pct(ctx.rotation_hysteresis)),
            )
            return []
        close = bar.stocks[sig.stock_code]["close"]
        strategy_fund = self._strategy_fund(ctx)
        lot = self._lot(sig.stock_code)
        quantity = int(ctx.single_open_ratio * strategy_fund / close / lot) * lot
        if quantity < lot:
            # 新仓计算量不足一手：不换仓（避免为小额仓位平掉整只持仓）
            self._rec("open_qty_too_small", "capital_gate", "block", ctx, sig, bar,
                      param_name="single_open_ratio",
                      param_value=float(ctx.single_open_ratio),
                      actual_value=float(quantity),
                      message="OPEN 单笔开仓比例 %s × 策略资金 %s / 价 %s 取整后 %d 股 <%d"
                              % (fmt_pct(ctx.single_open_ratio), fmt_money(strategy_fund),
                                 fmt_price(close), quantity, lot))
            return []
        # 资金池策略额度闸（0021 B2/B3，默认 None=不约束）：换入同样受额度限制；
        # 额度不足则不换仓（避免「先卖后买不成」的单边轮出）。
        quantity = self._apply_capital_budget(
            ctx, sig, bar, quantity, close, lot)
        if quantity <= 0:
            return []
        weak_pos = ctx.positions[weakest_code]
        weak_close = bar.stocks[weakest_code]["close"]
        signal_bar_date = _signal_bar_date_for(ctx.period, bar)
        self._rec(
            "rotation_replaced", "signal_gate", "trigger", ctx, sig, bar,
            param_name="max_positions",
            param_value=float(ctx.effective_max_positions(self.current_regime)),
            actual_value=float(new_mom),
            message="满槽轮动：%s 动量 %s ≥ 最弱持仓 %s 动量 %s + 滞环 %s，轮出 %d 股换入"
                    % (sig.stock_code, fmt_pct(new_mom), weakest_code,
                       fmt_pct(weakest_mom), fmt_pct(ctx.rotation_hysteresis),
                       weak_pos.quantity),
        )
        # 本 bar 排队登记新码：同 bar 后续 OPEN 按已占位计数
        if inflight is not None:
            inflight.setdefault(ctx.strategy_id, set()).add(sig.stock_code)
        # 实盘说明：虚拟现金按成交回填，SELL 未成交前 BUY 可能因现金不足被审批缩减/
        # 拒绝（已知退化）；下一 bar 信号存续时常规 OPEN 仍可按空出的槽位开仓。
        sell_order = OrderEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=self.portfolio_id,
            stock_code=weakest_code,
            trade_type=TradeType.SELL,
            signal_type=SignalType.CLOSE,
            signal_name="rotation_exit",
            quantity=weak_pos.quantity,
            price=_order_price(bar, weakest_code, weak_close),
            bar_time=bar.bar_time,
            signal_bar_date=signal_bar_date,
            period=bar.period,
        )
        buy_order = OrderEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=self.portfolio_id,
            stock_code=sig.stock_code,
            trade_type=TradeType.BUY,
            signal_type=SignalType.OPEN,
            signal_name=sig.signal_name,
            quantity=quantity,
            price=_order_price(bar, sig.stock_code, close),
            bar_time=bar.bar_time,
            signal_bar_date=signal_bar_date,
            period=bar.period,
        )
        return [sell_order, buy_order]

    def _follow_master_state(
        self,
        slave: StrategyContext,
        bar: BarEvent,
        already_sold: set,
    ) -> List[OrderEvent]:
        """follow_master 状态镜像：slave 持有的股票若 master **当前不再持有** → 全平。

        以 master 的已成交持仓为准（重启后由 live_trades 重建），而非 master 本 bar 的
        信号。语义（闭环）：master 清仓某股后，slave 在其**第一个自身周期且该股有价的
        bar** 全平该股。特性：
        - 重启安全：无需事件队列，master 持仓重建即自动补上未执行的跟随；
        - 跨周期闭环：slave 在自身下一 bar 自然检出（无需跨调用状态）；
        - 幂等：清完即止，不重复触发；
        - REDUCE 不触发：master 仅减仓时 quantity 仍 > 0 → 不跟随；仅 master 归零才跟随。
        不影响 slave 本 bar 已自行触发的卖出（already_sold 去重）；无价则留待下一 bar。
        """
        if slave.master_strategy_id is None:
            return []
        master = self._find_strategy_by_id(slave.master_strategy_id)
        if master is None:
            return []
        follow_orders: List[OrderEvent] = []
        for stock_code, pos in self._iter_positions(slave):
            if pos.quantity == 0 or stock_code in already_sold:
                continue
            if self._has_position(master, stock_code):
                continue
            close = bar.stocks.get(stock_code, {}).get("close")
            if close is None or close <= Decimal("0"):
                continue
            follow_orders.append(OrderEvent(
                strategy_id=slave.strategy_id,
                portfolio_id=self.portfolio_id,
                stock_code=stock_code,
                trade_type=TradeType.SELL,
                signal_type=SignalType.CLOSE,
                signal_name="follow_master",
                quantity=pos.quantity,
                price=_order_price(bar, stock_code, close),
                bar_time=bar.bar_time,
                signal_bar_date=_signal_bar_date_for(slave.period, bar),
                period=bar.period,
            ))
            self.recorder.record(
                gate="follow_master_sell", layer="signal_gate", action="trigger",
                portfolio_id=self.portfolio_id, strategy_id=slave.strategy_id,
                stock_code=stock_code, bar_time=bar.bar_time,
                param_name="master_strategy_id",
                param_value=slave.master_strategy_id,
                message="follow_master：master 已不再持有 %s，slave 同步全平 %d 股"
                        % (stock_code, pos.quantity),
            )
        return follow_orders

    def check_circuit_breaker(self) -> bool:
        return self.risk_manager.circuit_breaker_active

    def find_strategy(self, strategy_id: int) -> Optional[StrategyContext]:
        """按 strategy_id 在本组合策略列表中找上下文（回测/实盘共用，审计 #25 去重）。

        与 _find_strategy_by_id 同义；后者保留供主从联动内部调用，此为对外公共方法。
        """
        for ctx in self.strategies:
            if ctx.strategy_id == strategy_id:
                return ctx
        return None

    def _refresh_price_snapshot(self, bar: BarEvent) -> None:
        """用本根 bar 的有效 close(>0) 刷新持仓最新价快照。

        close=0 是 TQ NaN 规整而来（停牌/无数据），不得采用、不得覆盖已有快照。
        跨日滚动：新交易日第一次刷新时把上一交易日的最后已知价复制为「前收」
        （P1-8 三级兜底第三级）。
        """
        self._roll_valuation_date(bar.bar_time.date())
        for code, ohlcv in bar.stocks.items():
            close = ohlcv.get("close")
            if close is not None and close > 0:
                self._price_snapshot[code] = close

    def _roll_valuation_date(self, day: date) -> None:
        """估值日滚动：进入新交易日时把当前最新价快照冻结为「前收」。"""
        if self._valuation_date is None:
            self._valuation_date = day
            return
        if day <= self._valuation_date:
            return
        self._prev_close_snapshot = {
            code: px for code, px in self._price_snapshot.items() if px > 0}
        self._valuation_date = day

    def _resolve_price(self, code: str, pos: Position) -> Optional[Decimal]:
        """持仓估值价三级兜底（P1-8）：最后已知价 → 成本 → 前收。

        旧实现只有「最后已知价 → avg_cost」两级，而成本未知（继承仓桥侧未给
        cost，avg_cost=0）时会算出市值 0 → 组合净值瞬间塌掉 = 假回撤/假日亏，
        还会误触 max_drawdown 熔断。三级全缺才返回 None（调用方按 0 计并告警，
        由引擎记 risk 事件），**绝不把 avg_cost<=0 当成「价格 0」**。
        """
        price = self._price_snapshot.get(code)
        if price is not None and price > 0:
            return price
        if pos.avg_cost is not None and pos.avg_cost > 0:
            return pos.avg_cost
        prior = self._prev_close_snapshot.get(code)
        if prior is not None and prior > 0:
            return prior
        return None

    def _holdings_value(self, ctx: Optional[StrategyContext] = None) -> Decimal:
        """持仓按最近已知价的市值合计（不含现金）。须在 _refresh_price_snapshot 之后调。

        - 估值价走 ``_resolve_price`` 三级兜底（最后已知价 → 成本 → 前收，P1-8）。
        - 三级全缺 → 该仓按 0 计并登记到 ``_unpriced_codes``（组合层调用时），
          引擎据此记 WARNING + risk 事件；同一代码只在首次出现时 WARNING 一次。
        - ctx=None 合计全部策略；否则只算该策略持仓（供回测策略层净值，保证与组合层
          同一口径、Σ策略市值 == 组合市值）。
        """
        market_value = Decimal("0")
        contexts = (ctx,) if ctx is not None else self.strategies
        unpriced: set = set()
        # 净值/回撤分母的取数口：持账本锁取值，避免与 deals 镜像并发时读到
        # 半更新持仓（P0-2）。
        with self._book_guard():
            for c in contexts:
                for code, pos in self._iter_positions(c):
                    if pos.quantity == 0:
                        continue
                    price = self._resolve_price(code, pos)
                    if price is None:
                        unpriced.add(code)
                        continue
                    market_value += price * pos.quantity
            if ctx is None:
                self._unpriced_codes = unpriced
            new_codes = unpriced - self._unpriced_warned
            self._unpriced_warned &= unpriced
        for code in sorted(new_codes):
            self._unpriced_warned.add(code)
            logger.warning(
                "估值缺价：%s 无最后已知价/成本未知/无前收，按 0 计市值"
                "（组合 %s；净值将偏低，已记 risk 事件）",
                code, self.portfolio_id,
            )
        return market_value

    def holdings_value(self, ctx: StrategyContext) -> Decimal:
        """单策略持仓按最近已知价的市值（回测策略层快照用，口径同 total_value）。"""
        return self._holdings_value(ctx)

    def unpriced_codes(self) -> set:
        """最近一次组合层估值中「三级兜底全缺、按 0 计市值」的代码（P1-8）。

        引擎每根 bar 估值后取一次，转成 ``gate=valuation_missing_price`` 的
        risk 事件，让工作台能看见「净值为什么偏低」，而不是静默按 0 估值。
        """
        with self._book_guard():
            return set(self._unpriced_codes)

    def positions_detail(self, snap_date: date, ctx: Optional[StrategyContext] = None) -> list:
        """当日持仓明细（供回测快照 positions_json；实盘不调用）。

        - ctx=None：组合层，跨策略按 stock_code 聚合（数量/可卖/市值/成本相加）；
          ctx 指定：仅该策略持仓（策略层快照）。
        - 估值价与 total_value/holdings_value 同口径（三级兜底，P1-8）。
        - sellable_quantity 走 Position T+1 分桶（snap_date 前买入的份额）。
        - Decimal 字段序列化为字符串，保证 json.dumps 安全；按股票代码升序确定输出。
        """
        contexts = (ctx,) if ctx is not None else self.strategies
        agg: Dict[str, dict] = {}
        for c in contexts:
            for code, pos in c.positions.items():
                if pos.quantity == 0:
                    continue
                price = self._resolve_price(code, pos) or Decimal("0")
                slot = agg.get(code)
                if slot is None:
                    slot = {
                        "stock_code": code,
                        "quantity": 0,
                        "sellable_quantity": 0,
                        "market_value": Decimal("0"),
                        "cost_value": Decimal("0"),
                    }
                    agg[code] = slot
                slot["quantity"] += pos.quantity
                slot["sellable_quantity"] += pos.available_shares_on(snap_date)
                slot["market_value"] += price * pos.quantity
                slot["cost_value"] += pos.avg_cost * pos.quantity

        detail = []
        for code in sorted(agg):
            slot = agg[code]
            detail.append({
                "stock_code": slot["stock_code"],
                "quantity": slot["quantity"],
                "sellable_quantity": slot["sellable_quantity"],
                "market_value": str(slot["market_value"]),
                "cost_value": str(slot["cost_value"]),
            })
        return detail

    def _refresh_and_value_holdings(self, bar: BarEvent) -> Decimal:
        """刷新价格快照并返回所有持仓市值合计（不含现金）。

        估值口径：对每只持仓取「最近已知价」——本根 bar 带有效 close 的刷新后采用；
        缺席的（残缺 bar / 停牌全天无 bar）沿用快照里上一次的价；从未报过价的回退
        avg_cost。这样 BarPoller 逐票完成的残缺 1m bar 不会让缺席持仓被当 0，总市值连续。
        """
        self._refresh_price_snapshot(bar)
        return self._holdings_value()

    def total_value(self, bar: BarEvent) -> Decimal:
        """组合总市值 = 现金 + 所有策略持仓按最近已知价的市值（回测/实盘共用，审计 #25 去重）。"""
        return self.account.cash + self._refresh_and_value_holdings(bar)

    def risk_value(self, bar: BarEvent) -> Decimal:
        """风险口径净值 = 总市值 − 累计外部净流入（③，熔断/日亏/回撤的唯一分母）。

        入金/出金/分红会让总市值跳动，但那是外部现金流不是策略表现；回测没有
        这类流水，实盘若直接用总市值，入金当天会被当成「暴涨」重锚峰值、出金
        当天被当成回撤触发熔断。剔除净流入后两端口径一致（回测净流入恒 0）。
        仓位分配/资金审批仍用 ``total_value``（实际购买力，入金理应可用）。
        """
        return self.total_value(bar) - self.external_net_inflow

    def risk_equity(self) -> Decimal:
        """无 bar 时的风险口径净值（日终/重启用）= 现金 + 持仓市值 − 累计净流入。"""
        return self.account.cash + self._holdings_value() - self.external_net_inflow

    def current_value(self) -> Decimal:
        """最近已知价口径的组合总市值（现金 + 持仓市值），无需新 bar。
        日终熔断每日亏损用（#8）：14:30 时 _price_snapshot 已由 on_bar_update 刷新。"""
        return self.account.cash + self._holdings_value()

    def _find_strategy_by_id(self, strategy_id: Optional[int]) -> Optional[StrategyContext]:
        """按 strategy_id 在本组合策略列表中找上下文。"""
        if strategy_id is None:
            return None
        for ctx in self.strategies:
            if ctx.strategy_id == strategy_id:
                return ctx
        return None

    def _has_position(self, ctx: StrategyContext, stock_code: str) -> bool:
        """策略是否持有指定股票（quantity > 0）。用于主从联动约束从策略开仓范围。"""
        pos = ctx.positions.get(stock_code)
        return pos is not None and pos.quantity > 0

    def snapshot(self, snap_date: date, current_value: Decimal, bar: BarEvent = None) -> dict:
        # market_value 复用最近已知价口径（与 total_value 一致）：bar 为 None 时
        # 直接用已积累的价格快照 + avg_cost 兜底，不把缺席持仓当 0。
        if bar is not None:
            self._refresh_price_snapshot(bar)
        market_value = self._holdings_value()
        return {
            "snap_date": snap_date,
            "total_value": current_value,
            "cash": self.account.cash,
            "market_value": market_value,
            # 当日持仓明细（仅回测落 positions_json；只增字段，实盘不读本键）
            "positions": self.positions_detail(snap_date),
        }
