"""live_account_snapshots.created_at 回填为上海墙钟（与 captured_at 对齐）。

Revision ID: n8b9c0d1e2f3
Revises: m7a8b9c0d1e2
Create Date: 2026-11-30

背景：``created_at`` 原为 ``server_default=func.now()``（SQLite 下是 UTC），而
``captured_at`` 写的是 Asia/Shanghai 墙钟，同一行差 8 小时；任何按 ``created_at``
做「今日」统计的查询会跨日错位。2026-11-30 起写入端两个字段统一写上海墙钟
（见 ``core/models/live_account_snapshot.py`` 类注释）。

本迁移只做**数据回填**：把历史行的 ``created_at`` 改成同一份快照的
``captured_at``（两者本来就是同一次采集，created_at 只是插入时刻）。
不做列定义变更，可安全重复执行（幂等：只更新仍相差 > 1 分钟的行）。

注意：生产库执行前请确认没有外部报表依赖 created_at 的 UTC 口径；
该表 created_at 仅用于排序/诊断，无业务计算依赖。
"""
from alembic import op

revision = "n8b9c0d1e2f3"
down_revision = "m7a8b9c0d1e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE live_account_snapshots "
        "SET created_at = captured_at "
        "WHERE captured_at IS NOT NULL "
        "  AND (created_at IS NULL "
        "       OR ABS(strftime('%s', created_at) - strftime('%s', captured_at)) > 60)"
    )


def downgrade() -> None:
    # 数据回填不可逆（原始 created_at 已丢失）。保留空实现：
    # 若要恢复旧口径，只能按 captured_at - 8h 近似还原 UTC。
    pass
