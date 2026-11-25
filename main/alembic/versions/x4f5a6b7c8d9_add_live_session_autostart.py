"""实盘会话「随系统一起启动」开关。

Revision ID: x4f5a6b7c8d9
Revises: w3e4f5a6b7c8
Create Date: 2026-11-25

背景：进程重启后原 running 会话会被置 stopped（recover_stale_running_live_sessions），
只能人工到实盘栏目重新启动；次日集合竞价 deferred 单依赖会话在 09:15 前已运行。
新增 live_sessions.autostart（默认 0=保持现状），勾选的会话由后端启动后自动拉起。
"""
from alembic import op
import sqlalchemy as sa


revision = "x4f5a6b7c8d9"
down_revision = "w3e4f5a6b7c8"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("live_sessions") as batch:
        batch.add_column(sa.Column(
            "autostart", sa.Boolean(), nullable=False, server_default="0"))


def downgrade():
    with op.batch_alter_table("live_sessions") as batch:
        batch.drop_column("autostart")
