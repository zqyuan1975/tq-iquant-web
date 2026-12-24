"""stock_pool_memberships 增 quality / import_batch 两列（2026-12-24）

背景：成分口径（``pit_complete`` / ``in_date_only``）此前只写在 ``note`` 自由
文本里，与「月末快照」等人为备注混在一起；PIT 快照只能按 note 并集猜口径，
混合池被静默当成 complete。本迁移只加两个可空列：

- ``quality``：口径（pit_complete / in_date_only / NULL = 口径未知）
- ``import_batch``：导入批次（CSV 文件名等可追溯标识）

**存量行零改动**：纯 ADD COLUMN（不进 batch 模式，不重建表），两列一律 NULL，
不执行任何 UPDATE；``note`` / ``source`` 保持原样，旧代码回滚后仍可读。

回退方式：``alembic downgrade t9d0e1f2a3b4``（本迁移 downgrade 即两列 DROP
COLUMN），或手工 ``ALTER TABLE stock_pool_memberships DROP COLUMN quality`` /
``... DROP COLUMN import_batch``。两列无索引、无约束、无默认值，drop 不影响
其他列与存量行数值。

Revision ID: u2f3a4b5c6d7
Revises: t9d0e1f2a3b4
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa

revision = "u2f3a4b5c6d7"
down_revision = "t9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 直接 ADD COLUMN：SQLite 加可空列只改 schema 元数据，不重写 19 万存量行。
    op.add_column(
        "stock_pool_memberships",
        sa.Column("quality", sa.String(length=20), nullable=True))
    op.add_column(
        "stock_pool_memberships",
        sa.Column("import_batch", sa.String(length=40), nullable=True))


def downgrade() -> None:
    op.drop_column("stock_pool_memberships", "import_batch")
    op.drop_column("stock_pool_memberships", "quality")
