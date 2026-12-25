"""外部信号单台账（通达信条件预警 / 手动粘贴导入）。

分两层：

1. ``live_external_signal_slots``（信号槽，聚合口径）
   槽键 = 会话 + 代码 + 交易日 + 方向 + 周期/公式。同一槽内的多次触发聚合成
   一行：首次/末次触发时间、累计触发次数、最新价、是否已注入、注入价、
   收盘复核结论（reconfirmed / disappeared / unverified）。
   执行语义：进入执行前（尚未注入/落单）以最新一条为准；一旦注入或落单，
   后续同槽信号只留档（superseded），绝不重下、绝不追价、绝不撤单。

2. ``live_external_signals``（每次触发的原始行）
   每次触发一行，保留原始行与关键字段（代码/名称/信号时间/价格/方向/处置
   状态/拒绝原因/关联委托），用于回答「哪一行被谁拒、为什么」。

两张表都只读观测：引擎写入、接口/前端只读，不参与任何交易或风控判定。
"""
from sqlalchemy import (
    Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, Numeric,
    String, UniqueConstraint, text,
)
from sqlalchemy.sql import func

from .base import Base

# 每次触发的处置状态（trigger 行）
STATUS_INJECTED = "injected"        # 本次触发实际进入交易链路
STATUS_SUPERSEDED = "superseded"    # 同槽已注入，本次只留档（不重下）
STATUS_ALERT_ONLY = "alert_only"    # 仅预警（1w/1mon dynamic），不下单
STATUS_DUPLICATE = "duplicate"      # 同一行重复读取（同槽同分钟），去重
STATUS_NO_STRATEGY = "no_strategy"  # 公式名未匹配会话内任何策略
STATUS_OUT_OF_SCOPE = "out_of_scope"  # 不在股票池且无持仓
STATUS_NO_POSITION = "no_position"  # 卖出类信号但无持仓（不得卖空）
STATUS_GATE_BLOCKED = "gate_blocked"  # 买入闸门拦截（满槽/已持仓等）
STATUS_PERIOD_IGNORED = "period_ignored"  # 1w/1mon period_close 非周期末，忽略
STATUS_INVALID = "invalid"          # 代码非法等行级不可用
# XB-2：公式名没有命中任何「来源=外部文件」的绑定（区别于 no_strategy=未配置公式）
STATUS_UNBOUND = "unbound"

# 信号槽状态
SLOT_PENDING = "pending"      # 有触发但尚未成功注入（闸门拦截/预警档）
SLOT_INJECTED = "injected"    # 已注入（后续同槽只留档）

# 收盘复核结论（信号槽）
STATUS_RECONFIRMED = "reconfirmed"  # 日线收盘后同公式条件仍成立
STATUS_DISAPPEARED = "disappeared"  # 收盘后条件不再成立（动态 K 线风险）
STATUS_UNVERIFIED = "unverified"    # 取不到数据/公式不可用，未裁定


class LiveExternalSignalSlot(Base):
    """信号槽：同会话+代码+交易日+方向+公式/周期的多次触发聚合。"""

    __tablename__ = "live_external_signal_slots"

    id = Column(Integer, primary_key=True)
    live_session_id = Column(
        Integer, ForeignKey("live_sessions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    code = Column(String(20), nullable=False)
    trade_date = Column(Date, nullable=False)
    # buy / sell
    direction = Column(String(10), nullable=False)
    # 槽归属策略（可空，与 portfolio_strategies.id 同类型）。第二步起写入侧带
    # 值（多策略共槽写 NULL），但**去重/槽锁仍按旧键**（见 __table_args__ 里
    # 新旧两个唯一索引并存的说明）；旧库存量为 NULL。
    strategy_id = Column(Integer, nullable=True)
    formula_name = Column(String(100), nullable=False)
    period = Column(String(10), nullable=False)
    # 首次/末次触发时间与累计触发次数（本次触发前尚未执行时以最新一条为准）
    first_time = Column(DateTime, nullable=False)
    last_time = Column(DateTime, nullable=False)
    trigger_count = Column(Integer, nullable=False, server_default="1")
    latest_price = Column(Numeric(12, 4), nullable=True)
    # pending / injected
    status = Column(String(20), nullable=False, server_default="pending")
    status_reason = Column(String(500), nullable=True)
    injected_at = Column(DateTime, nullable=True)
    injected_price = Column(Numeric(12, 4), nullable=True)
    superseded_count = Column(Integer, nullable=False, server_default="0")
    # 已注入后同槽新价与注入价偏离超过 max(3 跳, 1%) 只告警一次
    drift_alerted = Column(Boolean, nullable=False, server_default="0",
                           default=False)
    drift_last_price = Column(Numeric(12, 4), nullable=True)
    # 15:06 收盘复核（仅日线及以上）
    verify_status = Column(String(20), nullable=True)
    verify_reason = Column(String(500), nullable=True)
    verify_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("live_session_id", "code", "trade_date", "direction",
                         "formula_name", "period",
                         name="uq_less_slot"),
        # 分槽第 1 步（2026-12-25，只加结构不切换）：旧键 + COALESCE(strategy_id,'')
        # 的新唯一索引。它是旧键的**超集**（只能更宽松），配合旧约束保留不动 →
        # 判重/冲突行为与改动前逐字一致；第三步切读后才会真正按策略分槽。
        Index("uq_less_slot_strategy", "live_session_id", "code", "trade_date",
              "direction", "formula_name", "period",
              text("COALESCE(strategy_id, '')"), unique=True),
        Index("ix_less_session_date", "live_session_id", "trade_date"),
        Index("ix_less_session_status", "live_session_id", "status"),
    )


class LiveExternalSignal(Base):
    """每次触发的原始行与处置结果。"""

    __tablename__ = "live_external_signals"

    id = Column(Integer, primary_key=True)
    live_session_id = Column(
        Integer, ForeignKey("live_sessions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    slot_id = Column(Integer, nullable=True, index=True)
    # file=通达信文件轮询 / manual=工作台粘贴导入
    source = Column(String(10), nullable=False, server_default="file")
    raw_line = Column(String(1000), nullable=True)
    code = Column(String(20), nullable=False)
    name = Column(String(50), nullable=True)
    # 触发行的归属策略（可空；口径同信号槽，旧库存量为 NULL）
    strategy_id = Column(Integer, nullable=True)
    formula_name = Column(String(100), nullable=False)
    period = Column(String(10), nullable=True)
    signal_time = Column(DateTime, nullable=False)
    price = Column(Numeric(12, 4), nullable=True)
    direction = Column(String(10), nullable=False, server_default="unknown")
    status = Column(String(20), nullable=False)
    reason = Column(String(500), nullable=True)
    # 关联委托（逗号分隔的 live_orders.id）
    order_ids = Column(String(200), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("live_session_id", "code", "formula_name", "period",
                         "signal_time", "direction",
                         name="uq_les_trigger_row"),
        # 同上：旧键 + COALESCE(strategy_id,'') 的新唯一索引（超集，旧约束保留）
        Index("uq_les_trigger_row_strategy", "live_session_id", "code",
              "formula_name", "period", "signal_time", "direction",
              text("COALESCE(strategy_id, '')"), unique=True),
        Index("ix_les_session_time", "live_session_id", "signal_time"),
        Index("ix_les_session_status", "live_session_id", "status"),
    )
