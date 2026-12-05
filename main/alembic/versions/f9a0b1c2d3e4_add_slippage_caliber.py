"""组合级自适应滑点分母口径 slippage_caliber

NULL/未配置 = same_day_bar（改动前逐字行为：成交当根 bar 全天量，日线含当日，
参与率分母偏大、冲击偏低）；prev5d_avg = 成交日之前 5 个交易日日均量
（严格不含当日、无前视，与实盘/流动性新口径同口径）。

Revision ID: f9a0b1c2d3e4
Revises: e7f8a9b1c2d3
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = "f9a0b1c2d3e4"
down_revision = "e7f8a9b1c2d3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "portfolio_strategies",
        sa.Column("slippage_caliber", sa.String(length=16), nullable=True),
    )


def downgrade():
    op.drop_column("portfolio_strategies", "slippage_caliber")
