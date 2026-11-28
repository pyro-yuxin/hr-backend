"""
@Time : 2026/11/11 15:00
@Author : yuxin
@description : 允许候选人自行投递，不将员工登记为代投人。
@highlights : 仅放宽两列的非空约束，保留已有记录和外键。
@problem : 库中有自投记录时不能直接恢复非空约束。
"""
from alembic import op
import sqlalchemy as sa

revision = "ca02f450bb91"
down_revision = "a4c12e7d9051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """允许投递与附件的员工来源为空。"""
    op.alter_column("candidates", "creator_id", nullable=True)
    op.alter_column("resumes", "uploader_id", nullable=True)


def downgrade() -> None:
    """仅在所有记录已有员工来源时回滚，否则停止以保留真实来源。"""
    if op.get_bind().scalar(sa.text("select exists(select 1 from candidates where creator_id is null) "
                                    "or exists(select 1 from resumes where uploader_id is null)")):
        raise RuntimeError("已有自投记录，无法恢复员工来源非空约束")
    op.alter_column("candidates", "creator_id", nullable=False)
    op.alter_column("resumes", "uploader_id", nullable=False)
