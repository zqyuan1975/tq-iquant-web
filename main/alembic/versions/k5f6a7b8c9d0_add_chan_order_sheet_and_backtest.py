"""缠论 v1.2 独立线：命令单 + 回测运行记录

Revision ID: k5f6a7b8c9d0
Revises: x4f5a6b7c8d9
Create Date: 2026-11-27

两张表均无任何指向平台主链的外键，不污染 LiveOrder / backtest_records 统计。
"""

import sqlalchemy as sa
from alembic import op

revision = "k5f6a7b8c9d0"
down_revision = "x4f5a6b7c8d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chan_order_sheet",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("code", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=True),
        sa.Column("source", sa.String(length=40), nullable=True),
        sa.Column("signal_name", sa.String(length=40), nullable=False),
        sa.Column("signal_type", sa.String(length=10), nullable=False),
        sa.Column("target_ratio", sa.Numeric(8, 4), nullable=True),
        sa.Column("stop_price", sa.Numeric(12, 3), nullable=True),
        sa.Column("tier", sa.String(length=10), nullable=True),
        sa.Column("risk_checks", sa.Text(), nullable=True),
        sa.Column("snapshot", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="draft"),
        sa.Column("engine", sa.String(length=16), nullable=True),
        sa.Column("order_ref", sa.String(length=80), nullable=True),
        sa.Column("broker_order_id", sa.String(length=80), nullable=True),
        sa.Column("filled_qty", sa.Integer(), nullable=True),
        sa.Column("filled_price", sa.Numeric(12, 3), nullable=True),
        sa.Column("operator", sa.String(length=40), nullable=True),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
    )
    op.create_index("ix_chan_order_sheet_trade_date", "chan_order_sheet", ["trade_date"])
    op.create_index("ix_chan_order_sheet_status", "chan_order_sheet", ["status"])

    op.create_table(
        "chan_backtest_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="draft"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("params_snapshot", sa.Text(), nullable=True),
        sa.Column("coverage_from", sa.Date(), nullable=True),
        sa.Column("mode", sa.String(length=16), nullable=True),
        sa.Column("n_symbols", sa.Integer(), nullable=True),
        sa.Column("detail_json", sa.Text(), nullable=True),
        sa.Column("report_path", sa.String(length=500), nullable=True),
        sa.Column("report_html", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_chan_backtest_run_status", "chan_backtest_run", ["status"])


def downgrade() -> None:
    op.drop_table("chan_backtest_run")
    op.drop_table("chan_order_sheet")
