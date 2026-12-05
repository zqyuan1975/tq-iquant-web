"""组合级回测流动性口径 liquidity_caliber

NULL/未配置 = same_day_bar（改动前逐字行为，成交当根 bar 量，含当日）；
prev5d_avg = 成交日之前 5 个交易日日均量（严格不含当日、无前视，与实盘同口径）。

Revision ID: e7f8a9b1c2d3
Revises: c5d6e7f8a9b1
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = "e7f8a9b1c2d3"
down_revision = "c5d6e7f8a9b1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "portfolio_strategies",
        sa.Column("liquidity_caliber", sa.String(length=16), nullable=True),
    )


def downgrade():
    op.drop_column("portfolio_strategies", "liquidity_caliber")
