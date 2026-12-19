"""缠论复盘结果库（2026-12-19，阶段 1+2）。

背景：复盘报告原来是 vendored 目录下的按日期单文件 markdown，同一天重算会
覆盖旧结果；信号明细走磁盘 JSON 缓存，缓存 miss 要跑全市场子进程（394 只约
103 秒，历史日 200 秒以上）。本表把「算一次的结果」结构化落库：

* 三档口径 strict / loose / doc 的结果按指纹并存，不再互相覆盖；
* 读取先查库，命中即毫秒返回，不再重复跑子进程；
* 指纹含数据签名 + 配置 + 代码版本，任一变化自动失效，保留 PIT 语义。

隔离约束：照 ``chan_backtest_run`` / ``chan_order_sheet`` 的写法，**不挂任何
指向平台主链的外键**（本表内部的 chan_review_signal → chan_review_run 除外）。
不污染回测统计与实盘订单统计。
"""
from sqlalchemy import (
    Column, Integer, String, Date, DateTime, Float, Text,
    ForeignKey, UniqueConstraint, Index,
)
from sqlalchemy.sql import func

from .base import Base


class ChanReviewRun(Base):
    __tablename__ = "chan_review_run"
    __table_args__ = (
        UniqueConstraint(
            "trade_date", "entry_profile", "caliber_mode", "fingerprint",
            name="uq_chan_review_run_fingerprint",
        ),
        Index("ix_chan_review_run_date_profile", "trade_date", "entry_profile"),
    )

    id = Column(Integer, primary_key=True)
    trade_date = Column(Date, nullable=False)
    entry_profile = Column(String(16), nullable=False)
    caliber_mode = Column(String(24), nullable=False)
    review_mode = Column(String(16), nullable=False)  # realtime / replay
    fingerprint = Column(String(64), nullable=False)

    # 指纹构成留痕：便于排查「为什么这次没命中」
    profile_tag = Column(String(32), nullable=True)
    data_signature = Column(String(64), nullable=True)
    code_version = Column(String(32), nullable=True)
    config_snapshot = Column(Text, nullable=True)     # JSON

    # 结果本体
    report_markdown = Column(Text, nullable=True)
    context_json = Column(Text, nullable=True)
    pools_json = Column(Text, nullable=True)

    status = Column(String(16), nullable=False, default="ok")
    source = Column(String(16), nullable=False, default="rebuild")  # rebuild / backfill
    elapsed_ms = Column(Integer, nullable=True)
    stdout_tail = Column(Text, nullable=True)
    generated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class ChanReviewSignal(Base):
    """行级信号明细，供前端直接排序/分页，不再解析 markdown。"""

    __tablename__ = "chan_review_signal"
    __table_args__ = (
        UniqueConstraint("run_id", "code", name="uq_chan_review_signal_run_code"),
        Index("ix_chan_review_signal_run", "run_id"),
    )

    id = Column(Integer, primary_key=True)
    run_id = Column(
        Integer,
        ForeignKey("chan_review_run.id", ondelete="CASCADE"),
        nullable=False,
    )
    code = Column(String(20), nullable=False)
    name = Column(String(80), nullable=True)
    buy_type = Column(String(40), nullable=True)
    wyckoff_score = Column(Integer, nullable=True)
    ma_score = Column(Integer, nullable=True)
    ma_level = Column(String(20), nullable=True)
    atr_pct = Column(Float, nullable=True)
    entry_price = Column(Float, nullable=True)
    stop_price = Column(Float, nullable=True)
    target1 = Column(Float, nullable=True)
    r1 = Column(Float, nullable=True)
    target2 = Column(Float, nullable=True)
    r2 = Column(Float, nullable=True)
    raw_json = Column(Text, nullable=True)  # 完整 row，前端字段不丢
