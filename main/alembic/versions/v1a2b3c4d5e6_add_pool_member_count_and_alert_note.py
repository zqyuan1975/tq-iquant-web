"""stock_pools 增名义成分数、pool_change_alerts 增说明列（2026-12-25）

背景：指数成分池增量链是「当前成分截面 + 库内开放区间 diff」，源端截面被截断
（如某指数只抓到 25/166 只）时会计成一次大规模调出写入 PIT，事后无法从库里
分辨哪次是截断。守卫需要「名义成分数」这个参照值，而 stock_pools 之前没有该字段。

- ``stock_pools.member_count``：名义成分数（池元数据，可空）。由
  ``ensure_index_pools`` / ``_ensure_snapshot_pools`` 从源码元数据回填，
  守卫按「本次截面数 < 名义×95%」或「比现有开放区间行数下降 >5%」拒绝写入。
- ``pool_change_alerts.note``：待确认告警的文字说明（可空）。守卫拒绝时写清
  「本次抓取 N 只 / 名义 M / 阈值」——告警表原来只有 added/removed 列表，
  截断场景下差异列表巨大且不可操作，用一句说明更合适。

**存量数据零改动**：纯 ADD COLUMN（不进 batch 模式、不重建表），两列一律 NULL，
不执行任何 UPDATE；旧代码回滚后仍可读（多出的列不被 SELECT * 显式列引用时无影响）。

回退方式：``alembic downgrade 078b0a3a1ff8``（本迁移 downgrade 即两列 DROP
COLUMN），或手工 ``ALTER TABLE stock_pools DROP COLUMN member_count`` /
``ALTER TABLE pool_change_alerts DROP COLUMN note``。两列无索引、无约束、无默认值，
drop 不影响其它列与存量行数值。

Revision ID: v1a2b3c4d5e6
Revises: 078b0a3a1ff8
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa

revision = "v1a2b3c4d5e6"
down_revision = "078b0a3a1ff8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 直接 ADD COLUMN：SQLite 加可空列只改 schema 元数据，不重写存量行。
    op.add_column(
        "stock_pools",
        sa.Column("member_count", sa.Integer(), nullable=True))
    op.add_column(
        "pool_change_alerts",
        sa.Column("note", sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column("pool_change_alerts", "note")
    op.drop_column("stock_pools", "member_count")
