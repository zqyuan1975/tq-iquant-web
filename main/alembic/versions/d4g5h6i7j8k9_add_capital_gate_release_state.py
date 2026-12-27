"""D4 门控释放/召回状态持久化表（2026-12-27，默认关闭）

新增 ``capital_gate_release_state``：按会话 × 范围 × 出借人持久化
``ReleaseState``（含连续计数、待释放额、召回截止与 shortfall）与
``last_observed_day``（日终单一推进去重）。**纯建表、零行为变更**：
不接任何实盘日终调度，现有交易/账本/对账路径不读写本表。

回退方式：``alembic downgrade a6b7c8d9e0f1``（本迁移 downgrade 即删表）。

Revision ID: d4g5h6i7j8k9
Revises: a6b7c8d9e0f1
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa


revision = "d4g5h6i7j8k9"
down_revision = "a6b7c8d9e0f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "capital_gate_release_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("live_session_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(32), nullable=False,
                  server_default="L2"),
        sa.Column("owner_type", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("last_observed_day", sa.Date(), nullable=True),
        sa.Column("state_json", sa.Text(), nullable=True),
        sa.Column("version", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "live_session_id", "scope", "owner_type", "owner_id",
            name="uq_cgrs_session_scope_owner"),
    )
    op.create_index(
        "ix_cgrs_session_scope_day", "capital_gate_release_state",
        ["live_session_id", "scope", "last_observed_day"])
    op.create_index(
        "ix_capital_gate_release_state_live_session_id",
        "capital_gate_release_state", ["live_session_id"])


def downgrade() -> None:
    op.drop_index(
        "ix_capital_gate_release_state_live_session_id",
        table_name="capital_gate_release_state")
    op.drop_index("ix_cgrs_session_scope_day",
                  table_name="capital_gate_release_state")
    op.drop_table("capital_gate_release_state")
