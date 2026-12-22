"""对齐前后端默认参数（2026-12-22）

前端新建弹窗 2026-12-18 调整为 资金占比 100% / 最大持仓 20 / 单仓占比 5%
（20×5%=100% 自洽）、加仓阈值 -1（任何价都加）、组合最大持仓 20；
后端 Schema 与 ORM/server_default 仍停留在 0.6 / 5 / 0.1 / 0.05 / 10。
走界面恒传不会撞上兜底，但 API 直连省略字段时会得到不自洽的 0.6/5/0.1，
且单策略组合出现「下单定量只用 60% 净值、报表按 Σ 归一算 100%」错配。

本迁移仅改 server_default，**不修改任何存量行**，避免影响历史回测可复现性。

Revision ID: m1n2o3p4q5r6
Revises: k8l9m0n1p2q3
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "m1n2o3p4q5r6"
down_revision = "k8l9m0n1p2q3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.alter_column("capital_ratio", server_default="1.0000",
                              existing_type=sa.Numeric(5, 4), nullable=False)
        batch_op.alter_column("max_positions", server_default="20",
                              existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column("single_open_ratio", server_default="0.0500",
                              existing_type=sa.Numeric(5, 4), nullable=False)
        batch_op.alter_column("add_position_threshold", server_default="-1.0000",
                              existing_type=sa.Numeric(5, 4), nullable=False)
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column("max_holdings", server_default="20",
                              existing_type=sa.Integer(), nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.alter_column("add_position_threshold", server_default="0.0500",
                              existing_type=sa.Numeric(5, 4), nullable=False)
        batch_op.alter_column("single_open_ratio", server_default="0.1000",
                              existing_type=sa.Numeric(5, 4), nullable=False)
        batch_op.alter_column("max_positions", server_default="5",
                              existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column("capital_ratio", server_default="0.6000",
                              existing_type=sa.Numeric(5, 4), nullable=False)
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column("max_holdings", server_default="10",
                              existing_type=sa.Integer(), nullable=False)
