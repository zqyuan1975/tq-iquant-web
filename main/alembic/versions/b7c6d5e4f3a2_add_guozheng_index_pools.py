"""补种 8 个国证风格指数成分股池（399370~399377）

沿用 a9b8c7d6e5f5 建立的 stock_pools 来源标记与成分快照表；国证池与宽基池
同属 source='tq_index'，同一轮 TQ 全市场 get_relation 扫描归类，不增加耗时。
前端按 index_code 是否属于国证集合拆成独立折叠分组。

Revision ID: b7c6d5e4f3a2
Revises: a9b8c7d6e5f5
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "b7c6d5e4f3a2"
down_revision = "a9b8c7d6e5f5"
branch_labels = None
depends_on = None

# (指数代码, 池名, TQ get_relation 的指数块名) —— 2026-12-10 真机取样验证存在
GUOZHENG_POOLS = [
    ("399370", "国证成长成分股", "国证成长"),
    ("399371", "国证价值成分股", "国证价值"),
    ("399372", "大盘成长成分股", "大盘成长"),
    ("399373", "大盘价值成分股", "大盘价值"),
    ("399374", "中盘成长成分股", "中盘成长"),
    ("399375", "中盘价值成分股", "中盘价值"),
    ("399376", "小盘成长成分股", "小盘成长"),
    ("399377", "小盘价值成分股", "小盘价值"),
]


def upgrade() -> None:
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
        for code, name, _ in GUOZHENG_POOLS if code not in existing
    ]
    if rows:
        op.bulk_insert(pools, rows)


def downgrade() -> None:
    codes = [code for code, _, _ in GUOZHENG_POOLS]
    op.execute(sa.text(
        "DELETE FROM stock_pool_snapshots WHERE pool_id IN "
        "(SELECT id FROM stock_pools WHERE source='tq_index' AND code IN :codes)"
    ).bindparams(sa.bindparam("codes", expanding=True, value=codes)))
    op.execute(sa.text(
        "DELETE FROM stock_pool_stocks WHERE pool_id IN "
        "(SELECT id FROM stock_pools WHERE source='tq_index' AND code IN :codes)"
    ).bindparams(sa.bindparam("codes", expanding=True, value=codes)))
    op.execute(sa.text(
        "DELETE FROM stock_pools WHERE source='tq_index' AND code IN :codes"
    ).bindparams(sa.bindparam("codes", expanding=True, value=codes)))
