"""
@Time : 2026/11/12 10:00
@Author : yuxin
@description : 为面试邮件消费者建立持久化收件队列。
@highlights : 保留既有 Redis 扫描游标，每个 UID 唯一入库。
@problem : 降级删除队列，需先处理或导出未完成回信。
"""
from alembic import op
import sqlalchemy as sa

revision = "b4e671349c81"
down_revision = "a39d5e6f7b80"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """建立邮件收件表、去重约束及调度索引。"""
    op.create_table("mail_replies",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("mailbox", sa.String(64), nullable=False), sa.Column("validity", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False), sa.Column("application_id", sa.String(100)),
        sa.Column("message_digest", sa.String(64)), sa.Column("payload", sa.JSON()), sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False), sa.Column("token", sa.String(32)),
        sa.Column("retry_at", sa.DateTime()), sa.Column("error", sa.String(160)),
        sa.UniqueConstraint("mailbox", "validity", "uid", name="uq_mail_replies_uid"),
        sa.UniqueConstraint("mailbox", "message_digest", name="uq_mail_replies_digest"))
    op.create_index("ix_mail_reply_ready", "mail_replies", ["mailbox", "status", "id"])
    op.create_index("ix_mail_reply_sequence", "mail_replies", ["mailbox", "application_id", "id"])


def downgrade() -> None:
    """仅在所有回信已结案时移除队列，防止丢弃游标之前的待处理邮件。"""
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM mail_replies WHERE status NOT IN ('done','skipped'))")):
        raise RuntimeError("尚有未处理或待核对的回信，请先结案")
    op.drop_table("mail_replies")
