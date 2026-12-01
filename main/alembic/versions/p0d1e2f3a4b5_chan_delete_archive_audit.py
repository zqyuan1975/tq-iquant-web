"""缠论线删除/隐藏归档：命令单隐藏列 + 审计台账。

Revision ID: p0d1e2f3a4b5
Revises: o9c0d1e2f3a4
Create Date: 2026-12-01

- ``chan_order_sheet`` 增加 ``hidden_at / hidden_by / hidden_reason``：
  已提交柜台或已成交的命令单**不允许真删**（审计链必须保留），只能隐藏归档，
  默认列表不显示、可切换查看；隐藏不改 ``status``，订单守护与持仓聚合不受影响。
- 新建 ``chan_audit_log``：删除/隐藏/恢复的追加式留痕，无主链外键。
"""
from alembic import op
import sqlalchemy as sa


revision = "p0d1e2f3a4b5"
down_revision = "o9c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("chan_order_sheet") as batch:
        batch.add_column(sa.Column("hidden_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("hidden_by", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("hidden_reason", sa.String(length=200), nullable=True))
        batch.create_index("ix_chan_order_sheet_hidden_at", ["hidden_at"])

    op.create_table(
        "chan_audit_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("action", sa.String(length=40), nullable=False),
        sa.Column("target_type", sa.String(length=40), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("target_label", sa.String(length=200), nullable=True),
        sa.Column("operator", sa.String(length=40), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
    )
    op.create_index("ix_chan_audit_log_action", "chan_audit_log", ["action"])
    op.create_index("ix_chan_audit_log_target_id", "chan_audit_log", ["target_id"])
    op.create_index("ix_chan_audit_log_created_at", "chan_audit_log", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_chan_audit_log_created_at", table_name="chan_audit_log")
    op.drop_index("ix_chan_audit_log_target_id", table_name="chan_audit_log")
    op.drop_index("ix_chan_audit_log_action", table_name="chan_audit_log")
    op.drop_table("chan_audit_log")
    with op.batch_alter_table("chan_order_sheet") as batch:
        batch.drop_index("ix_chan_order_sheet_hidden_at")
        batch.drop_column("hidden_reason")
        batch.drop_column("hidden_by")
        batch.drop_column("hidden_at")
