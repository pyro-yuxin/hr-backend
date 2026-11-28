"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分任务迁移。
@description : 新增评分任务和评分 Kafka 发布箱表。
@highlights : 候选人创建、评分任务与 Outbox 可以在同一数据库事务内完成。
@problem : 评分结果仍只保存当前版本，不保存历史评分记录。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261106_candidate_score"
down_revision: str | Sequence[str] | None = "20261106_resume_parse"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建候选人评分任务和发布箱表。"""
    op.create_table(
        "candidate_score_tasks",
        sa.Column("candidate_id", sa.String(length=100), nullable=False),
        sa.Column("resume_id", sa.String(length=100), nullable=False),
        sa.Column("deadline", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["candidate_id"], ["candidates.id"]),
        sa.ForeignKeyConstraint(["resume_id"], ["resumes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("candidate_id"),
    )
    op.create_index(
        "ix_candidate_score_tasks_candidate_id", "candidate_score_tasks", ["candidate_id"]
    )
    op.create_table(
        "candidate_score_outbox",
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
        sa.ForeignKeyConstraint(["task_id"], ["candidate_score_tasks.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index("ix_candidate_score_outbox_task_id", "candidate_score_outbox", ["task_id"])
    op.execute(
        """
        INSERT INTO candidate_score_tasks
            (id, candidate_id, resume_id, deadline, status, attempt, created_at, updated_at)
        SELECT
            md5('candidate-score:' || c.id),
            c.id,
            c.resume_id,
            CURRENT_TIMESTAMP + INTERVAL '300 seconds',
            CASE c.score_state
                WHEN 'completed' THEN 'succeeded'
                WHEN 'skipped' THEN 'skipped'
                WHEN 'failed' THEN 'failed'
                ELSE 'pending'
            END,
            0,
            c.created_at,
            c.updated_at
        FROM candidates c
        WHERE NOT EXISTS (
            SELECT 1 FROM candidate_score_tasks t WHERE t.candidate_id = c.id
        )
        """
    )
    op.execute(
        """
        INSERT INTO candidate_score_outbox
            (id, task_id, payload, status, attempts, available_at, created_at, updated_at)
        SELECT
            md5('candidate-score-outbox:' || t.id),
            t.id,
            json_build_object(
                'task_id', t.id,
                'candidate_id', t.candidate_id,
                'resume_id', t.resume_id,
                'requested_at', CURRENT_TIMESTAMP,
                'attempt', 0
            ),
            'pending',
            0,
            CURRENT_TIMESTAMP,
            t.created_at,
            t.updated_at
        FROM candidate_score_tasks t
        WHERE t.status = 'pending'
        """
    )
    op.drop_index("ix_candidate_score_queue", table_name="candidates")
    for column in ("score_error", "score_claim_until", "score_claim", "score_state"):
        op.drop_column("candidates", column)


def downgrade() -> None:
    """删除候选人评分任务和发布箱表。"""
    op.drop_index("ix_candidate_score_outbox_task_id", table_name="candidate_score_outbox")
    op.drop_table("candidate_score_outbox")
    op.drop_index("ix_candidate_score_tasks_candidate_id", table_name="candidate_score_tasks")
    op.drop_table("candidate_score_tasks")
    op.add_column(
        "candidates",
        sa.Column("score_state", sa.String(length=16), server_default="pending", nullable=False),
    )
    op.add_column("candidates", sa.Column("score_claim", sa.String(length=32), nullable=True))
    op.add_column("candidates", sa.Column("score_claim_until", sa.DateTime(), nullable=True))
    op.add_column("candidates", sa.Column("score_error", sa.String(length=200), nullable=True))
    op.create_index(
        "ix_candidate_score_queue",
        "candidates",
        ["score_state", "score_claim_until", "created_at"],
    )
