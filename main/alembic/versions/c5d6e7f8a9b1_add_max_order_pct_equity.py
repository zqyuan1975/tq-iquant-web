"""单笔权益比例上限：strategies.max_order_pct_equity。

Revision ID: c5d6e7f8a9b1
Revises: r2f3a4b5c6d7
Create Date: 2026-12-05

背景（2026-12-05）：组合的「日线流动性占比 4%」与子策略的「单笔最大金额 60万」
是两道独立闸门，后者是**绝对金额**，不随净值变化 —— 净值超过「60万 ÷ 单仓比例」
后单笔被永久压住；取消它又会按「单仓目标 = single_open_ratio × 动态净值」无限放大。

``max_order_pct_equity`` 提供「随净值等比」的单笔上限：单笔 ≤ 比例 × 策略资金
（capital_ratio × 动态净值，受 equity_cap 封顶），与 ``max_order_amount`` 取小。
NULL = 不启用（默认，行为与改动前一致）。
"""
from alembic import op
import sqlalchemy as sa


revision = "c5d6e7f8a9b1"
down_revision = "r2f3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("strategies") as batch:
        batch.add_column(sa.Column(
            "max_order_pct_equity", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("strategies") as batch:
        batch.drop_column("max_order_pct_equity")
