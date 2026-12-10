"""指数成分股池：stock_pools 加来源标记 + 成分快照表 + 11 个指数池种子

指数成分由通达信 get_relation 的「指数」块归类取到（一次全市场扫描，约 150s，
独占 TQ 锁，仅手动触发）；与通达信用户板块（source=tdx/NULL）区分存放，
前端单列「指数成分股池」折叠分组，不参与 SEL_ 推送与通达信同步。

Revision ID: a9b8c7d6e5f5
Revises: f9a0b1c2d3e4
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "a9b8c7d6e5f5"
down_revision = "f9a0b1c2d3e4"
branch_labels = None
depends_on = None

# (指数代码, 池名, TQ get_relation 的指数块名)
INDEX_POOLS = [
    ("000300", "沪深300成分股", "沪深300"),
    ("000016", "上证50成分股", "上证50"),
    ("000688", "科创50成分股", "科创50"),
    ("000698", "科创100成分股", "科创100"),
    ("000905", "中证500成分股", "中证500"),
    ("000906", "中证800成分股", "中证800"),
    ("000852", "中证1000成分股", "中证1000"),
    ("000510", "中证A500成分股", "中证A500"),
    ("000922", "中证红利成分股", "中证红利"),
    ("000926", "中证央企成分股", "中证央企"),
    ("399673", "创业板50成分股", "创业板50"),
]


def upgrade() -> None:
    op.add_column("stock_pools", sa.Column("source", sa.String(length=20), nullable=True))
    op.add_column("stock_pools", sa.Column("index_code", sa.String(length=20), nullable=True))
    op.add_column(
        "stock_pools",
        sa.Column("dynamic_membership", sa.Boolean(), nullable=False,
                  server_default=sa.text("0")),
    )
    op.create_table(
        "stock_pool_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pool_id", sa.Integer(),
                  sa.ForeignKey("stock_pools.id", ondelete="CASCADE"), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("stock_codes", sa.JSON(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_stock_pool_snapshots_pool_id", "stock_pool_snapshots", ["pool_id"])

    # 幂等补种：已存在同名 code 则跳过（旧 TDX 板块池三列留 NULL = tdx）
    pools = sa.table(
        "stock_pools",
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        sa.column("source", sa.String),
        sa.column("index_code", sa.String),
        sa.column("dynamic_membership", sa.Boolean),
    )
    existing = {r[0] for r in op.get_bind().execute(
        sa.text("SELECT code FROM stock_pools")).fetchall()}
    rows = [
        {"code": code, "name": name, "source": "tq_index",
         "index_code": code, "dynamic_membership": True}
        for code, name, _ in INDEX_POOLS if code not in existing
    ]
    if rows:
        op.bulk_insert(pools, rows)


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM stock_pools WHERE source = 'tq_index'"))
    op.drop_index("ix_stock_pool_snapshots_pool_id", table_name="stock_pool_snapshots")
    op.drop_table("stock_pool_snapshots")
    op.drop_column("stock_pools", "dynamic_membership")
    op.drop_column("stock_pools", "index_code")
    op.drop_column("stock_pools", "source")
