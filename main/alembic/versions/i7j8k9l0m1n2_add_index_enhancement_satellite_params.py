"""指增卫星腿可调回测参数（2026-12-29，默认 NULL = 不覆盖、口径零漂移）

为 ``index_enhancement_configs`` 增加一列可空 ``satellite_params_json``，
保存「指数绝对收益」真实回测主链路允许 run 级覆盖的白名单参数（费用预留、
滑点/成交量/流动性口径、sqrt v3 与日级参与率容量、限价撮合、执行档位、
IS/OOS 门槛、日亏口径、市场/行业门控等）。**纯加列、零行为变更**：
未配置时卫星腿 BacktestRequest 与改动前逐字一致，四档预设与历史 run 不受影响。

回退方式：``alembic downgrade p5q6r7s8t9u0``。

Revision ID: i7j8k9l0m1n2
Revises: p5q6r7s8t9u0
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa


revision = "i7j8k9l0m1n2"
down_revision = "p5q6r7s8t9u0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "index_enhancement_configs",
        sa.Column("satellite_params_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("index_enhancement_configs", "satellite_params_json")
