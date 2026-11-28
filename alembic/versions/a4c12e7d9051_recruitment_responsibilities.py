"""
@Time : 2026/11/10 17:00
@Author : yuxin
@description : 区分用人需求负责人、HR 发布人及明确指定的面试官。
@highlights : 保留历史岗位和实际面试分配，初筛状态改为人工决策语义，旧待确认清单失效。
@problem : 历史岗位人员需明确补齐；回滚会移除新增职责与确认字段，不恢复旧清单执行权限。
"""

from alembic import op
import sqlalchemy as sa

revision = "a4c12e7d9051"
down_revision = "90d04f1b3c20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增岗位职责字段，保留既有发布记录，取消可被旧权限快照执行的清单。"""
    op.add_column("users", sa.Column("is_hiring_manager", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.alter_column("users", "is_hiring_manager", server_default=None)
    for name in ("hiring_manager_id", "interviewer_id", "publisher_id"):
        op.add_column("positions", sa.Column(name, sa.String(100), nullable=True))
        op.create_foreign_key(f"fk_positions_{name}_users", "positions", "users", [name], ["id"])
    op.add_column("positions", sa.Column("publication_status", sa.String(16), nullable=False, server_default="published"))
    op.alter_column("positions", "publication_status", server_default=None)
    # 历史创建人只作为历史发布来源保留，不推断其为用人负责人或面试官。
    op.execute("UPDATE positions SET publisher_id = creator_id")
    op.add_column("candidates", sa.Column("screened_by_id", sa.String(100), nullable=True))
    op.create_foreign_key("fk_candidates_screened_by_id_users", "candidates", "users", ["screened_by_id"], ["id"])
    op.add_column("candidates", sa.Column("screened_at", sa.DateTime(), nullable=True))
    op.execute("ALTER TYPE candidatestatusenum RENAME VALUE 'AI筛选成功' TO '初筛通过'")
    op.execute("ALTER TYPE candidatestatusenum RENAME VALUE 'AI筛选失败' TO '初筛未通过'")
    op.execute("UPDATE assistant_action_plans SET status = 'cancelled' WHERE status = 'pending'")
    op.execute("UPDATE assistant_action_plans SET status = 'needs_review' WHERE status = 'executing'")


def downgrade() -> None:
    """恢复原有字段与枚举名称；清单继续保持失效或需人工核对状态。"""
    op.execute("ALTER TYPE candidatestatusenum RENAME VALUE '初筛通过' TO 'AI筛选成功'")
    op.execute("ALTER TYPE candidatestatusenum RENAME VALUE '初筛未通过' TO 'AI筛选失败'")
    op.drop_column("positions", "publication_status")
    op.drop_column("candidates", "screened_at")
    op.drop_constraint("fk_candidates_screened_by_id_users", "candidates", type_="foreignkey")
    op.drop_column("candidates", "screened_by_id")
    for name in ("publisher_id", "interviewer_id", "hiring_manager_id"):
        op.drop_constraint(f"fk_positions_{name}_users", "positions", type_="foreignkey")
        op.drop_column("positions", name)
    op.drop_column("users", "is_hiring_manager")
