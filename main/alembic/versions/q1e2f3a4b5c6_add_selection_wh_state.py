"""新增 selection_wh_state（选股历史状态日快照）。

Revision ID: q1e2f3a4b5c6
Revises: p0d1e2f3a4b5
Create Date: 2026-12-01

TQ 的 ST/退市/上市日/股东数/股本/行业只有「当前值」，要按历史决策日还原选股
状态，只能从首次刷新起按 ``as_of`` 累积。回放按 ``as_of <= 决策日`` 取最近
一期；早于首期没有状态，引擎标 ``state_known=False`` 并披露，不用今日值冒充。
"""
from alembic import op
import sqlalchemy as sa


revision = "q1e2f3a4b5c6"
down_revision = "p0d1e2f3a4b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "selection_wh_state",
        sa.Column("as_of", sa.Date(), primary_key=True),
        sa.Column("code", sa.String(20), primary_key=True),
        sa.Column("is_st", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("is_quit", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("j_start", sa.String(8), nullable=True),
        sa.Column("shareholders", sa.Numeric(20, 2), nullable=True),
        sa.Column("total_shares", sa.Numeric(20, 4), nullable=True),
        sa.Column("active_capital", sa.Numeric(20, 4), nullable=True),
        sa.Column("sector_code", sa.String(40), nullable=True),
        sa.Column("sector_name", sa.String(60), nullable=True),
        sa.Column("l1", sa.String(40), nullable=True),
        sa.Column("source", sa.String(40), nullable=False,
                  server_default="tq:stock_info"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_selection_wh_state_asof", "selection_wh_state", ["as_of"])


def downgrade() -> None:
    op.drop_index("ix_selection_wh_state_asof", table_name="selection_wh_state")
    op.drop_table("selection_wh_state")
