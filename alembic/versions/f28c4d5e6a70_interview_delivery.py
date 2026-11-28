"""
@Time : 2026/11/11 21:51
@Author : yuxin
@description : 保存面试邀约版本、邮件关联及钉钉日程归属。
@highlights : 面试外部编号允许为空，既有预约继续可读；投递内版本唯一。
@problem : 升级前未记录的日程编号及邮件关联无法自动补全。
"""

from alembic import op
import sqlalchemy as sa

revision = "f28c4d5e6a70"
down_revision = "e17b3c4d5e60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增邀约历史表及外部日程标识。"""
    op.add_column("interviews", sa.Column("calendar_event_id", sa.String(255)))
    op.add_column("interviews", sa.Column("calendar_owner_id", sa.String(255)))
    # 旧自动预约没有事件编号，只登记需要核对的拒面记录，不按姓名或时间猜测远端日程。
    # 全新数据库可能在同一事务中刚添加 PENDING；按文本匹配已存在的记录。
    op.execute("""
        UPDATE interviews SET automation_state = 'cancel_manual'
        WHERE automation_state = 'notified' AND (result IS NULL OR result::text = 'PENDING')
          AND candidate_id IN (SELECT id FROM candidates WHERE status IN ('拒绝面试', '已拒绝'))
    """)
    op.create_table("interview_proposals",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("candidate_id", sa.String(100), sa.ForeignKey("candidates.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("interviewer_id", sa.String(100), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("proposed_time", sa.DateTime(), nullable=False),
        sa.Column("message_id", sa.String(255), nullable=False, unique=True),
        sa.Column("delivery", sa.String(16), nullable=False),
        sa.UniqueConstraint("candidate_id", "version"))


def downgrade() -> None:
    """删除外部编号和邀约记录；有未完成的外部操作时拒绝回滚。"""
    pending = op.get_bind().scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM interviews WHERE automation_state IN "
        "('notify_uncertain','cancel_pending','cancelling','cancel_manual'))"))
    if pending:
        raise RuntimeError("存在待核对的通知或待取消日程，请处理后回滚")
    op.execute("UPDATE interviews SET automation_state = 'notified' WHERE automation_state = 'cancelled'")
    op.drop_table("interview_proposals")
    op.drop_column("interviews", "calendar_owner_id")
    op.drop_column("interviews", "calendar_event_id")
