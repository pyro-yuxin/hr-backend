"""
@Time : 2026/11/14 22:15
@Author : yuxin
@description : 为每个招聘会话增加独立的上下文摘要及已覆盖消息位置。
@highlights : 原始聊天记录保持完整，既有会话在首次超出预算后生成摘要。
@problem : 无。
"""

from alembic import op
import sqlalchemy as sa

revision = "f03b71ac9d28"
down_revision = "e12c493d7b60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """增加会话级摘要，不读取或修改原始消息内容。"""
    op.add_column("assistant_conversations", sa.Column("context_summary", sa.Text(), nullable=False, server_default=""))
    op.add_column("assistant_conversations", sa.Column("summarized_message_count", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    """移除摘要字段，原始消息仍可按既有方式读取。"""
    op.drop_column("assistant_conversations", "summarized_message_count")
    op.drop_column("assistant_conversations", "context_summary")
