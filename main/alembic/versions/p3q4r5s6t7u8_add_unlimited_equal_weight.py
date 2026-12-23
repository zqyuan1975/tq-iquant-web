"""新增「不设持仓上限 + 动态等权」策略配置（2026-12-23）

默认关闭（``unlimited_equal_weight_enabled=0``），不修改任何存量行，关闭时
回测/实盘行为与改动前逐位一致。

新增列：
- ``unlimited_equal_weight_enabled``  显式开关（绝不用 0/None 表达「不限」：
  0 在引擎是「名额 0 全拦」、在额度推导是零槽位；None 会被 quota 回退到
  ``max_holdings``）
- ``single_position_cap_pct``          单仓上限（默认 0.10）
- ``single_position_cap_enforcement``  alert（默认）/ force_trim
- ``equal_weight_min_position_amount`` 等权单笔最小金额（默认 2000 元）
- ``equal_weight_batch_version``       等权批次口径版本（审计用）

Revision ID: p3q4r5s6t7u8
Revises: n2o3p4q5r6s7
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "p3q4r5s6t7u8"
down_revision = "n2o3p4q5r6s7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.add_column(sa.Column(
            "unlimited_equal_weight_enabled", sa.Boolean(),
            server_default=sa.text("0"), nullable=False))
        batch_op.add_column(sa.Column(
            "single_position_cap_pct", sa.Float(),
            server_default="0.1", nullable=False))
        batch_op.add_column(sa.Column(
            "single_position_cap_enforcement", sa.String(16),
            server_default="alert", nullable=False))
        batch_op.add_column(sa.Column(
            "equal_weight_min_position_amount", sa.Float(),
            server_default="2000.0", nullable=False))
        batch_op.add_column(sa.Column(
            "equal_weight_batch_version", sa.String(32),
            server_default="eqw_v1", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("strategies") as batch_op:
        batch_op.drop_column("equal_weight_batch_version")
        batch_op.drop_column("equal_weight_min_position_amount")
        batch_op.drop_column("single_position_cap_enforcement")
        batch_op.drop_column("single_position_cap_pct")
        batch_op.drop_column("unlimited_equal_weight_enabled")
