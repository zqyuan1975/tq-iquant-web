"""参与率模型 v3：bar 级物理上限 + 默认值下调（2026-12-23）

背景（记录 27 负收益取证）：v2 只约束「单 bar 吃当日剩余额度」，没有对**该 bar
自身成交量**设上限，实测单根 5m bar 吃掉了自身 4.8 倍成交量（隐含参与率 P50
15.37%、P99 96.86%），线性冲击 0.10×参与率 把买入均滑点推到 2.29%，年化 −2.4%。

v3 三处改动：
  1. 新增列 ``participation_bar_volume_factor``（Numeric(5,4)，默认 1.0000）：
     单切片 ≤ k × 该 bar 自身成交量，超出部分不在该 bar 成交、继续顺延；
     0 = 关闭该物理上限（退回 v2 行为）。
  2. ``participation_bar_share`` 默认 0.1000 → 0.0040（单切片参与率 ≈ 1.9%，
     冲击与日线口径同量级）。
  3. ``participation_max_days`` 默认 3 → 1（残量只顺延 1 个交易日）。

存量行一律不动（只改列默认值），``daily_participation_enabled`` 仍为 0（默认
关闭），关闭时撮合逐位等于旧行为。

Revision ID: s8c9d0e1f2a3
Revises: r7b8c9d0e1f2
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "s8c9d0e1f2a3"
down_revision = "r7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.add_column(sa.Column(
            "participation_bar_volume_factor", sa.Numeric(5, 4),
            server_default="1.0000", nullable=False))
        batch_op.alter_column(
            "participation_bar_share", existing_type=sa.Numeric(5, 4),
            server_default="0.0040", existing_nullable=False)
        batch_op.alter_column(
            "participation_max_days", existing_type=sa.Integer(),
            server_default="1", existing_nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("portfolio_strategies") as batch_op:
        batch_op.alter_column(
            "participation_max_days", existing_type=sa.Integer(),
            server_default="3", existing_nullable=False)
        batch_op.alter_column(
            "participation_bar_share", existing_type=sa.Numeric(5, 4),
            server_default="0.1000", existing_nullable=False)
        batch_op.drop_column("participation_bar_volume_factor")
