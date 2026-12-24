"""strategies 增 risk_eval_periods（风控评估周期集合，2026-12-25）

背景（A：风控评估周期与信号周期解耦）：``Portfolio.on_bar`` 此前用
``ctx.period == bar.period`` 决定是否评估风控，风控与信号被绑在同一周期——
日线策略只能在日线 bar 上评估止损/止盈/移动止损；实盘另有一个会话级三态
``live_sessions.intraday_mismatched_risk_enabled``（粒度写死 1m 且仅实盘）。

本迁移只加**一个可空列**：

- ``strategies.risk_eval_periods`` String(32) NULL：逗号分隔的周期串
  （如 ``1m,5m``）。**NULL = 跟随 ``period``**（等价改动前的行为）。

**存量行零改动**：纯 ADD COLUMN（不进 batch 模式、不重建表），一律 NULL，
不执行任何 UPDATE；旧代码回滚后仍可正常读写该表（列被忽略）。

回退方式：``alembic downgrade u2f3a4b5c6d7``（本迁移 downgrade 即 DROP
COLUMN），或手工 ``ALTER TABLE strategies DROP COLUMN risk_eval_periods``。
该列无索引、无约束、无默认值，drop 不影响其他列与存量行数值。

Revision ID: 078b0a3a1ff8
Revises: u2f3a4b5c6d7
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa

revision = "078b0a3a1ff8"
down_revision = "u2f3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 直接 ADD COLUMN：SQLite 加可空列只改 schema 元数据，不重写存量行。
    op.add_column(
        "strategies",
        sa.Column("risk_eval_periods", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("strategies", "risk_eval_periods")
