"""14:50 提前收盘价「影子对照」记录（2026-12-25）。

**只记录，零交易影响**：本表由 15:05 收盘复核结束后统一追加，读的是既有台账
（``advance_close_judgement`` / ``advance_close_order`` / ``advance_close_recheck``
事件 + ``live_orders``），不参与任何信号/风控/下单/账本计算，写失败只记 WARNING。

为什么需要它：14:50 提前收盘价在**回测里没有等价物**（回测口径恒为「信号 bar 收盘
定规模、下一根 bar 开盘（次日开盘）成交」），所以"提前轮到底比回测口径好还是差"只能
用实盘影子对照回答。本表即该功能**唯一的验证途径**。

一行 = 某交易日、某只 14:50 被判定过的标的：

- ``judge_price`` 14:50 判定价 + ``judge_price_source`` 取数来源；
- ``judge_price_stale`` / ``judge_price_age``（2026-12-25）：判定价是否可证陈旧
  （平价且成交量不前进）与该状态已持续秒数，用于事后区分真价与快照冻结价；
- ``exec_price`` 14:52 起始 1m bar 开盘价（实际委托价；两处开盘价都取不到时为 NULL，
  该 code 当日 fail-closed 不下单）；
- ``exec_filled_qty`` / ``exec_avg_price`` 实际成交股数与成交均价（无委托/未成交为 NULL）；
- ``final_close`` 当日最终收盘价、``reversed`` 收盘复核是否翻转（NULL=未知）、
  ``disposition`` 反转处置档（none / close_next_open / hold / dedupe_existing_sell）；
- ``next_open`` 次一交易日开盘价（次一交易日 15:05 之后回填，取不到留 NULL 不猜）；
- ``opportunity_cost`` 机会成本（元/股）：按方向折算的**不利偏差**，正=提前轮比
  「次日开盘成交」的回测口径更差，负=更好。口径见 ``docs/分钟级实盘与回测口径差异.md``。

幂等键 ``(live_session_id, trade_date, stock_code)``：同一交易日同一标的只有一行，
重跑只跳过，不覆盖。
"""
from sqlalchemy import (
    Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, Numeric,
    String, UniqueConstraint,
)
from sqlalchemy.sql import func

from .base import Base


class LiveAdvanceClosePair(Base):
    __tablename__ = "live_advance_close_pairs"
    __table_args__ = (
        UniqueConstraint(
            "live_session_id", "trade_date", "stock_code",
            name="uq_live_advance_close_pair",
        ),
        Index("ix_live_advance_close_pairs_sess_date",
              "live_session_id", "trade_date"),
        Index("ix_live_advance_close_pairs_stock", "stock_code"),
    )

    id = Column(Integer, primary_key=True)
    live_session_id = Column(
        Integer,
        ForeignKey("live_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    # 判定所属交易日（14:50 判定所在自然交易日 = 信号 bar 日期）。
    trade_date = Column(Date, nullable=False)
    stock_code = Column(String(20), nullable=False)
    strategy_id = Column(Integer, nullable=True)
    # 触发本次判定的信号名（LiveSignal.signal_name）与方向（BUY/SELL）。
    signal_name = Column(String(50), nullable=True)
    direction = Column(String(4), nullable=True)
    # 14:50 判定留档写入时刻（判定价实际取得时点，非 bar_time 零点）。
    judge_time = Column(DateTime, nullable=True)
    judge_price = Column(Numeric(12, 4), nullable=True)
    # store_1m / snapshot_synth / native_1m / unknown
    judge_price_source = Column(String(20), nullable=True)
    # 判定价是否「可证陈旧」（2026-12-25）：1 = 该 bar 平价且成交量不前进已超阈值
    # （快照源冻结）。超阈值的 code 当日**不落判定价**（另记 gate=judge_price_stale），
    # 故本表出现 1 仅表示"取到时已接近阈值"；NULL = 无可证证据（非合成源/旧数据）。
    judge_price_stale = Column(Boolean, nullable=True)
    # 判定价 bar 「平价且量不前进」已持续秒数（快照合成器标注；NULL=不可证）。
    # 与 judge_price_stale 一起用于事后区分真价与冻结价（回放/对照必须可判别）。
    judge_price_age = Column(Numeric(10, 3), nullable=True)
    # 14:52 起始 1m bar 开盘价（缺失=NULL，当日该 code 不下单）。
    exec_price = Column(Numeric(12, 4), nullable=True)
    exec_filled_qty = Column(Integer, nullable=True)
    exec_avg_price = Column(Numeric(12, 4), nullable=True)
    final_close = Column(Numeric(12, 4), nullable=True)
    # NULL = 复核重算不可用（未知），绝不当成「未反转」。
    reversed = Column(Boolean, nullable=True)
    disposition = Column(String(24), nullable=True)
    next_trade_date = Column(Date, nullable=True)
    next_open = Column(Numeric(12, 4), nullable=True)
    # 机会成本（元/股，方向折算的不利偏差：正=比回测次日开盘口径更差）。
    opportunity_cost = Column(Numeric(12, 6), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            "<LiveAdvanceClosePair %s %s %s judge=%s exec=%s>"
            % (self.live_session_id, self.trade_date, self.stock_code,
               self.judge_price, self.exec_price)
        )
