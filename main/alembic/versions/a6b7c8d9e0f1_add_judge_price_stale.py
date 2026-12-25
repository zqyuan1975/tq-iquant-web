"""14:50 影子对照补「判定价是否可证陈旧」两列（2026-12-25）

背景：2026-12-25 11:13–11:29 快照源两次全市场冻结（1777/1760 只票），TQ 不报错
只返回陈旧价。冻结期间 14:50 判定价可能是「平价且成交量不前进」的假 bar——
事后必须能区分真价与冻结价，否则影子对照（提前轮 vs 回测次日开盘口径）会被
陈旧价污染。

新增两列（均可空，旧行为不变）：
- ``judge_price_stale``：判定价是否已被证明陈旧（平价且量不前进超阈值）；
- ``judge_price_age``：该状态已持续秒数（快照合成器标注，不可证为 NULL）。

**纯加列、零交易影响**：不读这两列的代码路径不改变任何信号/风控/下单/账本行为。

回退方式：``alembic downgrade z4a5b6c7d8e9``（本迁移 downgrade 即删两列）。

Revision ID: a6b7c8d9e0f1
Revises: z4a5b6c7d8e9
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa


revision = "a6b7c8d9e0f1"
down_revision = "z4a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("live_advance_close_pairs") as batch:
        batch.add_column(sa.Column(
            "judge_price_stale", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column(
            "judge_price_age", sa.Numeric(10, 3), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("live_advance_close_pairs") as batch:
        batch.drop_column("judge_price_age")
        batch.drop_column("judge_price_stale")
