"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人当前评分唯一约束迁移。
@description : 确保每个候选人只保存一份当前 AI 评分结果。
@highlights : 升级前保留每个候选人最新创建的评分记录，再建立唯一索引。
@problem : 历史重复评分只保留最新记录，旧评分记录不会继续展示。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261106_candidate_score_unique"
down_revision: str | Sequence[str] | None = "20261106_candidate_score"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """清理历史重复评分并建立候选人唯一索引。"""
    op.execute(
        """
        DELETE FROM candidate_ai_scores older
        USING candidate_ai_scores newer
        WHERE older.candidate_id = newer.candidate_id
          AND (
              older.created_at < newer.created_at
              OR (
                  older.created_at = newer.created_at
                  AND older.id < newer.id
              )
          )
        """
    )
    op.create_index(
        "ix_candidate_ai_scores_candidate_id",
        "candidate_ai_scores",
        ["candidate_id"],
        unique=True,
    )


def downgrade() -> None:
    """删除候选人评分唯一索引。"""
    op.drop_index("ix_candidate_ai_scores_candidate_id", table_name="candidate_ai_scores")
