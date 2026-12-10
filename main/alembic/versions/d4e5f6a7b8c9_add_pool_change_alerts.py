"""股票池成分变更定时探测待确认差异表（pool_change_detect）

daemon 只读探测 TQ 源头成分，与平台现成分 digest 比对，发现变化写一行
pending 告警（不自动改成分）；通达信池须用户点同步确认落地后才消解。

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import JSON

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pool_change_alerts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pool_id", sa.Integer(),
                  sa.ForeignKey("stock_pools.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("detected_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=True),
        sa.Column("added", JSON(), nullable=False),
        sa.Column("removed", JSON(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20),
                  server_default="pending", nullable=False),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_pool_change_alerts_pool_id", "pool_change_alerts", ["pool_id"])
    op.create_index("ix_pool_change_alerts_status", "pool_change_alerts", ["status"])


def downgrade() -> None:
    op.drop_index("ix_pool_change_alerts_status", table_name="pool_change_alerts")
    op.drop_index("ix_pool_change_alerts_pool_id", table_name="pool_change_alerts")
    op.drop_table("pool_change_alerts")
