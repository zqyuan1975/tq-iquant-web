"""股票池成分变更检测（pool_change_v1）

stock_pools 加成分指纹/版本/最近变更时间；新增 pool_change_logs 变更历史表。
每次同步比较成分集合 digest，变了才升级版本并写一行 added/removed 明细；
无变化零写入。供实盘运行中热更新内存池、前端展示池版本与变更历史。

Revision ID: c3d4e5f6a7b8
Revises: b7c6d5e4f3a2
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import JSON

revision = "c3d4e5f6a7b8"
down_revision = "b7c6d5e4f3a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stock_pools", sa.Column(
        "member_digest", sa.String(length=64), nullable=True))
    op.add_column("stock_pools", sa.Column(
        "member_version", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("stock_pools", sa.Column(
        "last_change_at", sa.DateTime(), nullable=True))
    op.create_table(
        "pool_change_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pool_id", sa.Integer(),
                  sa.ForeignKey("stock_pools.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("changed_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=True),
        sa.Column("added", JSON(), nullable=False),
        sa.Column("removed", JSON(), nullable=False),
        sa.Column("count_before", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("count_after", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("source", sa.String(length=20), nullable=True),
    )
    op.create_index("ix_pool_change_logs_pool_id", "pool_change_logs", ["pool_id"])
    op.create_index("ix_pool_change_logs_changed", "pool_change_logs", ["changed_at"])


def downgrade() -> None:
    op.drop_index("ix_pool_change_logs_changed", table_name="pool_change_logs")
    op.drop_index("ix_pool_change_logs_pool_id", table_name="pool_change_logs")
    op.drop_table("pool_change_logs")
    op.drop_column("stock_pools", "last_change_at")
    op.drop_column("stock_pools", "member_version")
    op.drop_column("stock_pools", "member_digest")
