"""参与率模型默认残量顺延：1 → 2 个交易日（2026-12-23）

用户澄清语义：`participation_max_days` 是「信号产生后共成交几天」——
1 = 只在信号次日（第一个可交易日）成交，当日没做完的残量作废；
2 = 信号次日 + 再顺延一个交易日（本次默认值）；
0 = 不限（仍受在途单 20 个交易日上限兜底）。

只改列默认值，存量组合行一律不动；``daily_participation_enabled`` 仍为 0
（默认关闭），关闭时撮合逐位等于旧行为。

Revision ID: t9d0e1f2a3b4
Revises: s8c9d0e1f2a3
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "t9d0e1f2a3b4"
down_revision = "s8c9d0e1f2a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column(
            "participation_max_days", existing_type=sa.Integer(),
            server_default="2", existing_nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column(
            "participation_max_days", existing_type=sa.Integer(),
            server_default="1", existing_nullable=False)
