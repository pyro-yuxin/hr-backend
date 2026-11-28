"""
@Time : 2026/11/14 09:00
@Author : yuxin
@description : 为招聘助手会话增加删除时间。
@highlights : 逻辑删除隐藏会话并阻止继续执行清单，保留操作回执。
@problem : 无。
"""
from alembic import op
import sqlalchemy as sa

revision = "e12c493d7b60"
down_revision = "d87a342be169"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """为现有会话增加可空的删除时间。"""
    op.add_column("assistant_conversations", sa.Column("deleted_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    """移除删除标记，回退后已删除会话会重新可见。"""
    op.drop_column("assistant_conversations", "deleted_at")
