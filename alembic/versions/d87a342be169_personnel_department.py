"""
@Time : 2026/11/12 12:00
@Author : yuxin
@description : 标记可维护组织资料的人事部。
@highlights : 根据现有唯一部门名初始化一次，部门更名后按原记录保留权限。
@problem : 自定义命名的人事部须由部署方确认后设置标记。
"""
from alembic import op
import sqlalchemy as sa

revision = "d87a342be169"
down_revision = "c938f108bd24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """登记既有人事部，约束同一组织至多有一个人事部。"""
    op.add_column("departments", sa.Column("is_personnel", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute("UPDATE departments SET is_personnel = true WHERE name = '人事部'")
    op.create_index("uq_departments_personnel", "departments", ["is_personnel"], unique=True,
                    postgresql_where=sa.text("is_personnel IS TRUE"), sqlite_where=sa.text("is_personnel IS TRUE"))


def downgrade() -> None:
    """移除人事部标记，保留原组织与员工的职责数据。"""
    op.drop_index("uq_departments_personnel", table_name="departments")
    op.drop_column("departments", "is_personnel")
