"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析任务迁移。
@description : 新增 Kafka 简历解析任务、当前结果及发布箱表。
@highlights : 任务与 Outbox 在同一事务写入，Worker 可按任务 ID 幂等处理。
@problem : 不保留历史解析版本，重新解析会更新同一份简历的当前任务。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261106_resume_parse"
down_revision: str | Sequence[str] | None = "8ad6f03b7c19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建当前简历解析任务表。"""
    op.create_table(
        "resume_parse_tasks",
        sa.Column("resume_id", sa.String(length=100), nullable=False),
        sa.Column("file_path", sa.String(length=255), nullable=False),
        sa.Column("deadline", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["resume_id"], ["resumes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("resume_id"),
    )
    op.create_index("ix_resume_parse_tasks_resume_id", "resume_parse_tasks", ["resume_id"])
    op.create_table(
        "resume_parse_outbox",
        sa.Column("task_id", sa.String(length=100), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["resume_parse_tasks.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index("ix_resume_parse_outbox_task_id", "resume_parse_outbox", ["task_id"])


def downgrade() -> None:
    """删除简历解析任务表。"""
    op.drop_index("ix_resume_parse_outbox_task_id", table_name="resume_parse_outbox")
    op.drop_table("resume_parse_outbox")
    op.drop_index("ix_resume_parse_tasks_resume_id", table_name="resume_parse_tasks")
    op.drop_table("resume_parse_tasks")
