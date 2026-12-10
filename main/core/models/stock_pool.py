from sqlalchemy import Column, Integer, String, DateTime, Boolean, JSON, Date, ForeignKey
from sqlalchemy.sql import func

from .base import Base


class StockPool(Base):
    __tablename__ = "stock_pools"

    id = Column(Integer, primary_key=True)
    code = Column(String(50), nullable=False, unique=True)  # 通达信板块 Code（如 TQCS），同步成分股的依据；unique 防重复同步（审计 #19）
    name = Column(String(100), nullable=False)
    synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    # NULL = 旧通达信用户板块（逐字保持原行为）；'tq_index' = 指数成分股池
    source = Column(String(20), nullable=True)
    index_code = Column(String(20), nullable=True)
    dynamic_membership = Column(Boolean, nullable=False, server_default="0")


class StockPoolSnapshot(Base):
    """指数池每次同步的成分快照（PIT 审计基线；不参与策略引用）。"""
    __tablename__ = "stock_pool_snapshots"

    id = Column(Integer, primary_key=True)
    pool_id = Column(Integer, ForeignKey("stock_pools.id", ondelete="CASCADE"), nullable=False)
    snapshot_date = Column(Date, nullable=False)
    stock_codes = Column(JSON, nullable=False)
    fetched_at = Column(DateTime, server_default=func.now())
