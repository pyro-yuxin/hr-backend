"""
@Time : 2026/11/12 11:00
@Author : yuxin
@description : 记录招聘助手会话是否已由用户命名。
@highlights : 旧会话保留原有标题，手动命名后的会话不再自动取首条消息作为标题。
@problem : 无。
"""
from alembic import op
import sqlalchemy as sa

revision = "c938f108bd24"
down_revision = "b4e671349c81"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """添加手动命名标记；旧会话使用自动命名逻辑。"""
    op.add_column("assistant_conversations", sa.Column("title_is_custom", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """移除标记，保留会话名称和历史消息。"""
    op.drop_column("assistant_conversations", "title_is_custom")
