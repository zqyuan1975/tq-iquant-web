"""层 1 sqrt 容量模型可选参数（2026-12-27，默认 NULL=引擎默认）

为 ``portfolio_strategies`` 增加 10 个可空列：冲击系数 k、单日/5 日参与率
（大小盘各一）、大盘日均成交额阈值、冲击 base/cap、残量顺延交易日 TTL、
冲击分母口径。**纯加列、零行为变更**：linear（默认）完全不读这些列，
既有组合与回测结果逐位不变；仅 run 级选择 capacity_model=sqrt 时生效。

回退方式：``alembic downgrade d4g5h6i7j8k9``。

Revision ID: p5q6r7s8t9u0
Revises: d4g5h6i7j8k9
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa


revision = "p5q6r7s8t9u0"
down_revision = "d4g5h6i7j8k9"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("capacity_impact_k", sa.Numeric(6, 4)),
    ("capacity_daily_ratio_small", sa.Numeric(6, 5)),
    ("capacity_daily_ratio_large", sa.Numeric(6, 5)),
    ("capacity_5d_ratio_small", sa.Numeric(6, 5)),
    ("capacity_5d_ratio_large", sa.Numeric(6, 5)),
    ("capacity_large_turnover", sa.Numeric(18, 2)),
    ("capacity_impact_base", sa.Numeric(6, 5)),
    ("capacity_impact_cap", sa.Numeric(6, 5)),
    ("capacity_slice_ttl_bars", sa.Integer()),
    ("capacity_volume_caliber", sa.String(16)),
)


def upgrade() -> None:
    for name, typ in _COLUMNS:
        op.add_column("portfolio_strategies", sa.Column(name, typ, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(_COLUMNS):
        op.drop_column("portfolio_strategies", name)
