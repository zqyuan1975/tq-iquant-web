"""指数增强（ETF 核心 + hybrid 卫星）组合配置与编排结果表（2026-12-22）

新增两张表，不改动任何既有表：
- index_enhancement_configs：绑定既有卫星组合，定义 ETF 核心 / 目标权重 /
  再平衡规则 / 卫星退出模式与成本参数。
- index_enhancement_runs：冻结配置快照，关联卫星真实回测记录，存指增指标与日序列。

Revision ID: k8l9m0n1p2q3
Revises: z3f4a5b6c7d8
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "k8l9m0n1p2q3"
down_revision = "z3f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "index_enhancement_configs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("portfolio_strategy_id", sa.Integer(),
                  sa.ForeignKey("portfolio_strategies.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("etf_code", sa.String(length=20),
                  server_default="512500.SH", nullable=False),
        sa.Column("benchmark_index", sa.String(length=20),
                  server_default="000905.SH", nullable=False),
        sa.Column("total_return_index", sa.String(length=20), nullable=True),
        sa.Column("core_weight", sa.Numeric(5, 4),
                  server_default="0.8000", nullable=False),
        sa.Column("rebalance_mode", sa.String(length=16),
                  server_default="threshold", nullable=False),
        sa.Column("rebalance_threshold", sa.Numeric(5, 4),
                  server_default="0.0200", nullable=False),
        sa.Column("satellite_exit_mode", sa.String(length=16),
                  server_default="hybrid", nullable=False),
        sa.Column("satellite_time_stop_bars", sa.Integer(),
                  server_default="20", nullable=True),
        sa.Column("etf_commission_rate", sa.Numeric(8, 6),
                  server_default="0.000250", nullable=False),
        sa.Column("etf_slippage", sa.Numeric(8, 6),
                  server_default="0.000200", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_index_enhancement_configs_portfolio_strategy_id",
                    "index_enhancement_configs", ["portfolio_strategy_id"])

    op.create_table(
        "index_enhancement_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("config_id", sa.Integer(),
                  sa.ForeignKey("index_enhancement_configs.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("config_snapshot", sa.Text(), nullable=False),
        sa.Column("satellite_record_id", sa.Integer(),
                  sa.ForeignKey("backtest_records.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16),
                  server_default="running", nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("metrics_json", sa.Text(), nullable=True),
        sa.Column("daily_series_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_index_enhancement_runs_config_id",
                    "index_enhancement_runs", ["config_id"])
    op.create_index("ix_index_enhancement_runs_satellite_record_id",
                    "index_enhancement_runs", ["satellite_record_id"])


def downgrade() -> None:
    op.drop_table("index_enhancement_runs")
    op.drop_table("index_enhancement_configs")
