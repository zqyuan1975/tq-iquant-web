"""新增「每日参与率 + 跨日累积」成交模型参数（2026-12-23）

全部默认关闭（``daily_participation_enabled=0``），不修改任何存量行；关闭时
回测撮合与改动前逐位一致（引擎不创建 book、不读分钟文件、不新增决策事件）。

新增列（portfolio_strategies）：
- ``daily_participation_enabled``      显式开关（默认 0）
- ``daily_participation_ratio``        参与率（单 bar 与该 bar 量、当日累计与前
  5 日均量的同一比例，默认 0.1000）
- ``intraday_granularity``             日内成交粒度 5m（默认，读 .lc5）/ 1m（.lc1）
- ``participation_max_days``           残量最多顺延几个交易日（默认 3，0=不限）
- ``participation_min_slice_amount``   单笔切片最小金额（默认 20000 元）

Revision ID: p4a5r6t7i8c9
Revises: q4e5w6r7t8y9
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "p4a5r6t7i8c9"
down_revision = "q4e5w6r7t8y9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.add_column(sa.Column(
            "daily_participation_enabled", sa.Boolean(),
            server_default=sa.text("0"), nullable=False))
        batch_op.add_column(sa.Column(
            "daily_participation_ratio", sa.Numeric(5, 4),
            server_default="0.1000", nullable=False))
        batch_op.add_column(sa.Column(
            "intraday_granularity", sa.String(4),
            server_default="5m", nullable=False))
        batch_op.add_column(sa.Column(
            "participation_max_days", sa.Integer(),
            server_default="3", nullable=False))
        batch_op.add_column(sa.Column(
            "participation_min_slice_amount", sa.Numeric(15, 2),
            server_default="20000.00", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.drop_column("participation_min_slice_amount")
        batch_op.drop_column("participation_max_days")
        batch_op.drop_column("intraday_granularity")
        batch_op.drop_column("daily_participation_ratio")
        batch_op.drop_column("daily_participation_enabled")
