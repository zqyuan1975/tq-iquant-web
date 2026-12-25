"""live_sessions 增加 allow_shared_signal_file（预警文件共享二次确认落库）

背景（2026-12-25）：同一预警文件被两个会话同时消费会**重复下单**，因此创建/
编辑/启动三处都校验独占，只有请求里带 ``allow_shared_signal_file=true``（二次
确认）才放行。但该确认此前只活在单次请求里：共享会话重启（含后端开机自启，
那条链路根本没有请求体）时必然被 409 拒掉，只能人工再点一次。

- ``live_sessions.allow_shared_signal_file``：可空布尔。**默认 NULL = 未确认
  = 不允许共享**（与升级前逐字一致）；True = 已确认共享，启动/开机自启直接
  放行并落 WARNING。创建/编辑会话时按请求字段写入（确认才写 True，否则 NULL）。
- 只在启动时读；不改变任何信号消费/注入/去重语义（两个会话仍会各自读同一
  文件——这正是二次确认放行的既有语义）。

**存量数据零改动**：纯 ADD COLUMN（可空、无 server_default、不 UPDATE 存量
行），不进 batch 模式、不重建表；旧代码回滚后仍可正常读写（多出的列不被旧
代码引用）。

回退方式：``alembic downgrade w2b3c4d5e6f7``（本迁移 downgrade 即 DROP
COLUMN），或手工 ``ALTER TABLE live_sessions DROP COLUMN allow_shared_signal_file;``。
drop 后启动路径回到「每次都要请求里显式确认」，不会误放行。

Revision ID: x3c4d5e6f7a8
Revises: w2b3c4d5e6f7
Create Date: 2026-12-25
"""
from alembic import op
import sqlalchemy as sa


revision = "x3c4d5e6f7a8"
down_revision = "w2b3c4d5e6f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "live_sessions",
        sa.Column("allow_shared_signal_file", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("live_sessions", "allow_shared_signal_file")
