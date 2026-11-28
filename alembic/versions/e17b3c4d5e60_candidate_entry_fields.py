"""
@Time : 2026/11/11 21:50
@Author : yuxin
@description : 保存候选人最高学历和内部录入请求的原始摘要。
@highlights : 两个字段均允许为空，已有投递及公开投递继续使用原有编号。
@problem : 旧版本未保存的最高学历与提交摘要无法回填。
"""
from alembic import op
import sqlalchemy as sa

revision = "e17b3c4d5e60"
down_revision = "b4f20b87c9a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """为新增投递保留最高学历和重试时用于核对内容的摘要。"""
    op.add_column("candidates", sa.Column("highest_education", sa.String(100), nullable=True))
    op.add_column("candidates", sa.Column("submission_fingerprint", sa.String(64), nullable=True))


def downgrade() -> None:
    """删除本次新增字段，其他候选人资料和历史编号继续保留。"""
    op.drop_column("candidates", "submission_fingerprint")
    op.drop_column("candidates", "highest_education")
