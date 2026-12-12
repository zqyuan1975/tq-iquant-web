"""加宽 backtest_trades.trade_type（容纳 SPLIT 送转零成本批次）

Revision ID: e8f9a0b1c2d3
Revises: d4e5f6a7b8c9
Create Date: 2026-12-12

送转/转增所得股票改为按「零成本成交批次」写入成交明细（trade_type=SPLIT），
原 String(4) 装不下 5 个字符。SQLite 不支持直接 ALTER 列类型，用 batch 模式重建表。
"""
from alembic import op
import sqlalchemy as sa


revision = "e8f9a0b1c2d3"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("backtest_trades", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_type",
            existing_type=sa.String(4),
            type_=sa.String(8),
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("backtest_trades", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_type",
            existing_type=sa.String(8),
            type_=sa.String(4),
            existing_nullable=False,
        )
