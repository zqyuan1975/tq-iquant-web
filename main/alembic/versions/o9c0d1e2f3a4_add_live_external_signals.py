"""新增 live_external_signal_slots / live_external_signals（外部信号单台账）。

Revision ID: o9c0d1e2f3a4
Revises: n8b9c0d1e2f3
Create Date: 2026-11-30

通达信条件预警文件/手动粘贴导入的信号分两层留档：
- ``live_external_signal_slots``：会话+代码+交易日+方向+公式/周期的信号槽，
  聚合首次/末次触发时间、累计次数、是否已注入、注入价与收盘复核结论；
  已注入后同槽新信号只留档（superseded），绝不重下/追价/撤单。
- ``live_external_signals``：每次触发的原始行与处置状态/拒绝原因/关联委托。
只读台账：不参与交易/风控判定。
"""
from alembic import op
import sqlalchemy as sa


revision = "o9c0d1e2f3a4"
down_revision = "n8b9c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "live_external_signal_slots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("live_session_id", sa.Integer(),
                  sa.ForeignKey("live_sessions.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("formula_name", sa.String(100), nullable=False),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("first_time", sa.DateTime(), nullable=False),
        sa.Column("last_time", sa.DateTime(), nullable=False),
        sa.Column("trigger_count", sa.Integer(), nullable=False,
                  server_default="1"),
        sa.Column("latest_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("status", sa.String(20), nullable=False,
                  server_default="pending"),
        sa.Column("status_reason", sa.String(500), nullable=True),
        sa.Column("injected_at", sa.DateTime(), nullable=True),
        sa.Column("injected_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("superseded_count", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("drift_alerted", sa.Boolean(), nullable=False,
                  server_default="0"),
        sa.Column("drift_last_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("verify_status", sa.String(20), nullable=True),
        sa.Column("verify_reason", sa.String(500), nullable=True),
        sa.Column("verify_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint("live_session_id", "code", "trade_date",
                            "direction", "formula_name", "period",
                            name="uq_less_slot"),
    )
    op.create_index("ix_live_external_signal_slots_live_session_id",
                    "live_external_signal_slots", ["live_session_id"])
    op.create_index("ix_less_session_date", "live_external_signal_slots",
                    ["live_session_id", "trade_date"])
    op.create_index("ix_less_session_status", "live_external_signal_slots",
                    ["live_session_id", "status"])

    op.create_table(
        "live_external_signals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("live_session_id", sa.Integer(),
                  sa.ForeignKey("live_sessions.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("slot_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(10), nullable=False,
                  server_default="file"),
        sa.Column("raw_line", sa.String(1000), nullable=True),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("name", sa.String(50), nullable=True),
        sa.Column("formula_name", sa.String(100), nullable=False),
        sa.Column("period", sa.String(10), nullable=True),
        sa.Column("signal_time", sa.DateTime(), nullable=False),
        sa.Column("price", sa.Numeric(12, 4), nullable=True),
        sa.Column("direction", sa.String(10), nullable=False,
                  server_default="unknown"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("order_ids", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint("live_session_id", "code", "formula_name",
                            "period", "signal_time", "direction",
                            name="uq_les_trigger_row"),
    )
    op.create_index("ix_live_external_signals_live_session_id",
                    "live_external_signals", ["live_session_id"])
    op.create_index("ix_live_external_signals_slot_id",
                    "live_external_signals", ["slot_id"])
    op.create_index("ix_les_session_time", "live_external_signals",
                    ["live_session_id", "signal_time"])
    op.create_index("ix_les_session_status", "live_external_signals",
                    ["live_session_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_les_session_status", table_name="live_external_signals")
    op.drop_index("ix_les_session_time", table_name="live_external_signals")
    op.drop_index("ix_live_external_signals_slot_id",
                  table_name="live_external_signals")
    op.drop_index("ix_live_external_signals_live_session_id",
                  table_name="live_external_signals")
    op.drop_table("live_external_signals")
    op.drop_index("ix_less_session_status",
                  table_name="live_external_signal_slots")
    op.drop_index("ix_less_session_date",
                  table_name="live_external_signal_slots")
    op.drop_index("ix_live_external_signal_slots_live_session_id",
                  table_name="live_external_signal_slots")
    op.drop_table("live_external_signal_slots")
