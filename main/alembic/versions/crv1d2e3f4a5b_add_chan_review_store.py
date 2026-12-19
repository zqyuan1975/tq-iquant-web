"""缠论复盘结果库：chan_review_run / chan_review_signal（2026-12-19）

只新增两张独立表与索引，不改既有列；表间外键仅指向本迁移内的
chan_review_run，**不挂平台主链**（回测订单 / 实盘订单统计不受影响）。
downgrade 直接删表，原按日期 markdown 报告与磁盘信号缓存不受影响。

Revision ID: crv1d2e3f4a5b
Revises: p3q4r5s6t7u8
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "crv1d2e3f4a5b"
down_revision = "p3q4r5s6t7u8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chan_review_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("entry_profile", sa.String(length=16), nullable=False),
        sa.Column("caliber_mode", sa.String(length=24), nullable=False),
        sa.Column("review_mode", sa.String(length=16), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("profile_tag", sa.String(length=32), nullable=True),
        sa.Column("data_signature", sa.String(length=64), nullable=True),
        sa.Column("code_version", sa.String(length=32), nullable=True),
        sa.Column("config_snapshot", sa.Text(), nullable=True),
        sa.Column("report_markdown", sa.Text(), nullable=True),
        sa.Column("context_json", sa.Text(), nullable=True),
        sa.Column("pools_json", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False,
                  server_default="ok"),
        sa.Column("source", sa.String(length=16), nullable=False,
                  server_default="rebuild"),
        sa.Column("elapsed_ms", sa.Integer(), nullable=True),
        sa.Column("stdout_tail", sa.Text(), nullable=True),
        sa.Column("generated_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint(
            "trade_date", "entry_profile", "caliber_mode", "fingerprint",
            name="uq_chan_review_run_fingerprint",
        ),
    )
    op.create_index("ix_chan_review_run_date_profile", "chan_review_run",
                    ["trade_date", "entry_profile"])

    op.create_table(
        "chan_review_signal",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(),
                  sa.ForeignKey("chan_review_run.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("code", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=True),
        sa.Column("buy_type", sa.String(length=40), nullable=True),
        sa.Column("wyckoff_score", sa.Integer(), nullable=True),
        sa.Column("ma_score", sa.Integer(), nullable=True),
        sa.Column("ma_level", sa.String(length=20), nullable=True),
        sa.Column("atr_pct", sa.Float(), nullable=True),
        sa.Column("entry_price", sa.Float(), nullable=True),
        sa.Column("stop_price", sa.Float(), nullable=True),
        sa.Column("target1", sa.Float(), nullable=True),
        sa.Column("r1", sa.Float(), nullable=True),
        sa.Column("target2", sa.Float(), nullable=True),
        sa.Column("r2", sa.Float(), nullable=True),
        sa.Column("raw_json", sa.Text(), nullable=True),
        sa.UniqueConstraint("run_id", "code",
                            name="uq_chan_review_signal_run_code"),
    )
    op.create_index("ix_chan_review_signal_run", "chan_review_signal", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_chan_review_signal_run", table_name="chan_review_signal")
    op.drop_table("chan_review_signal")
    op.drop_index("ix_chan_review_run_date_profile", table_name="chan_review_run")
    op.drop_table("chan_review_run")
