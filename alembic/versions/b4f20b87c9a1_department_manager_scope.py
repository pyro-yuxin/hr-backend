"""
@Time : 2026/11/11 16:00
@Author : yuxin
@description : 移除职位保存的负责人编号，由员工当前部门和负责人角色决定管理范围。
@highlights : 保留职位的申请人、默认面试官、发布人以及独立的实际面试记录。
@problem : 降级仅恢复空列，已删除的旧负责人编号无法恢复。
"""
from alembic import op
import sqlalchemy as sa

revision = "b4f20b87c9a1"
down_revision = "ca02f450bb91"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """移除旧负责人列及其外键。"""
    op.drop_column("positions", "hiring_manager_id")


def downgrade() -> None:
    """恢复允许为空的旧字段，不从当前部门或职位申请人推断历史分配。"""
    op.add_column("positions", sa.Column("hiring_manager_id", sa.String(100), nullable=True))
    op.create_foreign_key("fk_positions_hiring_manager_id_users", "positions", "users", ["hiring_manager_id"], ["id"])
