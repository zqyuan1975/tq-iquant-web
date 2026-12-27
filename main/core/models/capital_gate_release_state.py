"""D4 门控释放/召回状态持久化（默认关闭，未接入实盘调度）。

每个实盘会话 × 范围 × 出借人一行：序列化 ``ReleaseState``（含连续计数、
待释放额、召回截止与 shortfall），支持跨进程重启恢复；``last_observed_day``
保证日终推进同日幂等（防同日重复 ``observe``）。

唯一键 ``(live_session_id, scope, owner_type, owner_id)``：同日重复更新覆盖，
不因重启/多轮调度产生多行。
"""
from sqlalchemy import (
    Column, Date, DateTime, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.sql import func

from .base import Base


class CapitalGateReleaseState(Base):
    __tablename__ = "capital_gate_release_state"

    id = Column(Integer, primary_key=True)
    live_session_id = Column(Integer, nullable=False, index=True)
    scope = Column(String(32), nullable=False, default="L2",
                   server_default="L2")
    owner_type = Column(String(16), nullable=False)
    owner_id = Column(Integer, nullable=False)
    last_observed_day = Column(Date, nullable=True)
    state_json = Column(Text, nullable=True)
    version = Column(String(32), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("live_session_id", "scope", "owner_type", "owner_id",
                         name="uq_cgrs_session_scope_owner"),
        Index("ix_cgrs_session_scope_day",
              "live_session_id", "scope", "last_observed_day"),
    )
