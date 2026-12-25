"""外部信号台账加 strategy_id（分槽第 1+2 步：只加结构、只写不读）

背景（2026-12-25）：外部信号去重/槽锁当前按「会话 + 代码 + 交易日 + 方向 +
公式/周期」判定（会话级槽）。同一会话里两个策略命中同一公式名时会互相占槽
（第四个策略被第三个策略的注入挡住）。将来要按策略分槽，台账先得能记住
归属策略——本迁移只做结构准备，**不切换任何判定语义**。

- ``live_external_signal_slots.strategy_id``：槽归属策略，可空，Integer，
  与 ``portfolio_strategies.id`` 同类型。第二步起写入侧带值（同组多策略
  共用一个槽时写 NULL）；存量行保持 NULL。
- ``live_external_signals.strategy_id``：触发行的归属策略，同类型、可空。
- 新唯一索引 ``uq_less_slot_strategy`` / ``uq_les_trigger_row_strategy``：
  旧键末尾追加 ``COALESCE(strategy_id, '')``。**旧唯一约束
  ``uq_less_slot`` / ``uq_les_trigger_row`` 一律保留不动**。新键是旧键的
  超集（只能更宽松），所以存量判重/冲突行为逐字不变；第三步改代码按策略
  分槽后，靠它们保证「不同策略同键可共存、同策略同键仍唯一」。

**存量数据零改动**：纯 ADD COLUMN（可空、无 server_default、不 UPDATE 存量
行）+ 建索引，不进 batch 模式、不重建表；旧代码回滚后仍可正常 SELECT/INSERT
（多出的列不参与旧查询）。

回退方式（= 第 3 步之前的干净状态），顺序不能颠倒（先删索引再删列）：
  1) ``DROP INDEX uq_less_slot_strategy;``
  2) ``DROP INDEX uq_les_trigger_row_strategy;``
  3) ``ALTER TABLE live_external_signal_slots DROP COLUMN strategy_id;``
  4) ``ALTER TABLE live_external_signals DROP COLUMN strategy_id;``
  或一条命令 ``alembic downgrade v1a2b3c4d5e6``（本迁移 downgrade 即上述四步）。
  旧唯一约束与其余索引不受影响；两列为空值，drop 不改变任何存量数值。

Revision ID: w2b3c4d5e6f7
Revises: v1a2b3c4d5e6
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa


revision = "w2b3c4d5e6f7"
down_revision = "v1a2b3c4d5e6"
branch_labels = None
depends_on = None

_SLOT_INDEX = "uq_less_slot_strategy"
_ROW_INDEX = "uq_les_trigger_row_strategy"
_SLOT_KEY = ["live_session_id", "code", "trade_date", "direction",
             "formula_name", "period"]
_ROW_KEY = ["live_session_id", "code", "formula_name", "period",
            "signal_time", "direction"]


def upgrade() -> None:
    # 直接 ADD COLUMN：SQLite 加可空列只改 schema 元数据，不重写存量行。
    op.add_column(
        "live_external_signal_slots",
        sa.Column("strategy_id", sa.Integer(), nullable=True))
    op.add_column(
        "live_external_signals",
        sa.Column("strategy_id", sa.Integer(), nullable=True))
    # 表达式唯一索引：旧键 + COALESCE(strategy_id, '')（NULL 归一为空串，
    # 保证「未归属策略」的存量行仍按旧键判重）。
    op.create_index(
        _SLOT_INDEX, "live_external_signal_slots",
        _SLOT_KEY + [sa.text("COALESCE(strategy_id, '')")], unique=True)
    op.create_index(
        _ROW_INDEX, "live_external_signals",
        _ROW_KEY + [sa.text("COALESCE(strategy_id, '')")], unique=True)


def downgrade() -> None:
    op.drop_index(_ROW_INDEX, table_name="live_external_signals")
    op.drop_index(_SLOT_INDEX, table_name="live_external_signal_slots")
    op.drop_column("live_external_signals", "strategy_id")
    op.drop_column("live_external_signal_slots", "strategy_id")
