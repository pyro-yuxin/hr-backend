"""
@Time : 2026/11/06 14:00
@Author : yuxin
@description : 新增已获授权的招聘助手会话及操作清单表。
@highlights : 不修改原有招聘业务表，操作快照使用 JSONB 持久化。
@problem : 回滚会删除助手会话和清单记录。
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "90d04f1b3c20"
down_revision = "62be71a53c40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """创建两张助手表及归属查询索引。"""
    op.create_table("assistant_conversations",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("owner_id", sa.String(100), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("scope_key", sa.String(64), nullable=False),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("messages", postgresql.JSONB(), nullable=False),
        sa.Column("run_token", sa.String(100), nullable=True),
        sa.Column("run_until", sa.DateTime(), nullable=True))
    op.create_index("ix_assistant_conversations_owner_id", "assistant_conversations", ["owner_id"])
    op.create_table("assistant_action_plans",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("conversation_id", sa.String(100), sa.ForeignKey("assistant_conversations.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("actions", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("execution_token", sa.String(100), nullable=True),
        sa.Column("execution_until", sa.DateTime(), nullable=True))
    op.create_index("ix_assistant_action_plans_conversation_id", "assistant_action_plans", ["conversation_id"])


def downgrade() -> None:
    """删除本迁移建立的两张表。"""
    op.drop_table("assistant_action_plans")
    op.drop_table("assistant_conversations")
