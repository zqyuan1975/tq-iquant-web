"""指数增强（ETF 核心 + hybrid 卫星）组合配置与回测编排结果。

设计要点：
- 配置绑定一个既有的卫星 PortfolioStrategy（备选股池/公式/子策略/PIT 全沿用），
  核心腿由 ETF 代码 + 目标权重 + 再平衡规则定义，不新增引擎角色、不改实盘语义。
- 编排结果关联真实的卫星 BacktestRecord，冻结配置快照 + 日序列 + 指增指标，
  保证每次运行可复现、可对照（TE / IR / 主动收益 / 换手 / 权重漂移）。
"""
from sqlalchemy import (
    Boolean, Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text,
)
from sqlalchemy.sql import func

from .base import Base


class IndexEnhancementConfig(Base):
    __tablename__ = "index_enhancement_configs"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    # 卫星腿绑定的既有组合（其 stock_pool / strategies / benchmark 决定选股与成交）
    portfolio_strategy_id = Column(
        Integer, ForeignKey("portfolio_strategies.id", ondelete="RESTRICT"),
        nullable=False, index=True)
    # 核心 ETF（如 512500.SH 华夏中证500ETF），后复权含分红再投口径
    etf_code = Column(String(20), default="512500.SH",
                      server_default="512500.SH", nullable=False)
    # 主基准（价格指数，如 000905.SH）；全收益指数用于口径对照（停更日自动截断）
    benchmark_index = Column(String(20), default="000905.SH",
                             server_default="000905.SH", nullable=False)
    total_return_index = Column(String(20), nullable=True)
    # ETF 目标权重（0~1）；卫星 = 1 - core_weight
    core_weight = Column(Numeric(5, 4), default=0.8000,
                         server_default="0.8000", nullable=False)
    # 再平衡模式：threshold（偏离超阈值次日开盘调仓，默认）/ daily / weekly / buy_hold
    rebalance_mode = Column(String(16), default="threshold",
                            server_default="threshold", nullable=False)
    rebalance_threshold = Column(Numeric(5, 4), default=0.0200,
                                 server_default="0.0200", nullable=False)
    # 卫星腿退出口径（与回测/实盘四模式同枚举，默认 hybrid）
    satellite_exit_mode = Column(String(16), default="hybrid",
                                 server_default="hybrid", nullable=False)
    satellite_time_stop_bars = Column(Integer, default=20,
                                      server_default="20", nullable=True)
    # 卫星腿「指数绝对收益」回测 run 级覆盖参数（JSON，NULL/空 = 默认口径不漂移）。
    # 仅存白名单字段，由 normalize_satellite_params 校验；不覆盖 exit_mode /
    # time_stop_bars / pool_pit_enabled（由指增专属字段与 PIT 前提强制控制）。
    satellite_params_json = Column(Text, nullable=True)
    # 核心 ETF 交易成本（无印花税；ETF 流动性优于个股）
    etf_commission_rate = Column(Numeric(8, 6), default=0.000250,
                                 server_default="0.000250", nullable=False)
    etf_slippage = Column(Numeric(8, 6), default=0.000200,
                          server_default="0.000200", nullable=False)
    enabled = Column(Boolean, default=True, server_default="1", nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class IndexEnhancementRun(Base):
    __tablename__ = "index_enhancement_runs"

    id = Column(Integer, primary_key=True)
    config_id = Column(
        Integer, ForeignKey("index_enhancement_configs.id", ondelete="RESTRICT"),
        nullable=False, index=True)
    # 冻结的配置快照（JSON）：改配置不影响历史结果复现
    config_snapshot = Column(Text, nullable=False)
    # 卫星腿真实回测记录（唯一参数来源与成交明细下钻入口）
    satellite_record_id = Column(
        Integer, ForeignKey("backtest_records.id", ondelete="SET NULL"),
        nullable=True, index=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    status = Column(String(16), default="running", server_default="running",
                    nullable=False)
    error_message = Column(Text, nullable=True)
    # 指增评估指标与日序列（JSON）
    metrics_json = Column(Text, nullable=True)
    daily_series_json = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
