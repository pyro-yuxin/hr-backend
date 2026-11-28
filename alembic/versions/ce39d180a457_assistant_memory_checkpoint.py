"""
@Time : 2026/11/19 09:00
@Author : yuxin
@description : 将招聘助手的自定义摘要字段替换为 LangGraph 检查点引用。
@highlights : 完整聊天消息保留原样，旧会话第一次续聊时由原始记录建立检查点。
@problem : 降级后旧应用会在下次对话时重新生成摘要。
"""

import sqlalchemy as sa

from alembic import op

revision = "ce39d180a457"
down_revision = "d6a28b71f9c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """将招聘会话的记忆存储从旧摘要字段迁移到检查点引用，保留聊天原文。"""
    op.add_column("assistant_conversations", sa.Column("memory_checkpoint_id", sa.String(64)))
    op.drop_column("assistant_conversations", "summarized_message_count")
    op.drop_column("assistant_conversations", "context_summary")


def downgrade() -> None:
    """恢复旧版招聘会话的摘要字段，以便旧应用从聊天原文重建摘要。"""
    op.add_column(
        "assistant_conversations",
        sa.Column("context_summary", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "assistant_conversations",
        sa.Column("summarized_message_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.drop_column("assistant_conversations", "memory_checkpoint_id")
