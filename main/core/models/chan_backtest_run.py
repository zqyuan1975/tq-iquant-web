"""缠论 v1.2 独立回测运行记录（不写平台 backtest_records）。

backtest_records.portfolio_strategy_id 是非空外键，写入必须伪造组合策略行，
污染主链回测统计。本表独立存 run 元数据 + 参数快照 + detail JSON + 报告路径，
任何字段都不指向平台主链表。
"""
from sqlalchemy import Column, Integer, String, Date, DateTime, Text
from sqlalchemy.sql import func

from .base import Base


class ChanBacktestRun(Base):
    __tablename__ = "chan_backtest_run"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    status = Column(String(16), nullable=False, default="draft", index=True)
    error_message = Column(Text, nullable=True)

    params_snapshot = Column(Text, nullable=True)   # JSON：v1.2 参数 + 标的池 + 口径标记
    coverage_from = Column(Date, nullable=True)     # 数据覆盖起点（历史深度）
    mode = Column(String(16), nullable=True)        # full / restricted
    n_symbols = Column(Integer, nullable=True)

    detail_json = Column(Text, nullable=True)       # 平台 build_html_report 的 detail 契约
    report_path = Column(String(500), nullable=True)  # 落盘的单文件 HTML 路径
    report_html = Column(Text, nullable=True)       # HTML 本体（小报告内联，便于 API 直接返回）

    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    completed_at = Column(DateTime, nullable=True)
