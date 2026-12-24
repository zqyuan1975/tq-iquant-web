from sqlalchemy import Boolean, Column, Float, Integer, String, ForeignKey, Numeric, DateTime
from sqlalchemy.sql import func, text

from .base import Base


class Strategy(Base):
    __tablename__ = "strategies"

    id = Column(Integer, primary_key=True)
    portfolio_id = Column(Integer, ForeignKey("portfolio_strategies.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    formula_id = Column(Integer, ForeignKey("formulas.id", ondelete="RESTRICT"), nullable=False, index=True)
    period = Column(String(5), nullable=False)
    # 风控评估周期集合（2026-12-25，A：风控与信号周期解耦）：逗号分隔的周期串
    # （如 "1m,5m"）。**NULL = 跟随 period**（= 改动前的行为：风控只在策略自身
    # 周期的 bar 上评估）。非空时风控改在这些周期的 bar 上评估，信号仍按 period
    # 计算；回测按这些周期补拉 K 线（1m 量约日线的 240 倍，仅在非空时扩容）。
    # 纯可空列（无默认值/无索引），存量行一律 NULL，回退即 drop column。
    risk_eval_periods = Column(String(32), nullable=True)
    # 信号推送频率（可等于或粗于 period）；NULL = 使用 period。
    signal_frequency = Column(String(10), nullable=True)
    # HH:MM；NULL = 按频率默认（1d=14:30，1w/1mon=09:00）。
    signal_at = Column(String(5), nullable=True)
    # 1-5，仅 1w 使用；NULL = 周一。
    signal_weekday = Column(Integer, nullable=True)
    # completed / current；NULL = 1w/1mon 用 completed，其余 current。
    signal_data_end = Column(String(10), nullable=True)
    role = Column(String(15), nullable=False)
    # 自引用：slave 指向同组合 master。ondelete=RESTRICT（审计 #18）——业务规则禁止
    # "slave 无 master"的孤儿行，delete_strategy 已有 app 层预检，DB 层 RESTRICT 兜底。
    master_strategy_id = Column(Integer, ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=True, index=True)
    # 策略级股票池（可空）：空=继承组合级 stock_pool_id；非空=本策略独立池。
    # 用于"不同股票池独立"模式：每个 slave/independent 可有自己的股票池，跨池不下单。
    stock_pool_id = Column(Integer, ForeignKey("stock_pools.id", ondelete="RESTRICT"), nullable=True, index=True)
    # 从策略卖出模式（仅 role="slave" 时有意义，其他角色忽略）：
    #   independent = slave 自身信号/风控触发卖出，不联动 master
    #   follow_master = master 卖出某股时 slave 强制同步卖出该股（若 slave 持有）
    slave_exit_mode = Column(String(15), nullable=False, default="independent", server_default="independent")
    # 默认值与前端新建弹窗对齐（2026-12-22）：1.0/20/0.05 自洽，加仓阈值 -1=任何价都加。
    capital_ratio = Column(Numeric(5, 4), default=1.0000, server_default="1.0000", nullable=False)
    max_positions = Column(Integer, default=20, server_default="20", nullable=False)
    single_open_ratio = Column(Numeric(5, 4), default=0.0500, server_default="0.0500", nullable=False)
    stop_loss_ratio = Column(Numeric(5, 4), default=0.0500, server_default="0.0500", nullable=False)
    take_profit_ratio = Column(Numeric(5, 4), default=0.1500, server_default="0.1500", nullable=False)
    trailing_stop_ratio = Column(Numeric(5, 4), default=0.0300, server_default="0.0300", nullable=False)
    add_position_threshold = Column(Numeric(5, 4), default=-1.0000, server_default="-1.0000", nullable=False)
    max_add_count = Column(Integer, default=2, server_default="2", nullable=False)
    add_position_ratio = Column(Numeric(5, 4), default=0.1000, server_default="0.1000", nullable=False)
    reduce_position_ratio = Column(Numeric(5, 4), default=0.3000, server_default="0.3000", nullable=False)
    # B4 OPEN 择优轮动（默认关）：满槽时强信号可轮出最弱持仓换入新信号股
    rotation_enabled = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    rotation_momentum_bars = Column(Integer, default=20, server_default="20", nullable=False)
    rotation_hysteresis = Column(Numeric(5, 4), default=0.0500, server_default="0.0500", nullable=False)
    # B5 市场状态闸（默认关）：基准周线趋势态(bull)时用 trend_* 覆盖参数，其余态用原参数
    regime_filter_enabled = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    trend_trailing_stop_ratio = Column(Numeric(5, 4), nullable=True)
    trend_max_positions = Column(Integer, nullable=True)
    # E3 策略级门控覆盖（2026-11-18，默认 inherit=跟随组合）：
    # inherit=跟随组合 market_gate_enabled / off=本策略不受门控 / on=组合未开也强制
    market_gate_mode = Column(String(10), default="inherit",
                              server_default="inherit", nullable=False)
    # #3 策略级敞口上限（默认关）：回测 BUY 审批加卡策略总持仓市值
    # ≤ capital_ratio × 组合初始资金（仅回测成交步生效；实盘不接）
    exposure_cap_enabled = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    # 实盘执行配置（批次1，全部向后兼容：默认关/保守默认）
    # 单笔最大买入金额（元）：BUY 审批时金额超此值→缩量到该金额能买的整手股数
    max_order_amount = Column(Float, nullable=True)
    # 单笔权益比例上限（0~1，None=不限）：单笔 ≤ 比例 × 策略资金（=capital_ratio ×
    # 动态净值，受 equity_cap 封顶），与 max_order_amount 取小；用于「随净值等比的
    # 单笔上限」（2026-12-05，此前仅 capital_quota 内部有该口径，表/接口/UI 均未接）
    max_order_pct_equity = Column(Float, nullable=True)
    # 不设持仓上限 + 动态等权（2026-12-23，默认关）：开启后跳过 max_positions /
    # trend_max_positions / 组合级 max_holdings 三道人名额闸，改为在**执行批次**里
    # 按「可用现金 ÷ 本批可执行 OPEN 数」动态等权定量。关闭时逐位等同改动前。
    unlimited_equal_weight_enabled = Column(
        Boolean, default=False, server_default=text("0"), nullable=False)
    # 单仓上限（占组合/策略资金比例，默认 10%）：只约束新买入；旧仓漂移只告警
    single_position_cap_pct = Column(
        Float, default=0.10, server_default="0.1", nullable=False)
    # 超单仓上限处置：**仅 alert 有效**（只告警、不削仓）。force_trim（强制削回上限）
    # 从未实现——引擎不读取本字段、不产生卖单；字段保留仅为兼容存量数据，前端已把
    # 该选项移除，API 侧对显式传 force_trim 只回一条提示（见 _strategy_config_warnings）。
    single_position_cap_enforcement = Column(
        String(16), default="alert", server_default="alert", nullable=False)
    # 等权单笔最小金额（元，默认 2000）：target 低于该值或不足一手 → 跳过并留痕
    equal_weight_min_position_amount = Column(
        Float, default=2000.0, server_default="2000.0", nullable=False)
    # 等权批次口径版本（审计用，冻结进 params_snapshot）
    equal_weight_batch_version = Column(
        String(32), default="eqw_v1", server_default="eqw_v1", nullable=False)
    # 撤单后有限追价重下：超时撤单成功且未超次数 → 剩余量按 tick 追价重下
    requote_enabled = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    requote_max_attempts = Column(Integer, default=2, server_default="2", nullable=False)
    # H4 追价挂单价源：tick=固定 ±1 tick（默认，原行为）/ adaptive=按最新价追、
    # 受 requote_max_slippage_ticks 限制（无行情回退 tick）
    requote_price_mode = Column(String(16), default="tick", server_default="tick", nullable=False)
    requote_max_slippage_ticks = Column(Integer, default=5, server_default="5", nullable=False)
    # 风控卖单追价（2026-11-25，仅 STOP_LOSS/TAKE_PROFIT/TRAILING_STOP 的 SELL）：
    # risk_chase_ticks = 相对触发价最多让出的跳数（**默认 0=关闭**，0 时不改委托价，
    # 与回测「信号 bar 收盘价、下一 bar 开盘成交」的成交价口径保持一致；>0 才让价，
    # 且不越过涨跌停内收 1 跳）；
    # risk_chase_max_attempts = 撤单后重下次数上限（**默认 0=不重下**，保持既有
    # 风控单「超时撤单后不追」的行为）。与 requote_enabled 解耦。
    risk_chase_ticks = Column(Integer, default=0, server_default="0", nullable=False)
    risk_chase_max_attempts = Column(Integer, default=0, server_default="0", nullable=False)
    # TDX 大额拆单（本批次仅落配置管线，拆单逻辑批次 2 实现）
    split_order_enabled = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    split_order_threshold = Column(Float, default=500000.0, server_default="500000.0", nullable=False)
    # H3 切片增强（None/0 = 沿用按阈值的默认推导）
    split_order_count = Column(Integer, nullable=True)          # 指定子单笔数
    split_order_min_qty = Column(Integer, nullable=True)        # 子单最小股数
    split_order_interval_seconds = Column(Float, nullable=True)  # 子单最小间隔（成交后额外等待）
    split_order_interval_jitter = Column(Boolean, default=False, server_default=text("0"), nullable=False)
    split_order_volume_pct = Column(Float, nullable=True)       # 单笔 ≤ 最近完成 bar 成交量 × 比例
    # 风控/信号执行时点：next_day=当日信号次日执行（回测对齐，默认）/ immediate=当日确认立即执行
    risk_timing = Column(String(15), default="next_day", server_default="next_day", nullable=False)
    # 14:50 提前收盘价反转处置档（规范 3.6，默认 hold）：
    #   hold = 只标记/告警，持仓按正常风控与策略管理（需显式选择）
    #   close_next_open = 反转标的次日首根 bar 按开盘价减出（默认）
    reversal_disposition = Column(String(20), default="close_next_open",
                                  server_default="close_next_open", nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
