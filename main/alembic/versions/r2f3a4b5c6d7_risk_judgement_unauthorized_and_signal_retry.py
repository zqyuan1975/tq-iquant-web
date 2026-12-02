"""风控裁定未授权标记 + 信号补推重试计数。

Revision ID: r2f3a4b5c6d7
Revises: q1e2f3a4b5c6
Create Date: 2026-12-02

1. ``live_daily_risk_judgements.unauthorized``：触发卖出但被卖出口径收窄为 0
   （platform_only + 未授权 + 平台自购仓 0）时置 1，终审表据此标「未授权代卖·
   仅记录」，与决策事件 gate=sell_scope / 页面标记一致。
2. ``live_signals.alert_retry_count``：15:05 保护窗暂缓信号在 15:10 后补推失败
   的次数，上限 2 次且限当日，避免一条日线信号因瞬时发送失败整天丢失。
"""
from alembic import op
import sqlalchemy as sa


revision = "r2f3a4b5c6d7"
down_revision = "q1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("live_daily_risk_judgements") as batch:
        batch.add_column(sa.Column(
            "unauthorized", sa.Boolean(), nullable=False, server_default="0"))
    with op.batch_alter_table("live_signals") as batch:
        batch.add_column(sa.Column(
            "alert_retry_count", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("live_signals") as batch:
        batch.drop_column("alert_retry_count")
    with op.batch_alter_table("live_daily_risk_judgements") as batch:
        batch.drop_column("unauthorized")
