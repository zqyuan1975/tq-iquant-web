from dataclasses import dataclass, field, replace
from datetime import datetime, date
from decimal import Decimal
from typing import Dict, Optional

from tq_iquant_shared.constants import SignalType, TradeType


@dataclass
class BarEvent:
    stocks: Dict[str, Dict[str, object]] = field(default_factory=dict)
    bar_time: Optional[datetime] = None
    # C6：驱动 bar 所属周期（"1m"/"5m"/"1d"...）。None=未标注（回测/旧调用，处理全部策略）。
    period: Optional[str] = None
    # BarPoller 本轮该 bar 各 code 拉到的原始 bar dict 列表（count 窗口，含 forming 最新一根），
    # 透传给注入复用——消除 1m 双拉：BarPoller 已拉判完成，注入并入预热缓存直接复用不再重拉。
    # None=非 BarPoller 路径（回测/手动构造），注入走 _get_bars_with_increment 增量拉。
    bars_by_code: Optional[Dict[str, list]] = None
    # 14:51 提前收盘价轮次标记：True = 该 1d bar 由 advance_close 轮次驱动，
    # 其信号当日提交（尾盘成交），不再受 risk_timing=next_day 的次日延迟约束。
    # 回测/收盘落定后的日线轮次（1d/1w/1mon）/14:30 日终均为 False，行为不变。
    advance_close: bool = False
    # 收盘落定轮次标记：True = 该日线级别 bar 由「周期收盘价落定后」（15:05）轮次驱动。
    # 此时即便是 risk_timing=immediate 的策略也必须 defer 到次一交易日首 bar 提交——
    # 收盘后报单报不进交易所，只会成为待报/废单，与回测「次日开盘成交」也不符。
    post_close: bool = False
    # 委托价覆盖（仅 B「14:50 提前收盘价」轮次）：code → 执行价（14:52 起始 1m bar 的
    # 开盘价，14:51 兜底）。只影响 OrderEvent.price（委托价）；数量/资金/仓位计算仍用
    # stocks[code]["close"]；持仓成本由成交回填/券商快照决定，与本字段无关。
    exec_prices: Optional[Dict[str, float]] = None
    # 基线 bar 标记：True = BarPoller 首次建立基线/离线恢复时交付的那根完成 bar。
    # 语义：不跑公式信号评估（防重放历史 bar），但允许放行已决定好的 deferred 单
    # （首根完成 bar 不必被基线白白吞掉）。默认 False = 正常触发 bar。
    baseline: bool = False
    # 日线风控两段式裁定标记（2026-11-25）：'preliminary' = 15:05 预判（只留档、
    # 不生成可执行单）；'final' = 16:00 终审（判定可落库，次日竞价按它放行）。
    # None = 普通轮次（分钟策略 / 回测 / 未启用两段式），行为逐字不变。
    risk_judgement: Optional[str] = None
    # 外部信号单注入标记（2026-11-30）：True = 该 bar 由通达信条件预警/手动导入
    # 合成，stocks 里只有一只股票且 close=信号价。护栏：只驱动信号，不跑
    # 止损/止盈/移动止损（避免陈旧/偏离的信号价当天误触风控），风控由下一根
    # 真实行情 bar 照常评估。
    external_signal: bool = False
    # 可证陈旧价（2026-12-25）：code → 该 bar 的「平价且成交量不前进」已持续秒数。
    # 只有数据源能**证明**陈旧（快照合成器标注 ``flat`` + ``stale_seconds``）才会
    # 出现在此字典；风控据此跳过该票判定，绝不把冻结价当有效价（详见
    # ``snapshot_bars.SnapshotBarSynthesizer``）。None = 无任何可证陈旧标记（旧路径
    # /回测/非合成源），行为与接线前逐字一致。
    stale_prices: Optional[Dict[str, float]] = None


@dataclass
class SignalEvent:
    strategy_id: int
    stock_code: str
    signal_name: str
    signal_type: SignalType
    bar_time: datetime
    # E3 空头减仓档：本单专用减仓比例（None=沿用策略 reduce_position_ratio）。
    # 仅 Portfolio 内部生成的 gate_bear_reduce 信号会填，公式/风控信号保持 None。
    reduce_ratio: Optional[Decimal] = None


@dataclass
class RiskEvent:
    strategy_id: Optional[int] = None
    rule: str = ""
    stock_code: Optional[str] = None
    bar_time: Optional[datetime] = None


@dataclass
class OrderEvent:
    strategy_id: int
    portfolio_id: int
    stock_code: str
    trade_type: TradeType
    signal_type: SignalType
    quantity: int
    price: Optional[Decimal] = None
    bar_time: Optional[datetime] = None
    # 触发该订单的信号名（公式变量名如 open_sig，风控如 stop_loss/take_profit/trailing_stop）
    signal_name: str = ""
    # 信号所属 bar 的日期（仅日线级 1d/1w/1mon 信号设置）。
    #   None = 分钟级信号，下一 bar open 立即成交（现有行为）。
    #   非 None = 日线级信号，须在 t.date() > signal_bar_date 的下一交易日 bar open 成交，
    #   防止当日 00:00 日线 bar 的信号在当日 09:30 分钟 bar 成交（未来函数）。
    signal_bar_date: Optional[date] = None
    period: Optional[str] = None
    # 在途单寿命起点（2026-11-16）：订单首次未能成交的交易日。回测引擎用它按
    # 交易日累计「已顺延天数」，超过 pending_order_max_days 作废（防停牌/连板
    # 无限顺延后凭空补做）。随增量 checkpoint 序列化，跨段续跑仍受同一上限约束。
    pending_since: Optional[date] = None
    # 容量切片顺延交易日数（层 1）：sqrt 容量模型下，参与率不足导致整单/残量
    # 回队时按**交易日** +1（同日多根 bar 不重复计数），达到
    # capacity_slice_ttl_bars 即作废。与 pending_since 的 20 日上限独立，
    # 专门限制「流动性不足」造成的长期挂单。
    capacity_carry_bars: int = 0
    # 最近一次计入 capacity_carry_bars 的交易日（避免日内多 bar 重复消耗天数；
    # None=旧在途单/未顺延过，首日按 1 个交易日计）。
    capacity_carry_last_date: Optional[date] = None
    # 信号目标股数（2026-11-19 达成率埋点）：订单首次进入提交链时的数量，此后
    # 不再被任何闸门/切片修改。实盘落 live_orders.orig_quantity，用于逐笔
    # 「目标股数 / 累计成交股数」复现误差对照；0 = 未采集（回测/旧路径）。
    target_quantity: int = 0
    # 每日参与率模型（2026-12-23，默认关闭）：残量跨日累积状态。
    #   participation_days_used = 已消耗的「可交易日」数（停牌/无分钟数据日不消耗）；
    #   participation_first_day = 该信号链首个交易日（统计「平均成交天数」用）；
    #   participation_origin_qty = 信号原始目标股数（残量事件里 requested 用）。
    # 三者恒为 0/None 时表示该单从未进入参与率链路（关闭时逐位等于旧行为）。
    participation_days_used: int = 0
    participation_first_day: Optional[date] = None
    participation_origin_qty: int = 0


@dataclass
class TradeEvent:
    strategy_id: int
    portfolio_id: int
    stock_code: str
    trade_type: TradeType
    price: Decimal
    quantity: int
    amount: Decimal
    commission: Decimal
    stamp_duty: Decimal
    trade_time: datetime
    signal_type: Optional[SignalType] = None
    # 触发该成交的信号名，由 OrderEvent 透传（供交易明细定位来源）
    signal_name: str = ""
    # 过户费（双向，2026-11-11）：回测由 SimulatedDispatcher 按组合
    # transfer_fee_rate 计算；实盘柜台已并入真实费用，缺省 0。
    transfer_fee: Decimal = Decimal("0")
    # 滑点前参考价（回测成交：应用 1±滑点 之前的开盘价；买卖同源）。
    # 非回测撮合路径无此概念，保持 None；scaled_to 按 replace 自动保留。
    ref_price: Optional[Decimal] = None

    def scaled_to(self, quantity: int) -> "TradeEvent":
        """按**实际入账数量**重算金额与费用，供现金入账与持仓扣减同口径（P0-1）。

        卖出成交可能大于虚拟持仓（继承仓重启重放只有 SELL、人工先减仓后若在途
        卖单成交、缺虚拟仓卖出）。``Position.apply_trade`` 会把数量夹到实际扣减量
        并返回该量；调用方随后必须用本方法把 amount/各项费用等比缩到该量再交给
        ``Account.apply_trade``——否则按原始成交额全额入账会让虚拟现金凭空增加
        （净值/回撤分母被污染，且重启重放与在线不一致）。

        quantity 与自身相同 → 返回自身（不产生新对象，保回测零开销）。
        """
        if quantity == self.quantity:
            return self
        qty = max(0, int(quantity))
        if qty == 0:
            return replace(
                self, quantity=0, amount=Decimal("0"),
                commission=Decimal("0"), stamp_duty=Decimal("0"),
                transfer_fee=Decimal("0"),
            )
        ratio = Decimal(qty) / Decimal(self.quantity)

        def _scale(value) -> Decimal:
            return ((value or Decimal("0")) * ratio).quantize(Decimal("0.01"))

        def _cent(value) -> Decimal:
            """金额按实际数量重算后到分（不再乘比例，与成交端同精度）。"""
            return (value or Decimal("0")).quantize(Decimal("0.01"))

        return replace(
            self,
            quantity=qty,
            # 金额同样到分：与成交生成端 / 交易明细 Numeric(15,2) 同精度，
            # 缩量后的现金入账才不会重新引入舍入残差（2026-12-14）。
            amount=_cent(self.price * qty),
            commission=_scale(self.commission),
            stamp_duty=_scale(self.stamp_duty),
            transfer_fee=_scale(self.transfer_fee),
        )
