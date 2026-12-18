"""组合级多股票池关联表 portfolio_pools

Revision ID: p3q4r5s6t7u8
Revises: e8f9a0b1c2d3
Create Date: 2026-12-17

一个组合可绑定多个股票池并混合成单一交易域。存量组合不写本表（空表），
``portfolio_strategies.stock_pool_id`` 仍是唯一主池，行为逐字不变。

SQLite 不支持 CREATE TABLE 后再 ADD CONSTRAINT，唯一键在 create_table 内联声明。
"""
from alembic import op
import sqlalchemy as sa


revision = "p3q4r5s6t7u8"
down_revision = "e8f9a0b1c2d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolio_pools",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "portfolio_id", sa.Integer(),
            sa.ForeignKey("portfolio_strategies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "pool_id", sa.Integer(),
            sa.ForeignKey("stock_pools.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.UniqueConstraint("portfolio_id", "pool_id", name="uq_portfolio_pools_key"),
    )
    op.create_index("ix_portfolio_pools_portfolio_id", "portfolio_pools", ["portfolio_id"])
    op.create_index(
        "ix_portfolio_pools_order", "portfolio_pools", ["portfolio_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_portfolio_pools_order", table_name="portfolio_pools")
    op.drop_index("ix_portfolio_pools_portfolio_id", table_name="portfolio_pools")
    op.drop_table("portfolio_pools")
