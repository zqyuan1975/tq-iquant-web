"""组合级缺分钟切片处置严格档（2027-01-02，默认 NULL=旧行为 fallback_open）

为 ``portfolio_strategies`` 增加一列可空 ``participation_zero_volume_policy``，
使参与率模型的可选严格档 ``reject``（无有效分钟切片时不退化为开盘价单笔成交，
改为记事件并顺延残量）可作为组合级默认，而不必每次回测在弹窗 run 级重复选择。

纯加列、零行为变更：NULL / 'fallback_open' 与改动前逐字一致；
回测弹窗显式选择时仍按 run 级覆盖优先。

回退方式：``alembic downgrade i7j8k9l0m1n2``。

Revision ID: j1k2l3m4n5o6
Revises: i7j8k9l0m1n2
Create Date: 2027-01-02
"""
from alembic import op
import sqlalchemy as sa


revision = "j1k2l3m4n5o6"
down_revision = "i7j8k9l0m1n2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "portfolio_strategies",
        sa.Column("participation_zero_volume_policy", sa.String(20), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("portfolio_strategies", "participation_zero_volume_policy")
