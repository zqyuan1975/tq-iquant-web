"""新增 14:50 提前收盘价「影子对照」记录表 live_advance_close_pairs（2026-12-25）

背景：14:50 提前收盘价在**回测里没有等价物**（回测口径恒为「信号 bar 收盘定规模、
下一根 bar（次日）开盘成交」）。因此「提前轮 vs 回测口径」只能靠实盘影子对照，
本表是 **唯一验证途径**。每个交易日、每只被 14:50 判定过的标的一行，记录判定价/
执行价/成交/收盘复核/次开价/机会成本，供会话详情按日只读聚合。

**纯建表、零交易影响**：不读本表的代码路径不改变任何信号/风控/下单/账本行为；
写入失败只记 WARNING。开关 ``live.advance_close_shadow_record``（默认 true）。

幂等键 ``(live_session_id, trade_date, stock_code)``；索引
``(live_session_id, trade_date)`` 与 ``stock_code``。

回退方式：``alembic downgrade x3c4d5e6f7a8``（本迁移 downgrade 即 DROP TABLE），
或手工 ``DROP TABLE live_advance_close_pairs;``。删表只丢影子记录，不影响交易数据。

Revision ID: z4a5b6c7d8e9
Revises: x3c4d5e6f7a8
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa


revision = "z4a5b6c7d8e9"
down_revision = "x3c4d5e6f7a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "live_advance_close_pairs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "live_session_id", sa.Integer(),
            sa.ForeignKey("live_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("stock_code", sa.String(20), nullable=False),
        sa.Column("strategy_id", sa.Integer(), nullable=True),
        sa.Column("signal_name", sa.String(50), nullable=True),
        sa.Column("direction", sa.String(4), nullable=True),
        sa.Column("judge_time", sa.DateTime(), nullable=True),
        sa.Column("judge_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("judge_price_source", sa.String(20), nullable=True),
        sa.Column("exec_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("exec_filled_qty", sa.Integer(), nullable=True),
        sa.Column("exec_avg_price", sa.Numeric(12, 4), nullable=True),
        sa.Column("final_close", sa.Numeric(12, 4), nullable=True),
        sa.Column("reversed", sa.Boolean(), nullable=True),
        sa.Column("disposition", sa.String(24), nullable=True),
        sa.Column("next_trade_date", sa.Date(), nullable=True),
        sa.Column("next_open", sa.Numeric(12, 4), nullable=True),
        sa.Column("opportunity_cost", sa.Numeric(12, 6), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "live_session_id", "trade_date", "stock_code",
            name="uq_live_advance_close_pair",
        ),
    )
    op.create_index(
        "ix_live_advance_close_pairs_sess_date", "live_advance_close_pairs",
        ["live_session_id", "trade_date"])
    op.create_index(
        "ix_live_advance_close_pairs_stock", "live_advance_close_pairs",
        ["stock_code"])


def downgrade() -> None:
    op.drop_index("ix_live_advance_close_pairs_stock",
                  table_name="live_advance_close_pairs")
    op.drop_index("ix_live_advance_close_pairs_sess_date",
                  table_name="live_advance_close_pairs")
    op.drop_table("live_advance_close_pairs")
