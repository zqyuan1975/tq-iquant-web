"""实盘会话退出模式（exit_mode / time_stop_bars）（2026-12-22）

把回测的 run 级退出模式提升为**会话级显式配置**，让实盘可以选用
live / signal / trailing / hybrid 四种个股退出口径。

- 两列均 nullable，NULL = 「未显式设置」→ 运行时按 live 解释，
  存量会话与升级前的订单/净值逐字不变。
- 仅新增列，不改既有列、不动表间关系。
- 注入点在 live_service 启动装配处，复用 StrategyRiskManager 已有的
  allows_* 开关与 Portfolio 的时间止损分支，引擎本体零改动。
- downgrade 直接删列，已有会话回到 live 语义。

Revision ID: z3f4a5b6c7d8
Revises: crv1d2e3f4a5b
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "z3f4a5b6c7d8"
down_revision = "crv1d2e3f4a5b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("live_sessions") as batch_op:
        batch_op.add_column(sa.Column(
            "exit_mode", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column(
            "time_stop_bars", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("live_sessions") as batch_op:
        batch_op.drop_column("time_stop_bars")
        batch_op.drop_column("exit_mode")
