"""参与率模型 v2 分层：新增 bar 级分摊比例（2026-12-23）

背景（v1 口径问题）：v1 把同一个 ``daily_participation_ratio`` 乘了两次——
「单 bar 上限 = ratio × 该 bar 量」与「当日上限 = ratio × 前 5 日均量」叠加，
5m 粒度下单日实际只能成交全天量的约 0.21%，与「日级参与率 10%」的语义不符。

v2 起：日级参与率是唯一约束；单根 bar 上限改为「当日剩余额度在剩余 bar 上
均摊」与「``participation_bar_share`` × 当日额度」取大，再与剩余额度/剩余股数
取小。本列即该比例（默认 0.1000 = 单 bar 约吃 1% 当日量）。

- 默认值 0.1000，存量行全部取默认，不修改任何行；``daily_participation_enabled``
  仍为 0（默认关闭），关闭时撮合逐位等于旧行为。
- 新增列（portfolio_strategies）：``participation_bar_share`` Numeric(5,4)

Revision ID: r7b8c9d0e1f2
Revises: p4a5r6t7i8c9
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "r7b8c9d0e1f2"
down_revision = "p4a5r6t7i8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.add_column(sa.Column(
            "participation_bar_share", sa.Numeric(5, 4),
            server_default="0.1000", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.drop_column("participation_bar_share")
