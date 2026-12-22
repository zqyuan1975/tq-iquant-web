"""对齐组合级风控默认值 + 反转处置 server_default（2026-12-22）

本轮核查发现三处默认值不一致：
1. 组合级成交量/流动性约束：前端新建弹窗已是「开启 / 0.05 / 分钟 0.04」，
   ORM 与请求 Schema 仍是 False / 0.10 / NULL，API 直连省略字段会得到
   「未开流动性闸」的组合（回测系统性高估可成交性）。
2. 自适应滑点：前端默认开，ORM/server_default 仍为 0。
3. ``strategies.reversal_disposition``：ORM 与迁移 d2e3f4a5b6c8 之后默认已是
   ``close_next_open``，但列 server_default 仍停留在 ``hold``（迁移只改了存量
   行、没改列默认），直连建策略省略该字段会落到 hold。

本迁移**只改 server_default**，不修改任何存量行、不改值，保证历史回测可复现。

Revision ID: n2o3p4q5r6s7
Revises: m1n2o3p4q5r6
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "n2o3p4q5r6s7"
down_revision = "m1n2o3p4q5r6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column("volume_limit_enabled", server_default="1",
                              existing_type=sa.Boolean(), nullable=False)
        batch_op.alter_column("volume_limit_ratio", server_default="0.05",
                              existing_type=sa.Numeric(4, 2), nullable=False)
        batch_op.alter_column("minute_volume_limit_ratio", server_default="0.0400",
                              existing_type=sa.Numeric(5, 4), nullable=True)
        batch_op.alter_column("adaptive_slippage_enabled", server_default="1",
                              existing_type=sa.Boolean(), nullable=False)
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.alter_column("reversal_disposition",
                              server_default="close_next_open",
                              existing_type=sa.String(20), nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.alter_column("reversal_disposition", server_default="hold",
                              existing_type=sa.String(20), nullable=False)
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column("adaptive_slippage_enabled", server_default="0",
                              existing_type=sa.Boolean(), nullable=False)
        batch_op.alter_column("minute_volume_limit_ratio", server_default=None,
                              existing_type=sa.Numeric(5, 4), nullable=True)
        batch_op.alter_column("volume_limit_ratio", server_default="0.10",
                              existing_type=sa.Numeric(4, 2), nullable=False)
        batch_op.alter_column("volume_limit_enabled", server_default="0",
                              existing_type=sa.Boolean(), nullable=False)
