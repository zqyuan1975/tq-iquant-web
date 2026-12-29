from abc import ABC, abstractmethod
from datetime import date
from decimal import Decimal
from typing import Optional
import hashlib
import math

from .event import OrderEvent, TradeEvent
from .account import Account
from .position import Position
from .decision import NULL_RECORDER
from .format import fmt_money, fmt_price
from tq_iquant_shared.constants import TradeType, SignalType


# 卖出印花税分段表（2026-11-16 P1 核查修复）：此前恒按 0.0005，2023-08-28 前实为
# 0.001（2008-09-19 起单边 0.1%，更早双边 0.3% 不在回测覆盖范围，按 0.1% 兜底）。
# 版本号写入 backtest_records.params_snapshot（stamp_duty_segments），新旧结果不可混比。
STAMP_DUTY_SEGMENTS_VERSION = "cn_a_share_sell_2008_20230828_v2"
STAMP_DUTY_SEGMENTS = (
    (date(2023, 8, 28), Decimal("0.0005")),
    (date.min, Decimal("0.001")),
)
_CURRENT_STAMP_DUTY_RATE = Decimal("0.0005")

# 成交端金额复核口径（2026-12-08 核查修复）：max_order_amount 此前只在审批段按
# **信号 bar 价**校验，T+1 开盘跳空 / 顺延多日后成交价上移即可越过上限；单仓预算
# （single_open_ratio × 策略资金）同样只在信号价上定量。两者都在成交价上重算。
# 单仓预算守卫：1.5 倍是「信号价失效触发线」（成交额 > 1.5×预算 → 判定信号价
# 定量基准失效），不是仓位上限；触发后按成交价把仓位重定回**预算本身(B)**，
# 正常跳空（成交额 ≤ 1.5×预算）不缩量。1.5 只负责触发，不参与放宽仓位。
# 版本号写入 params_snapshot（fill_amount_cap_version），新旧结果不可混比。
FILL_AMOUNT_CAP_VERSION = "fill_price_amount_cap_v1"
FILL_AMOUNT_BUDGET_TOLERANCE = Decimal("1.5")

# 随机滑点（可选增量，2026-12-09）：确定性伪随机，只对压力测试显式开启。
# 与确定性滑点（固定/linear/sqrt）并存：默认 stochastic_slippage_bps=None，
# 撮合逐字走原路径；开启后抖动量由 seed + 订单身份（bar_time/code/策略/数量）
# 经 blake2b 派生 —— 同 seed 同输入必得同序列，回测可复现；换 seed 即换一条
# 压力路径。抖动为**单边不利**（BUY 上浮、SELL 下浮），不制造有利成交假象。
# 版本号随该口径写入 params_snapshot，避免与确定性滑点结果混比。
STOCHASTIC_SLIPPAGE_VERSION = "stochastic_slippage_v1"
# 随机滑点下金额守卫缩量后重撮合的收敛复核上限：抖动随重撮合重新抽样，
# 成交价可能二次上移，故必须再验一次；3 轮内仍越界则宁可拒单也不越硬顶。
_STOCHASTIC_FILL_CONVERGE_ROUNDS = 3

# 成交金额/费用的入账精度（2026-12-14）：backtest_trades 的 amount /
# commission / stamp_duty / transfer_fee 全部是 Numeric(...,2)，此前引擎按
# 未舍入 Decimal 扣现金、落库才到分，勾稽自检的 cash_flow / cash_cumulative
# 因此留下逐日 + 累计残差（实测净 +2.28 元）。现在在成交生成端就按同一精度
# 落值，现金扣减与交易明细逐字段同值。ROUND_HALF_EVEN 与 SQLAlchemy Numeric
# 绑值默认舍入一致；版本串写进 params_snapshot，旧结果不可与新结果混比。
CENT = Decimal("0.01")
FEE_ROUNDING_VERSION = "fee_cent_rounding_v1"


def to_cent(value: Decimal) -> Decimal:
    """按交易明细列精度（分）舍入金额/费用，保证引擎记账与落库同值。"""
    return Decimal(value or Decimal("0")).quantize(CENT)


def stamp_duty_rate_on(day, configured_rate: Decimal = _CURRENT_STAMP_DUTY_RATE) -> Decimal:
    """按成交日返回卖出印花税率。

    组合配置的 ``stamp_duty_rate`` 是用户显式口径：不等于现行默认 0.0005 时全区间
    照用（保住「可配置费率」语义，如测试/自定义模型）；等于默认值时按交易所历史
    分段（2023-08-28 前 0.1%）。日线及以上/分钟级的 ``order.bar_time`` 均为成交
    当日时间戳，直接取 date 比较。
    """
    if configured_rate != _CURRENT_STAMP_DUTY_RATE or day is None:
        return configured_rate
    d = day.date() if hasattr(day, "date") else day
    for start, rate in STAMP_DUTY_SEGMENTS:
        if d >= start:
            return rate
    return configured_rate


class OrderDispatcher(ABC):
    @abstractmethod
    def place_order(self, order: OrderEvent,
                    price_type: Optional[str] = None) -> Optional[TradeEvent]:
        """下单。price_type 仅盘前集合竞价路径传 "limit"（按单覆盖），默认 None。"""
        ...

    def execution_receipts(self) -> list:
        """执行回执通道（文件交接层执行器专用）：默认无回执（[]）。

        file_builtin 类 dispatcher 覆写：弹出暂存的执行失败回执，由
        LiveEngine 在记账锁内消费（file 拒单即时可见，不等 180s expire）。
        """
        return []


class T1Checker(ABC):
    @abstractmethod
    def get_available_shares(self, position: Position, query_date: date) -> int:
        ...


class SimulatedDispatcher(OrderDispatcher):
    def __init__(
        self,
        open_prices: dict = None,
        *,
        min_commission: Decimal = Decimal("5"),
        buy_commission_rate: Decimal = Decimal("0.00025"),
        sell_commission_rate: Decimal = Decimal("0.00025"),
        stamp_duty_rate: Decimal = Decimal("0.0005"),
        transfer_fee_rate: Decimal = Decimal("0.00001"),
        slippage: Decimal = Decimal("0"),
        bar_volumes: dict = None,
        slippage_impact_coef: Optional[Decimal] = None,
        price_limits: dict = None,
        impact_model: str = "linear",
        # v3 口径：默认 0，避免与组合 slippage 双计；需要 20bps 时显式传。
        impact_base: Decimal = Decimal("0"),
        impact_cap: Decimal = Decimal("0.05"),
        stochastic_slippage_bps: Optional[Decimal] = None,
        stochastic_seed: int = 20261209,
    ):
        """成本参数来自组合表，默认值 = 历史硬编码值，老调用不破。

        bar_volumes / slippage_impact_coef：#4 自适应滑点（可选）。两者均非 None
        时有效滑点 = slippage + coef×订单股数/bar成交量(股)，封顶 0.10；
        任一缺失或该票无量时回退固定 slippage（原行为）。bar_volumes 值为
        TQ Volume（单位=股，与实盘合成 bar 出口同量纲，直接按股数占比计算）。
        impact_model（层 1）：``linear``=旧口径逐位不变；``sqrt``=总冲击按
        ``slippage + impact_base + k×√参与率``（impact_base 默认 0，避免与 slippage
        双计），冲击 > impact_cap 判「不可成交」（返回 None，不下单）。
        price_limits：{(code): (跌停价, 涨停价)}，可选。提供时把**含滑点的成交价**
        夹进该区间（2026-11-16 修复滑点越板：闸门只比 open 与涨跌停，开盘贴板时
        含滑点成交价可越板）；未提供（涨跌停校验关闭/无前收/新股窗口）不夹取。
        """
        self.open_prices = open_prices or {}
        self.min_commission = min_commission
        self.buy_commission_rate = buy_commission_rate
        self.sell_commission_rate = sell_commission_rate
        self.stamp_duty_rate = stamp_duty_rate
        # 过户费（双向，2026-11-11 补齐）：A 股现行按成交额 0.001% 双边收取。
        # 默认值与非零，历史回测需重跑才与新口径可比。
        self.transfer_fee_rate = transfer_fee_rate
        self.slippage = slippage
        self.bar_volumes = bar_volumes
        self.slippage_impact_coef = slippage_impact_coef
        self.price_limits = price_limits or {}
        self.impact_model = impact_model if impact_model in ("linear", "sqrt") else "linear"
        self.impact_base = impact_base
        self.impact_cap = impact_cap
        # 随机滑点（可选）：None/0 = 关闭，撮合逐字走原路径；正数 = 单边不利抖动的
        # 上界（bps）。抖动量 U[0, bound) 由 seed + 订单身份哈希派生，回测可复现。
        self.stochastic_slippage_bps = (
            Decimal(str(stochastic_slippage_bps))
            if stochastic_slippage_bps is not None else None)
        self.stochastic_seed = int(stochastic_seed)
        # 同一 (bar_time, code, strategy, 数量) 订单在一次撮合里可能被多次重撮合
        # （金额守卫缩量后），序号按订单身份计数，保证同一笔的两次撮合抖动独立
        # 但确定性可复现；不同订单互不干扰。
        self._stochastic_seq: dict = {}

    def _stochastic_draw(self, order: OrderEvent) -> Decimal:
        """返回 [0,1) 的确定性伪随机数；按 seed + 订单身份 + 该身份调用序号派生。

        非加密用途，blake2b 取 8 字节即可。同一 seed、同一订单、同一调用次序
        必得同一序列（回测可复现）；换 seed 得到独立的压力路径。数量为 key 的
        一部分：缩量重撮合时是新数量 → 新抽样，这正是「随机滑点下缩量后必须
        收敛复核」的原因。
        """
        key = (
            f"{self.stochastic_seed}|{order.strategy_id}|{order.stock_code}|"
            f"{order.bar_time}|{order.quantity}"
        ).encode("utf-8")
        # 同一 key 的重复调用（如同一笔先审批后重撮合）用序号区分
        seq = self._stochastic_seq.get(key, 0)
        self._stochastic_seq[key] = seq + 1
        digest = hashlib.blake2b(key + b"|" + str(seq).encode("utf-8"), digest_size=8).digest()
        return Decimal(int.from_bytes(digest, "big")) / Decimal(2 ** 64)

    def _effective_slippage(self, order: OrderEvent) -> Optional[Decimal]:
        """#4 自适应滑点：线性（旧口径）/ sqrt（层 1）两档。

        linear：冲击 = k×订单股数/bar 成交量，与固定滑点相加，封顶 0.10。
        sqrt：总冲击 = 组合 slippage + impact_base（默认 0）+ k×√参与率；
        impact_base+k×√参与率 超过 impact_cap（默认 5%）返回 None，
        由 ``place_order`` 视为「不可成交」不下单（容量切片把量压到参与率以内后
        一般不会命中，此闸门用于兜底异常大单）。
        bar_volumes 值为 TQ Volume（单位=股），直接按股数占比计算。
        """
        if self.bar_volumes is None or self.slippage_impact_coef is None:
            return self.slippage
        vol = self.bar_volumes.get(order.stock_code)
        if not vol:
            return self.slippage
        participation = (
            Decimal(order.quantity) / Decimal(int(vol))
        )
        if self.impact_model == "sqrt":
            # 用 str() 转 Decimal，避免二进制浮点尾差（0.1 → 0.1000000000000000055…）
            _sqrt_p = Decimal(str(math.sqrt(float(participation))))
            impact = self.impact_base + self.slippage_impact_coef * _sqrt_p
            if impact > self.impact_cap:
                return None
            return self.slippage + impact
        impact = self.slippage_impact_coef * participation
        return min(self.slippage + impact, Decimal("0.10"))

    def place_order(self, order: OrderEvent) -> Optional[TradeEvent]:
        price = self.open_prices.get(order.stock_code)
        # 非正成交价（前复权伪影/停牌无价）不成交：负价买入会让现金倒增、股数失真
        if not price or price <= 0:
            return None
        # 滑点：买入成交价上浮、卖出成交价下浮（#4 开启时按量动态上浮）
        slippage = self._effective_slippage(order)
        # sqrt 冲击超过上限 → 判不可成交（异常大单兜底，容量切片正常情况下已拦下）
        if slippage is None:
            return None
        # 随机滑点（可选）：在确定性滑点之上叠加单边不利抖动 U[0,bps)。关闭时
        # 这段完全不执行（None），撮合逐字等于原路径。抖动作用于滑点而非直接
        # 改价，故买卖两侧都是不利方向：BUY 上浮、SELL 下浮；随后同样受涨跌停
        # 夹取约束，不会产生越板成交价。
        if self.stochastic_slippage_bps is not None and self.stochastic_slippage_bps > 0:
            jitter = (self.stochastic_slippage_bps / Decimal("10000")) * self._stochastic_draw(order)
            slippage = slippage + jitter
        if order.trade_type.value == "BUY":
            fill_price = price * (Decimal("1") + slippage)
        else:
            fill_price = price * (Decimal("1") - slippage)
        # 滑点越板夹取（2026-11-16）：开盘贴板时 open 合法但含滑点成交价会越板
        # （买入 > 涨停 / 卖出 < 跌停 = 凭空多付或少收）。只夹「滑点推出去的那一侧」：
        # 买价只受涨停上限约束、卖价只受跌停下限约束——若原始 open 本身就在区间外
        # （数据缺口/复牌跳空），保持不变，避免把「已成交价」反向拉回制造假收益。
        bounds = self.price_limits.get(order.stock_code)
        if bounds:
            _low, _high = bounds
            if order.trade_type.value == "BUY":
                if _high is not None and fill_price > _high:
                    fill_price = _high
            else:
                if _low is not None and fill_price < _low:
                    fill_price = _low
        # 入账金额先到分：交易明细 amount 列为 Numeric(15,2)，费用按同一成交额
        # 计算后再各自到分——引擎现金扣减与落库值逐字段相同（2026-12-14）。
        amount = to_cent(fill_price * order.quantity)
        is_sell = order.trade_type.value == "SELL"
        rate = self.sell_commission_rate if is_sell else self.buy_commission_rate
        commission = to_cent(max(self.min_commission, amount * rate))
        # 印花税按成交日分段（2023-08-28 前 0.1%，之后 0.05%），见 stamp_duty_rate_on
        stamp_duty = (
            to_cent(amount * stamp_duty_rate_on(order.bar_time, self.stamp_duty_rate))
            if is_sell else Decimal("0")
        )
        # 过户费：买卖双向按成交额计（组合 transfer_fee_rate，默认 0.001%）
        transfer_fee = to_cent(amount * self.transfer_fee_rate)
        return TradeEvent(
            strategy_id=order.strategy_id,
            portfolio_id=order.portfolio_id,
            stock_code=order.stock_code,
            trade_type=order.trade_type,
            price=fill_price,
            quantity=order.quantity,
            amount=amount,
            commission=commission,
            stamp_duty=stamp_duty,
            transfer_fee=transfer_fee,
            ref_price=price,
            trade_time=order.bar_time,
            signal_type=order.signal_type,
            signal_name=order.signal_name,
        )


class SimulatedT1Checker(T1Checker):
    def get_available_shares(self, position: Position, query_date: date) -> int:
        # T+1：query_date 之前买入的份额可卖，当日买入不可卖
        return position.available_shares_on(query_date)


class LiveT1Checker(T1Checker):
    """实盘 T+1 检查：以桥 /positions 的 available（m_nCanUseVolume）为 SELL 上限。

    LiveEngine 每 bar 刷一次 _available_map（一次 /positions HTTP），
    get_available_shares 取 min(本策略持有量, 桥可用)——Core 账面虚高时不再超发 SELL。
    桥无该仓/未取到 → 全量放行（券商端 T+1 兜底，G6 处理拒单；避免误伤正常卖出）。
    """

    def __init__(self):
        self._available_map = {}
        # fail-open 保护（2026-12-15）：桥 /positions 刷新失败或该票未返回时，
        # 不再无上限全量放行——按单票单次最大可卖量封顶（None=不限，保持旧语义）。
        self._fail_open_max_qty = None
        # 由桥行 volume/yesterday_volume 保守估算的 code（缺 available 时退化口径）。
        self._estimated_codes = set()
        # 当前处于 fail-open 状态（bridge 刷新失败）的会话内标记（供日志/事件）。
        self._fail_open_active = False

    def set_available_map(self, available_map: dict, *,
                          estimated_codes=None) -> None:
        self._available_map = dict(available_map or {})
        self._estimated_codes = set(estimated_codes or ())
        self._fail_open_active = False

    def set_fail_open_max_qty(self, max_qty: Optional[int]) -> None:
        """设置 fail-open 单票最大放行量（None/<=0=不限，保持旧全量放行）。"""
        if max_qty is None:
            self._fail_open_max_qty = None
            return
        value = int(max_qty)
        self._fail_open_max_qty = value if value > 0 else None

    def mark_fail_open(self, active: bool = True) -> None:
        """记录本 bar 桥 /positions 刷新失败（fail-open 生效）。"""
        self._fail_open_active = bool(active)

    def estimated_codes(self) -> set:
        """缺 available 由 volume/yesterday_volume 估算的 code 集合（观测用）。"""
        return set(self._estimated_codes)

    def snapshot_map(self) -> dict:
        """当前可用量表副本（状态恢复判定用，不暴露内部引用）。"""
        return dict(self._available_map)

    def get_available_shares(self, position: Position, query_date: date) -> int:
        avail = self._available_map.get(position.stock_code)
        if avail is None:
            cap = self._fail_open_max_qty
            if cap is not None:
                return min(position.quantity, cap)
            return position.quantity
        return min(position.quantity, avail)

    def peek_available(self, stock_code: str) -> Optional[int]:
        """取某票当前可用量（不在表 → None，表示 fail-open 路径）。"""
        return self._available_map.get(stock_code)

    def consume_available(self, stock_code: str, quantity: int) -> None:
        """F6：SELL 下单成功后从 bar 可用量扣减（同 bar 后续 SELL 见递减后的值）。

        每 bar _refresh_available_map 重设快照（一次 /positions），本 bar 内按成交顺序
        递减——A 卖 600 + B 卖 400、available 800 → B 只见 200，避免同 bar 多策略超卖
        （券商拒掉超出的部分）。只在下单成功（桥受理）后调用，拒单/失败不扣。
        fail-open 路径（表内无该票）同样按失败上限递减，避免多策略把它绕过。
        """
        avail = self._available_map.get(stock_code)
        if avail is None:
            if self._fail_open_max_qty is None:
                return
            avail = self._fail_open_max_qty
        self._available_map[stock_code] = max(0, avail - quantity)


class ExecutionEngine:
    def __init__(self, dispatcher: OrderDispatcher, t1_checker: T1Checker,
                 recorder=None, lot_size_of=None, stats: Optional[dict] = None):
        self._dispatcher = dispatcher
        self._t1_checker = t1_checker
        # 决策闸门采集（调参可观测性）：默认空采集器，回测/实盘引擎注入同一实例
        self.recorder = recorder or NULL_RECORDER
        # 交易手数回调（可选，默认 None=恒 100 股，原行为）。
        # 可转债 10 张取整开启时由回测引擎注入 lot_size_for(code, bond_lot_enabled)。
        self._lot_size_of = lot_size_of
        # 执行统计（回测每 bar 重建引擎时共享同一 dict）：按订单对象去重，
        # 金额上限与单仓预算分别计数；保留对象引用避免 id 在运行期内复用。
        self.stats: dict = stats if stats is not None else {}

    def _count_order_once(self, order: OrderEvent, counter: str) -> None:
        refs = self.stats.setdefault("_order_refs", {})
        refs[id(order)] = order
        seen = self.stats.setdefault(f"_{counter}_order_ids", set())
        if id(order) in seen:
            return
        seen.add(id(order))
        self.stats[counter] = int(self.stats.get(counter, 0)) + 1

    def _lot(self, stock_code: str) -> int:
        if self._lot_size_of is None:
            return 100
        return self._lot_size_of(stock_code)

    def t1_sell_shortfall(self, order: OrderEvent,
                          position: Optional[Position]) -> int:
        """卖出单被「T+1 可卖量」挡下的股数（只读判定：不记事件、不改任何状态）。

        B（2026-12-25）：回测成交步拿到 ``None`` 成交时，用它把「T+1 阻塞」从
        其它拒单原因（停牌无价/涨跌停/资金/容量）里区分出来——只有 T+1 阻塞才落
        「待平仓」状态（次一可卖时点无条件执行）。口径与 ``cap_quantity`` 的 SELL
        分支同源：可卖量 = 持仓的 T+1 可用股数；不足一手（且不属清仓残仓例外）
        即判阻塞，返回未覆盖的股数（<=0 表示未被 T+1 挡）。
        """
        if position is None or order.bar_time is None:
            return 0
        if int(getattr(position, "quantity", 0) or 0) <= 0:
            return 0
        try:
            available = int(self._t1_checker.get_available_shares(
                position, order.bar_time.date()) or 0)
        except Exception:  # noqa: BLE001 — 判定失败不落状态（宁可不标记）
            return 0
        wanted = int(order.quantity or 0)
        qty = min(wanted, available)
        # 不足一手的清仓例外（可转债 5 张/历史残仓）在 cap_quantity 里是放行的，
        # 此处同样不算阻塞。
        if qty == int(position.quantity) and qty > 0 and qty < position.lot_size:
            return 0
        if qty >= wanted:
            return 0
        if qty < position.lot_size:
            return wanted - qty
        # 部分可卖（≥一手）：cap_quantity 会缩量成交、残量按原单回队（既有机制），
        # 不需要待平仓状态；此处只在「可卖量连一手都不到」时判为阻塞。
        return 0

    def _rec_gate(self, gate, action, order, layer, *, requested=None, final=None,
                  param_name=None, param_value=None, actual_value=None, message=None):
        self.recorder.record(
            gate=gate, layer=layer, action=action,
            portfolio_id=order.portfolio_id or 0,
            strategy_id=order.strategy_id,
            stock_code=order.stock_code,
            bar_time=order.bar_time,
            requested_qty=requested, final_qty=final,
            param_name=param_name, param_value=param_value,
            actual_value=actual_value, message=message,
        )

    def cap_quantity(
        self,
        order: OrderEvent,
        account: Account,
        position: Optional[Position],
        *,
        strategy_position_value: Optional[Decimal] = None,
        strategy_capital_limit: Optional[Decimal] = None,
        max_order_amount: Optional[Decimal] = None,
        single_open_budget: Optional[Decimal] = None,
        available_cash_cap: Optional[Decimal] = None,
    ) -> Optional[int]:
        """审批/T+1 量上限：返回最终下单量（None=不通过不下单）。

        BUY：account.approve_order（策略持仓上限 + 组合现金）；
        SELL：t1_checker 可用股数（回测 Simulated 按日分桶 / 实盘桥 available）。
        execute 与 LiveEngine._handle_bar（切片5 落 submitted 前）共用，保证 DB
        下单量与实发一致。

        #3 策略级敞口上限（可选，默认 None 不启用）：strategy_capital_limit 非 None
        时 BUY 可买额度 = min(现金, 上限 - strategy_position_value)——策略总持仓市值
        ≤ capital_ratio × 初始资金。缩量/拒单记 exposure_cap 闸门事件（敞口为 binding
        约束时），否则沿用 insufficient_funds/order_shrunk（现金为 binding 约束）。

        available_cash_cap（实盘账户全貌对齐，可选，仅 BUY 生效）：非 None 时
        现金上限取 min(账本现金, 该值)——真实账户可用资金（快照表 × 0.98 缓冲）
        透传 approve_order.cash_override，防虚拟虚高导致柜台拒单。"""
        if order.trade_type.value == "BUY":
            self._count_order_once(order, "buy_orders")
            lot = self._lot(order.stock_code)
            use_exposure = strategy_capital_limit is not None
            pos_value = (
                (strategy_position_value or Decimal("0")) if use_exposure
                else (position.market_value if position else Decimal("0"))
            )
            approved, qty = account.approve_order(
                order.quantity, order.price or Decimal("0"), pos_value,
                strategy_capital_limit_override=strategy_capital_limit if use_exposure else None,
                lot_size=lot,
                cash_override=available_cash_cap,
            )
            # 现金 binding 值 = min(账本现金, 真实可用上限)：文案与事件 actual_value
            # 必须打这个值，不能只打 account.cash（2026-11-10 001311 实证：文案
            # 「按可用现金 107,164.10」而真正 binding 的是 cash_cap=5,155.30）。
            cash_cap = account.cash
            if available_cash_cap is not None and available_cash_cap < cash_cap:
                cash_cap = available_cash_cap
            # binding 约束判定：敞口余量 < 现金 → 缩量/拒单归因于策略敞口上限
            exposure_binds = use_exposure and (
                strategy_capital_limit - pos_value < cash_cap
            )
            if not approved or qty < lot:
                # 资金不足：不足 1 手拒单（account.insufficient_count 已在 approve_order 内自增）
                if exposure_binds:
                    self._rec_gate(
                        "exposure_cap", "reject", order, "capital_gate",
                        requested=order.quantity, final=0,
                        param_name="capital_ratio", param_value=float(strategy_capital_limit),
                        actual_value=float(pos_value),
                        message="策略敞口上限拒单：策略持仓市值 %s + 新单超出上限 %s"
                                "（capital_ratio × 初始资金），缩量后不足 1 手"
                                % (fmt_money(pos_value), fmt_money(strategy_capital_limit)),
                    )
                else:
                    self._rec_gate(
                        "insufficient_funds", "reject", order, "capital_gate",
                        requested=order.quantity, final=0,
                        param_name="cash", actual_value=float(cash_cap),
                        message="资金不足拒单：需 %s 元买 %d 股 @%s，可用现金 %s（缩量后 %d 股<1手）"
                                % (fmt_money(order.price * order.quantity if order.price else 0),
                                   order.quantity, fmt_price(order.price),
                                   fmt_money(cash_cap), qty),
                    )
                return None
            if qty < order.quantity:
                # 资金够 1 手但不足额 → 缩量
                if exposure_binds:
                    self._rec_gate(
                        "exposure_cap", "shrink", order, "capital_gate",
                        requested=order.quantity, final=qty,
                        param_name="capital_ratio", param_value=float(strategy_capital_limit),
                        actual_value=float(pos_value),
                        message="策略敞口上限缩量：请求 %d 股，策略持仓市值 %s，上限 %s"
                                "（capital_ratio × 初始资金），缩至 %d 股 @%s"
                                % (order.quantity, fmt_money(pos_value),
                                   fmt_money(strategy_capital_limit), qty,
                                   fmt_price(order.price)),
                    )
                else:
                    self._rec_gate(
                        "order_shrunk", "shrink", order, "capital_gate",
                        requested=order.quantity, final=qty,
                        param_name="cash", actual_value=float(cash_cap),
                        message="资金不足缩量：请求 %d 股，按可用现金 %s 缩至 %d 股 @%s"
                                "（账本现金 %s）"
                                % (order.quantity, fmt_money(cash_cap), qty,
                                   fmt_price(order.price), fmt_money(account.cash)),
                    )
            # 策略级单笔最大买入金额（None=不限）：审批通过后金额封顶，
            # 缩到该金额能买的整手股数（不足 1 手拒单）。仅 BUY 路径。
            if (max_order_amount is not None and max_order_amount > 0
                    and order.price and order.price > 0):
                max_qty = int(float(max_order_amount) / float(order.price) / lot) * lot
                if max_qty < qty:
                    self._count_order_once(order, "amount_cap_hits")
                    if max_qty < lot:
                        self._rec_gate(
                            "order_amount_cap", "reject", order, "capital_gate",
                            requested=order.quantity, final=0,
                            param_name="max_order_amount", param_value=float(max_order_amount),
                            actual_value=float(order.price * qty),
                            message="单笔最大金额拒单：%s 元上限按 %s 只能买 %d 股，不足 1 手"
                                    % (fmt_money(max_order_amount),
                                       fmt_price(order.price), max_qty),
                        )
                        return None
                    self._rec_gate(
                        "order_amount_cap", "shrink", order, "capital_gate",
                        requested=order.quantity, final=max_qty,
                        param_name="max_order_amount", param_value=float(max_order_amount),
                        actual_value=float(order.price * max_qty),
                        message="单笔最大金额缩量：请求 %d 股，%s 元上限按 %s 缩至 %d 股（整手）"
                                % (order.quantity, fmt_money(max_order_amount),
                                   fmt_price(order.price), max_qty),
                    )
                    qty = max_qty
            # 单仓预算守卫（信号价失效保护）：
            #   触发线 = 1.5 × 预算 -> 成交额相对信号价定量偏离 >50%，判定信号价基准失效
            #   缩量目标 = 预算本身(B) -> 按成交价把仓位拉回目标仓位，不放宽到 1.5 倍
            # 1.5 是「异常触发器」而非仓位上限；与成交后 _enforce_buy_fill_cap 同口径；
            # 实盘在发单前截断，绝不事后重下。
            if (single_open_budget is not None and single_open_budget > 0
                    and order.price and order.price > 0):
                budget = Decimal(single_open_budget)
                budget_trigger = budget * FILL_AMOUNT_BUDGET_TOLERANCE
                if order.price * qty > budget_trigger:
                    max_qty = int(budget / order.price / lot) * lot
                    if max_qty < qty:
                        self._count_order_once(order, "single_open_budget_hits")
                        if max_qty < lot:
                            self._rec_gate(
                                "single_open_budget_guard", "reject", order, "capital_gate",
                                requested=order.quantity, final=0,
                                param_name="single_open_budget",
                                param_value=float(single_open_budget),
                                actual_value=float(order.price * qty),
                                message="信号价偏离>50%%拒单：预算 %s，按成交价 %s 重定不足 1 手"
                                        % (fmt_money(single_open_budget), fmt_price(order.price)),
                            )
                            return None
                        self._rec_gate(
                            "single_open_budget_guard", "shrink", order, "capital_gate",
                            requested=order.quantity, final=max_qty,
                            param_name="single_open_budget",
                            param_value=float(single_open_budget),
                            actual_value=float(order.price * qty),
                            message="信号价偏离>50%%缩量：请求 %d 股，预算 %s，按成交价 %s 重定至 %d 股"
                                    % (order.quantity, fmt_money(single_open_budget),
                                       fmt_price(order.price), max_qty),
                        )
                        qty = max_qty
            return qty
        if position is None or order.bar_time is None:
            return None
        available = self._t1_checker.get_available_shares(
            position, order.bar_time.date()
        )
        qty = min(order.quantity, available)
        # SELL 手数随持仓（建仓时按标的类型定档：转债 10 张 / 股票 100 股）。
        # 例外：清仓且持仓本身不足一手（可转债 5 张、缩量历史残仓）——A 股允许
        # 不足一手的余额一次性卖出，否则这类残仓永远卖不掉（可用不足的部分
        # 仍按原逻辑拒单，保守语义不变）。
        sell_lot = position.lot_size
        is_odd_lot_clear = (
            qty == position.quantity and position.quantity > 0
            and qty < sell_lot
        )
        if qty < sell_lot and not is_odd_lot_clear:
            self._rec_gate(
                "t1_insufficient", "block", order, "t1",
                requested=order.quantity, final=qty,
                param_name="available_shares", actual_value=float(available),
                message="T+1 可卖不足：请求 %d 股，可用 %d 股，可成交量 %d <%d"
                        % (order.quantity, available, qty, sell_lot),
            )
            return None
        if qty < order.quantity:
            self._rec_gate(
                "t1_clamp", "clamp", order, "t1",
                requested=order.quantity, final=qty,
                param_name="available_shares", actual_value=float(available),
                message="T+1 可卖钳量：请求 %d 股，可用 %d 股，实卖 %d 股"
                        % (order.quantity, available, qty),
            )
        return qty

    def _fit_buy_qty_to_cash(
        self, price: Decimal, cash: Decimal, quantity: int,
        lot_size: int = 100, *,
        buy_rate: Optional[Decimal] = None,
        min_commission: Optional[Decimal] = None,
    ) -> int:
        """费用感知缩量：返回 ≤ quantity 的最大整手倍数，使
        成交额 + 佣金 ≤ 可用现金（approve_order 只卡 price×qty，未预留佣金，
        大额买入在取整尾款 < 手续费时会透支现金）。不足一手返回 0。

        lot_size（可选，默认 100=股票原行为）：可转债 10 张取整时传 10。

        buy_rate / min_commission（可选，显式费用口径）：实盘 dispatcher 无
        费率属性，由调用方从组合 cost_params 传入（LiveEngine）；缺省回退
        dispatcher 属性，再缺省用历史硬编码值。

        只需检查 quantity 与 quantity-lot_size：每缩一手省下的金额
        远大于该手的佣金，故最大可行量只可能是这两者之一。
        """
        if price <= 0 or cash <= 0 or quantity < lot_size:
            return 0
        if buy_rate is None:
            buy_rate = getattr(
                self._dispatcher, "buy_commission_rate", Decimal("0.00025")
            )
        if min_commission is None:
            min_commission = getattr(self._dispatcher, "min_commission", Decimal("5"))
        # 过户费（双向）：资金拟合必须与成交计费同口径，否则末手可能超现金
        transfer_rate = getattr(
            self._dispatcher, "transfer_fee_rate", Decimal("0"))
        for q in (quantity, quantity - lot_size):
            if q < lot_size:
                continue
            # 与 SimulatedDispatcher.place_order 同口径：各金额先到分再判现金，
            # 避免「守卫按未舍入值判通过、记账按舍入值扣款」产生边界透支/误缩量。
            amount = to_cent(price * q)
            commission = to_cent(max(min_commission, amount * buy_rate))
            if amount + commission + to_cent(amount * transfer_rate) <= cash:
                return q
        return 0

    def _enforce_buy_fill_cap(self, order: OrderEvent, trade: TradeEvent, *,
                              max_order_amount: Optional[Decimal],
                              single_open_budget: Optional[Decimal],
                              price_type: Optional[str]) -> Optional[TradeEvent]:
        """成交端金额复核：按**实际成交价**重算上限内的整手股数（BUY）。

        修两个只在成交价上才暴露的越界（2026-12-08 核查）：

        1. ``max_order_amount`` 硬顶：审批段用信号 bar 价定量，T+1 开盘跳空或顺延
           多日后成交价上移，成交额可越过上限（实证：4007 笔买入中 345 笔 >60 万，
           最大 69.41 万）；
        2. 单仓预算守卫（信号价失效保护）：成交额 > 1.5 × 预算 -> 判定信号价定量
           基准失效（实证：2023-02-14 单笔占净值 14.71%，为 4% 预算的 3.68 倍），
           触发后按成交价把仓位**重定回预算本身**，防止单票权重被动放大；1.5 只是
           触发线，不是放宽后的仓位上限。

        缩量后按新数量重下一单；不足 1 手不予成交（返回 None）。两者都未命中时
        原样返回 trade（正常路径零改动）。
        """
        price = getattr(trade, "price", None)
        if price is None or price <= 0:
            return trade
        cap = None
        gate = "order_amount_cap"
        param_name = "max_order_amount"
        param_value = None
        if max_order_amount is not None and max_order_amount > 0:
            cap = Decimal(max_order_amount)
            param_value = float(max_order_amount)
            if trade.amount > cap:
                self._count_order_once(order, "amount_cap_hits")
        if single_open_budget is not None and single_open_budget > 0:
            budget = Decimal(single_open_budget)
            budget_trigger = budget * FILL_AMOUNT_BUDGET_TOLERANCE
            if trade.amount > budget_trigger:
                self._count_order_once(order, "single_open_budget_hits")
                # 触发后缩量目标 = 预算 B（不是 1.5×B），与 max_order_amount 取严
                if cap is None or budget < cap:
                    cap = budget
                    gate = "single_open_budget_guard"
                    param_name = "single_open_budget"
                    param_value = float(single_open_budget)
        if cap is None or trade.amount <= cap:
            return trade
        lot = self._lot(order.stock_code)
        max_qty = int(cap / price / lot) * lot
        if max_qty < lot:
            self._rec_gate(
                gate, "reject", order, "capital_gate",
                requested=order.quantity, final=0,
                param_name=param_name, param_value=param_value,
                actual_value=float(trade.amount),
                message="成交端金额拒单：成交价 %s × %d 股 = %s 超上限 %s，"
                        "按上限只能买 %d 股（不足 1 手）"
                        % (fmt_price(price), order.quantity, fmt_money(trade.amount),
                           fmt_money(cap), max_qty),
            )
            return None
        self._rec_gate(
            gate, "shrink", order, "capital_gate",
            requested=order.quantity, final=max_qty,
            param_name=param_name, param_value=param_value,
            actual_value=float(trade.amount),
            message="成交端金额缩量：成交价 %s 高于信号价，%d 股成交额 %s 超上限 %s，"
                    "缩至 %d 股（整手）"
                    % (fmt_price(price), order.quantity, fmt_money(trade.amount),
                       fmt_money(cap), max_qty),
        )
        order.quantity = max_qty
        # 重撮合上限复核：
        # - 确定性滑点（默认）：成交价 = open × (1+固定/linear/sqrt 冲击)，冲击随
        #   qty 单调不减；缩量用首次（较高）价算 max_qty = cap/fill_price，重撮合
        #   qty↓ → 冲击↓ → 新价 ≤ 原价 → 新 amount ≤ cap，不会二次越界。保持原
        #   路径逐字不变（不额外调用 _place、不改审计）。
        # - 随机滑点（可选增量）：抖动按新数量重新抽样，新价可能高于首次价导致
        #   二次越界，故循环复核，收敛上限 _STOCHASTIC_FILL_CONVERGE_ROUNDS；
        #   仍不收敛则拒单，宁可不成交也不越硬顶。
        _stochastic = getattr(self._dispatcher, "stochastic_slippage_bps", None)
        if _stochastic is None or _stochastic <= 0:
            return self._place(order, price_type)
        lot = self._lot(order.stock_code)
        rechecks = 0
        while True:
            retried = self._place(order, price_type)
            if retried is None:
                return None
            if retried.amount <= cap:
                return retried
            if rechecks >= _STOCHASTIC_FILL_CONVERGE_ROUNDS:
                self._rec_gate(
                    gate, "reject", order, "capital_gate",
                    requested=order.quantity, final=0,
                    param_name=param_name, param_value=param_value,
                    actual_value=float(retried.amount),
                    message="随机滑点金额复核不收敛（%d 轮仍越上限 %s），拒单"
                            % (rechecks, fmt_money(cap)),
                )
                return None
            rechecks += 1
            next_qty = int(cap / retried.price / lot) * lot
            if next_qty < lot:
                self._rec_gate(
                    gate, "reject", order, "capital_gate",
                    requested=order.quantity, final=0,
                    param_name=param_name, param_value=param_value,
                    actual_value=float(retried.amount),
                    message="随机滑点金额复核缩量后不足 1 手，拒单",
                )
                return None
            self._rec_gate(
                gate, "shrink", order, "capital_gate",
                requested=order.quantity, final=next_qty,
                param_name=param_name, param_value=param_value,
                actual_value=float(retried.amount),
                message="随机滑点金额复核第 %d 轮：重撮合价 %s 成交额 %s 仍越上限，"
                        "再缩至 %d 股"
                        % (rechecks, fmt_price(retried.price),
                           fmt_money(retried.amount), next_qty),
            )
            order.quantity = next_qty

    def _place(self, order: OrderEvent,
               price_type: Optional[str] = None) -> Optional[TradeEvent]:
        """调通道下单；price_type 仅在盘前路径非空时透传（按单覆盖委托价类型）。

        有值时要求通道接受该关键字（HttpBridgeDispatcher）；其它 dispatcher /
        回测 SimulatedDispatcher / 测试替身通常只声明 place_order(order)，
        因此默认分支不传该参数，保持既有签名与行为。
        """
        if price_type:
            return self._dispatcher.place_order(order, price_type=price_type)
        return self._dispatcher.place_order(order)

    def execute(
        self,
        order: OrderEvent,
        account: Account,
        position: Optional[Position],
        apply: bool = True,
        *,
        strategy_position_value: Optional[Decimal] = None,
        strategy_capital_limit: Optional[Decimal] = None,
        max_order_amount: Optional[Decimal] = None,
        single_open_budget: Optional[Decimal] = None,
        buy_fee_cfg: Optional[tuple] = None,
        price_type: Optional[str] = None,
        available_cash_cap: Optional[Decimal] = None,
        bypass_cap: bool = False,
    ) -> Optional[TradeEvent]:
        """执行订单。

        apply=True（回测/旧实盘）：place_order 成功后立即 apply_trade 更新账户持仓。
        apply=False（切片5 实盘）：只审批 + 发单，不 apply_trade——成交回报轮询回填
        确认 filled 后才由 LiveEngine._apply_filled_trade 更新（submitted 阶段不 apply，
        避免受理即成交的近似；I4 崩溃窗口下 DB 有 submitted 记录即可）。

        #3 策略级敞口上限（可选）：两个 strategy_* 参数透传 cap_quantity，默认 None
        不启用（实盘 LiveEngine._handle_bar 按策略 exposure_cap_enabled 同式传入，
        回测/实盘行为一致）。

        max_order_amount（可选，None=不限）：策略级单笔最大买入金额，透传
        cap_quantity（回测/实盘双端同一闸门）。

        single_open_budget（可选，None=不校验）：单仓预算 B = single_open_ratio ×
        策略资金。提交审批与回测成交后均复核：成交额 > 1.5×B 判定信号价基准失效
        并触发保护，触发后按成交价把仓位重定回 B（不放宽到 1.5 倍），防止旧信号价
        定量、新价格成交造成异常大单；实盘 apply=False 只在发单前缩量，不做事后重下。

        buy_fee_cfg（可选，(最低佣金, 买入费率)，实盘从组合 cost_params 传入）：
        实盘 BUY 费用感知前置钳制口径——approve_order 只卡价×量，尾款不足佣金
        会透支虚拟现金（与回测 apply 段的费用兜底同一审批正确性语义）。桥通道
        place_order 即真实发单、无法二次改量重发，故该钳制必须在发单前按委托价
        完成；回测（apply=True）不传，维持成交后按实际成交价（含滑点+费用）的
        最终兜底，行为不变。

        price_type（可选，盘前集合竞价或实盘金额硬顶保护传 "limit"）：按单覆盖
        桥的委托价类型（QMT 桥 prType=11、审批价原样下发）；None = 通道按配置默认。
        仅在有值时透传给 place_order，回测/其它通道（不接受该参数）行为不变。

        available_cash_cap（可选，仅 BUY 生效）：可用现金上限透传 ``cap_quantity``。
        实盘用于「账户全仓可用资金」钳制虚拟现金；回测用于**参与率模型的残量现金
        预留**（残量必须显式占住现金，不能被其他信号挪用）。None = 旧行为。
        """
        # bypass_cap（柜台可卖量一键清仓专用）：数量已由柜台真实可卖量定死，
        # 跳过平台虚拟 T+1/资金/仓位二次审批；真实可卖性由柜台最终校验。
        # 默认 False，回测与常规实盘审批链逐字不变。
        capped = (int(order.quantity) if bypass_cap else self.cap_quantity(
            order, account, position,
            strategy_position_value=strategy_position_value,
            strategy_capital_limit=strategy_capital_limit,
            max_order_amount=max_order_amount,
            single_open_budget=single_open_budget,
            available_cash_cap=available_cash_cap,
        ))
        if capped is None:
            return None
        order.quantity = capped

        # 实盘（apply=False）BUY 费用感知前置钳制（发单前，防桥通道二次重发）：
        # approve 只卡价×量，按委托价 + buy_fee_cfg 佣金口径缩到费用可覆盖的
        # 最大整手倍数；不足一手拒单。与 apply 段的费用兜底同一审批正确性语义，
        # 仅「落库 apply」差异保留。
        if not apply and buy_fee_cfg is not None and order.trade_type == TradeType.BUY:
            lot = self._lot(order.stock_code)
            px = order.price or Decimal("0")
            if px > 0:
                fit_qty = self._fit_buy_qty_to_cash(
                    px, account.cash, order.quantity, lot,
                    buy_rate=buy_fee_cfg[1], min_commission=buy_fee_cfg[0],
                )
                if fit_qty < lot:
                    self._rec_gate(
                        "insufficient_funds", "reject", order, "capital_gate",
                        requested=order.quantity, final=0,
                        param_name="cash", actual_value=float(account.cash),
                        message="买入成本（含佣金）超可用现金：需 %s，可用 %s"
                                % (fmt_money(px * order.quantity), fmt_money(account.cash)),
                    )
                    return None
                if fit_qty < order.quantity:
                    self._rec_gate(
                        "order_shrunk", "shrink", order, "capital_gate",
                        requested=order.quantity, final=fit_qty,
                        param_name="cash", actual_value=float(account.cash),
                        message="买入佣金超出尾款，缩量 %d → %d @ %s"
                                % (order.quantity, fit_qty, fmt_price(px)),
                    )
                    order.quantity = fit_qty

        trade = self._place(order, price_type)
        if not trade:
            return None

        # 成交端金额复核（2026-12-08 核查修复）：单笔上限 / 单仓预算一律以**实际
        # 成交价**再验一次——审批段用的是信号 bar 价，跳空或顺延后成交价上移即可
        # 让成交额越过上限。缩量后按新数量重下一单，不足 1 手不予成交。
        if (apply and order.trade_type == TradeType.BUY
                and (max_order_amount is not None or single_open_budget is not None)):
            trade = self._enforce_buy_fill_cap(
                order, trade,
                max_order_amount=max_order_amount,
                single_open_budget=single_open_budget,
                price_type=price_type,
            )
            if trade is None:
                return None

        # 跳空高开保护：BUY 实际成交成本（含滑点+佣金+印花税）超可用现金 →
        # 用实际成交价 trade.price（已含滑点）重新审批，缩量到整手或拒单。
        # 原因：cap_quantity 用信号 bar 收盘价审批，place_order 用下一 bar 开盘价成交，
        # 跳空高开时实际成本 > 审批金额，不加此守卫则 deduct_cash 后现金为负。
        if apply and order.trade_type == TradeType.BUY:
            buy_lot = self._lot(order.stock_code)
            # P2-1：判据必须与 account.apply_trade 的扣款口径一致（含过户费）。
            # 漏 transfer_fee 时「现金刚好够佣金+印花税」的单会扣出极小负现金。
            cost = (trade.amount + trade.commission + trade.stamp_duty
                    + trade.transfer_fee)
            # R2：二次审批触发条件 = 实际成本超现金 或 超策略敞口余量（capital_ratio ×
            # 初始资金 − 策略持仓市值）。跳空高开后实际成交价 > 审批价，即使现金充足，
            # 也可能突破策略级敞口上限——不加该条件则 exposure_cap 被绕过。
            strategy_remaining = (
                strategy_capital_limit - (strategy_position_value or Decimal("0"))
                if strategy_capital_limit is not None else None
            )
            if cost > account.cash or (
                strategy_remaining is not None and cost > strategy_remaining
            ):
                # R2：二次审批透传策略敞口上限——跳空高开后实际成本 > 审批金额，
                # 若只按现金重批会绕过策略级敞口上限（capital_ratio × 初始资金），
                # 缩量/拒单归因也随之失真。strategy_capital_limit 为 None（不启用
                # 策略敞口）时行为与原来一致。
                pos_value = (
                    (strategy_position_value or Decimal("0"))
                    if strategy_capital_limit is not None
                    else (position.market_value if position else Decimal("0"))
                )
                approved, qty = account.approve_order(
                    order.quantity, trade.price,
                    pos_value,
                    strategy_capital_limit_override=strategy_capital_limit,
                    lot_size=buy_lot,
                )
                if not approved or qty < buy_lot:
                    self._rec_gate(
                        "insufficient_funds", "reject", order, "capital_gate",
                        requested=order.quantity, final=0,
                        param_name="cash", actual_value=float(account.cash),
                        message="跳空高开资金不足：成交价 %s，需 %s，可用 %s"
                                % (fmt_price(trade.price), fmt_money(cost), fmt_money(account.cash)),
                    )
                    return None
                if qty < order.quantity:
                    self._rec_gate(
                        "order_shrunk", "shrink", order, "capital_gate",
                        requested=order.quantity, final=qty,
                        param_name="cash", actual_value=float(account.cash),
                        message="跳空高开缩量：%d → %d @ %s"
                                % (order.quantity, qty, fmt_price(trade.price)),
                    )
                    order.quantity = qty
                    trade = self._place(order, price_type)
                    if not trade:
                        return None

        if apply:
            # 费用感知最终兜底：approve_order 未预留佣金，现金被卡满 + 取整尾款
            # < 手续费时仍会透支（大额动态仓位下可见负现金）。缩到
            # 费用可覆盖的最大整手倍数；不足一手拒单。
            if order.trade_type == TradeType.BUY:
                fee_lot = self._lot(order.stock_code)
                # P2-1：同口径含过户费（account.apply_trade 会扣 transfer_fee）
                cost = (trade.amount + trade.commission + trade.stamp_duty
                        + trade.transfer_fee)
                if cost > account.cash:
                    fit_qty = self._fit_buy_qty_to_cash(
                        trade.price, account.cash, order.quantity, fee_lot
                    )
                    if fit_qty < fee_lot:
                        self._rec_gate(
                            "insufficient_funds", "reject", order, "capital_gate",
                            requested=order.quantity, final=0,
                            param_name="cash", actual_value=float(account.cash),
                            message="买入成本（含佣金）超可用现金：需 %s，可用 %s"
                                    % (fmt_money(cost), fmt_money(account.cash)),
                        )
                        return None
                    if fit_qty < order.quantity:
                        self._rec_gate(
                            "order_shrunk", "shrink", order, "capital_gate",
                            requested=order.quantity, final=fit_qty,
                            param_name="cash", actual_value=float(account.cash),
                            message="买入佣金超出尾款，缩量 %d → %d @ %s"
                                    % (order.quantity, fit_qty, fmt_price(trade.price)),
                        )
                        order.quantity = fit_qty
                        trade = self._place(order, price_type)
                        if not trade:
                            return None
                        cost = (trade.amount + trade.commission + trade.stamp_duty
                                + trade.transfer_fee)
            # 统一用 apply_trade 更新账户和持仓。顺序固定为「先持仓、后现金」：
            # 持仓返回**实际扣减量**（卖出可能少于成交数量），现金按该量缩放后的
            # 成交额入账，避免持仓不足时现金凭空增加（P0-1）。
            applied = trade.quantity
            if position is not None:
                applied = position.apply_trade(trade)
                if applied != trade.quantity:
                    trade = trade.scaled_to(applied)
            account.apply_trade(trade)

        return trade

    def reduce_by_ratio(self, position: Position, ratio: Decimal) -> Optional[OrderEvent]:
        if position.quantity == 0:
            return None
        # 按持仓手数取整（股票 100 股 / 可转债 10 张）；不足一手不产生 REDUCE
        lot = position.lot_size
        qty = int(position.quantity * ratio / lot) * lot
        if qty < lot:
            return None
        return OrderEvent(
            strategy_id=0,
            portfolio_id=0,
            stock_code=position.stock_code,
            trade_type=TradeType.SELL,
            signal_type=SignalType.REDUCE,
            quantity=qty,
            price=None,
            bar_time=None,
        )

class ShadowDispatcher(OrderDispatcher):
    """B5 影子模式：真实行情/心跳走内层 dispatcher，成交按订单价本地模拟。

    - 不向真实柜台发任何委托/撤单：place_order 本地撮合，cancel_order 直接成功，
      query_positions 恒空（避免把真实持仓混入影子账本）；
    - 行情/心跳/窗口探测全部委托给内层真实 dispatcher，保证信号与实盘同源；
    - 成本沿用 SimulatedDispatcher 同口径费率（影子只用于演练，不与真实费率对账）。
    """

    supports_remark = True

    def __init__(self, inner=None):
        super().__init__()
        self._inner = inner
        self.last_cancel_result = None

    def __getattr__(self, name):
        inner = self.__dict__.get("_inner")
        if inner is not None:
            return getattr(inner, name)
        raise AttributeError(name)

    def heartbeat(self) -> bool:
        if self._inner is None:
            return True
        return bool(self._inner.heartbeat())

    def query_positions(self) -> list:
        return []

    def cancel_order(self, order_ref: str, stock_code: str = "") -> bool:
        self.last_cancel_result = True
        return True

    def order_id(self, order: OrderEvent) -> str:
        return "shadow-%s-%s-%s" % (
            order.stock_code, order.trade_type.value, order.quantity)

    def place_order(self, order: OrderEvent,
                    price_type: Optional[str] = None) -> Optional[TradeEvent]:
        """本地撮合：按订单价成交，不触碰内层真实通道。"""
        price = getattr(order, "price", None)
        if not price or price <= 0:
            return None
        fill_price = Decimal(str(price))
        amount = to_cent(fill_price * order.quantity)
        is_sell = order.trade_type.value == "SELL"
        commission = to_cent(max(Decimal("5"), amount * Decimal("0.00025")))
        stamp_duty = (
            to_cent(amount * stamp_duty_rate_on(order.bar_time, Decimal("0.0005")))
            if is_sell else Decimal("0")
        )
        transfer_fee = to_cent(amount * Decimal("0.00001"))
        return TradeEvent(
            strategy_id=order.strategy_id,
            portfolio_id=order.portfolio_id,
            stock_code=order.stock_code,
            trade_type=order.trade_type,
            price=fill_price,
            quantity=order.quantity,
            amount=amount,
            commission=commission,
            stamp_duty=stamp_duty,
            transfer_fee=transfer_fee,
            ref_price=fill_price,
            trade_time=order.bar_time,
            signal_type=order.signal_type,
            signal_name=order.signal_name,
        )
