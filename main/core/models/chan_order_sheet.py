"""缠论 v1.2 命令单（业务层，独立于平台 LiveOrder）。

禁止复用 LiveOrder / LiveDecisionEvent：两者都有 live_session_id 外键，
写入会污染平台主链订单统计与绩效归因。本表无任何指向主链的外键。
"""
from sqlalchemy import Column, Integer, String, Date, DateTime, Text, Numeric
from sqlalchemy.sql import func

from .base import Base


class ChanOrderSheet(Base):
    __tablename__ = "chan_order_sheet"

    id = Column(Integer, primary_key=True)
    trade_date = Column(Date, nullable=False, index=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    code = Column(String(20), nullable=False)
    name = Column(String(80), nullable=True)
    source = Column(String(40), nullable=True)       # 选股池 / 持仓复核 / 回测

    signal_name = Column(String(40), nullable=False)  # CHAN_B1/B2/B2C/B3/SL/TP1/TP2/TAIL
    signal_type = Column(String(10), nullable=False)  # OPEN/ADD/REDUCE/CLOSE
    target_ratio = Column(Numeric(8, 4), nullable=True)
    stop_price = Column(Numeric(12, 3), nullable=True)
    tier = Column(String(10), nullable=True)          # ATR 档位 ①②③④

    risk_checks = Column(Text, nullable=True)         # JSON：频率/连亏/回撤/单笔风险逐项结论
    snapshot = Column(Text, nullable=True)            # JSON：威科夫/均线评分、缠论买点、大盘状态
    status = Column(String(16), nullable=False, default="draft", index=True)
    # draft → approved → submitted → filled；旁支 rejected/canceled/expired
    engine = Column(String(16), nullable=True)        # iquant/goldminer/tdx_tq/ths_ui

    order_ref = Column(String(80), nullable=True)
    broker_order_id = Column(String(80), nullable=True)
    filled_qty = Column(Integer, nullable=True)
    filled_price = Column(Numeric(12, 3), nullable=True)

    # 订单生命周期守护（2026-11-27）：submitted 起由 chan_order_worker 接管
    # （成交回填 / 超时撤单 / 追价重下），语义对齐主链状态机但独立薄实现。
    submitted_at = Column(DateTime, nullable=True)       # UTC；超时判定基准
    requote_attempts = Column(Integer, nullable=False, default=0)  # 追价重下次数

    operator = Column(String(40), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    note = Column(Text, nullable=True)

    # 隐藏/归档（2026-12-01）：已提交柜台或已成交的单**不允许真删**（审计链必须保留），
    # 只能打「隐藏」标记：默认列表不显示、可按开关查看，隐藏不动 status，
    # 订单守护/持仓聚合仍按 status 消费，语义只是「列表视图归档」。
    hidden_at = Column(DateTime, nullable=True, index=True)
    hidden_by = Column(String(40), nullable=True)
    hidden_reason = Column(String(200), nullable=True)

