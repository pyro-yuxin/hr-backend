"""
@Time : 2026/11/11 22:00
@Author : yuxin
@description : 存储投递评分进度及可恢复的任务租约。
@highlights : 已有分数标记为完成，历史缺失分数保留给 HR 按需补算。
@problem : 降级会清除队列状态，保留已经保存的评分。
"""

from alembic import op
import sqlalchemy as sa

revision = "a39d5e6f7b80"
down_revision = "f28c4d5e6a70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """标记历史投递并创建队列索引，新投递默认待评。"""
    op.add_column("candidates", sa.Column("score_state", sa.String(16), nullable=False, server_default="pending"))
    op.add_column("candidates", sa.Column("score_claim", sa.String(32)))
    op.add_column("candidates", sa.Column("score_claim_until", sa.DateTime()))
    op.add_column("candidates", sa.Column("score_error", sa.String(200)))
    op.execute("""
        UPDATE candidates SET score_state = CASE
          WHEN EXISTS (SELECT 1 FROM candidate_ai_scores s WHERE s.candidate_id = candidates.id) THEN 'completed'
          WHEN status = '已投递' THEN 'failed' ELSE 'skipped' END
    """)
    op.execute("UPDATE candidates SET score_error = '历史投递尚无评分，可按需补算' WHERE score_state = 'failed'")
    op.create_index("ix_candidate_score_queue", "candidates", ["score_state", "score_claim_until", "created_at"])


def downgrade() -> None:
    """删除评分队列字段和索引。"""
    op.drop_index("ix_candidate_score_queue", table_name="candidates")
    for column in ("score_error", "score_claim_until", "score_claim", "score_state"):
        op.drop_column("candidates", column)
