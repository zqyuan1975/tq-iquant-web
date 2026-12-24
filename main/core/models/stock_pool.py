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
    # 成分变更检测（pool_change_v1）：每次同步比较成分排序后的 digest，
    # 变了才递增 member_version 并写一条 PoolChangeLog。无变化零写入。
    member_digest = Column(String(64), nullable=True)
    member_version = Column(Integer, nullable=False, server_default="0")
    last_change_at = Column(DateTime, nullable=True)
    # 名义成分数（2026-12-25）：指数池「完整的当前截面」应有几只。守卫据此
    # 拒绝被截断的源端截面（本次数 < 名义×95% 或比现有开放区间行数下降 >5%），
    # 不再把「25/166」这种半个截面当成一次大规模调出写库。NULL = 不判定（老库/
    # 通达信池）。由 index_pool_service / snapshot_pool_refresh 从元数据回填。
    member_count = Column(Integer, nullable=True)


class PoolChangeLog(Base):
    """股票池成分变更历史（pool_change_v1）。

    每次同步若成分集合发生变化，写一行 added/removed/stock_count_before/after；
    供前端展示「池版本/变更历史」，也是实盘热更新 digest 比对的可审计旁路。
    不参与任何交易计算，删除池时级联。
    """
    __tablename__ = "pool_change_logs"

    id = Column(Integer, primary_key=True)
    pool_id = Column(
        Integer, ForeignKey("stock_pools.id", ondelete="CASCADE"), nullable=False)
    changed_at = Column(DateTime, nullable=False, server_default=func.now())
    version = Column(Integer, nullable=False)
    digest = Column(String(64), nullable=True)
    added = Column(JSON, nullable=False)
    removed = Column(JSON, nullable=False)
    count_before = Column(Integer, nullable=False, default=0)
    count_after = Column(Integer, nullable=False, default=0)
    source = Column(String(20), nullable=True)


class PoolChangeAlert(Base):
    """定时探测发现的「源头成分已变、但平台尚未落地」待确认差异。

    pool_change_detect daemon 只读探测 TQ 源头，与平台现成分 digest 比对，
    发现变化时写一行 pending 告警（不自动改成分、不改 stock_pools.digest）；
    通达信池是用户主观调整，须由用户点「同步」确认落地后才消解。
    指数池是客观调样，探测后自动落地并消解。幂等：同池同 digest 只留一条。
    """
    __tablename__ = "pool_change_alerts"

    id = Column(Integer, primary_key=True)
    pool_id = Column(
        Integer, ForeignKey("stock_pools.id", ondelete="CASCADE"), nullable=False)
    detected_at = Column(DateTime, nullable=False, server_default=func.now())
    digest = Column(String(64), nullable=True)  # 探测到的源头成分指纹
    added = Column(JSON, nullable=False)
    removed = Column(JSON, nullable=False)
    source = Column(String(20), nullable=True)  # tdx_detect / index_detect / index_guard
    status = Column(String(20), nullable=False, server_default="pending")  # pending / resolved
    resolved_at = Column(DateTime, nullable=True)
    # 文字说明（2026-12-25）：截面守卫拒绝写入时写清「本次/名义/阈值」；老告警为 NULL
    note = Column(String(200), nullable=True)


class StockPoolSnapshot(Base):
    """指数池每次同步的成分快照（PIT 审计基线；不参与策略引用）。"""
    __tablename__ = "stock_pool_snapshots"

    id = Column(Integer, primary_key=True)
    pool_id = Column(Integer, ForeignKey("stock_pools.id", ondelete="CASCADE"), nullable=False)
    snapshot_date = Column(Date, nullable=False)
    stock_codes = Column(JSON, nullable=False)
    fetched_at = Column(DateTime, server_default=func.now())
