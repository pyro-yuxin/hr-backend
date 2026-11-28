"""
@Time : 2026/11/17 17:02
@Author : yuxin
@description : 删除招聘助手会话的手动命名标记。
@highlights : 保留标题和聊天记录，自动命名仅依据首条消息及当前默认标题。
@problem : 降级统一将标记恢复为 False，无法还原已删除的历史标记值。
"""

import sqlalchemy as sa

from alembic import op

revision = "d6a28b71f9c3"
down_revision = "f03b71ac9d28"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """删除手动命名标记，保留已有标题和消息。"""
    op.drop_column("assistant_conversations", "title_is_custom")


def downgrade() -> None:
    """恢复兼容旧应用的标记列，历史值统一使用默认 False。"""
    op.add_column(
        "assistant_conversations",
        sa.Column("title_is_custom", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
