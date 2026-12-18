"""组合级「多股票池」关联表（2026-12-17）。

一个组合可绑定多个股票池，混合成单一交易域。保留
``portfolio_strategies.stock_pool_id`` 作主池（旧字段不动，存量行为逐字不变）；
本表存在行时 = 组合的完整池集合（含主池），并把 ``stock_pool_id`` 同步为集合里的
第一项，保证只读主池的旧代码仍拿到有效池。

PIT 口径：``PoolTimeline`` 本就按 code 合并区间（与池无关），多个池的成员区间
在 ``build_pool_timeline`` 里自然并集，无需新增任何 PIT 字段。
"""

from sqlalchemy import (
    Column, ForeignKey, Index, Integer, UniqueConstraint,
)

from .base import Base


class PortfolioPool(Base):
    """组合 ↔ 股票池 多对多（有序，第一项=主池）。"""

    __tablename__ = "portfolio_pools"

    id = Column(Integer, primary_key=True)
    portfolio_id = Column(
        Integer,
        ForeignKey("portfolio_strategies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    pool_id = Column(
        Integer,
        ForeignKey("stock_pools.id", ondelete="RESTRICT"),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("portfolio_id", "pool_id", name="uq_portfolio_pools_key"),
        Index("ix_portfolio_pools_order", "portfolio_id", "id"),
    )
