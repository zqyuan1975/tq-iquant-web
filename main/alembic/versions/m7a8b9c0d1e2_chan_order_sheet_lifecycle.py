"""chan_order_sheet 订单生命周期列（submitted_at / requote_attempts）。

Revision ID: m7a8b9c0d1e2
Revises: k5f6a7b8c9d0
Create Date: 2026-11-27
"""
from alembic import op
import sqlalchemy as sa

revision = "m7a8b9c0d1e2"
down_revision = "k5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("chan_order_sheet") as batch:
        batch.add_column(sa.Column("submitted_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("requote_attempts", sa.Integer(),
                                   nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("chan_order_sheet") as batch:
        batch.drop_column("requote_attempts")
        batch.drop_column("submitted_at")
