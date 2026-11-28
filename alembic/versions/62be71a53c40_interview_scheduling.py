"""
@Time : 2026/11/03 16:22
@Author : yuxin
@description : 为已有面试表升级待评定枚举和自动预约执行状态。
@highlights : 沿用既有迁移版本链，历史人工预约的执行状态保留为空。
@problem : 回滚时待评定结果转为旧模型可表示的空值。
"""
from alembic import op
import sqlalchemy as sa


revision = "62be71a53c40"
down_revision = "0a869ff41a20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """扩展 PostgreSQL 枚举，并添加可空的预约执行状态列。"""
    op.execute("ALTER TYPE interviewresultenum ADD VALUE IF NOT EXISTS 'PENDING'")
    op.add_column("interviews", sa.Column("automation_state", sa.String(32), nullable=True))


def downgrade() -> None:
    """还原旧枚举，保留已通过、未通过及原本为空的结果。"""
    op.drop_column("interviews", "automation_state")
    op.execute("CREATE TYPE interviewresultenum_old AS ENUM ('PASSED', 'FAILED')")
    op.execute(
        "ALTER TABLE interviews ALTER COLUMN result TYPE interviewresultenum_old "
        "USING NULLIF(result::text, 'PENDING')::interviewresultenum_old"
    )
    op.execute("DROP TYPE interviewresultenum")
    op.execute("ALTER TYPE interviewresultenum_old RENAME TO interviewresultenum")
