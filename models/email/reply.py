"""
@Time : 2026/11/12 10:00
@Author : yuxin
@description : 保存面试回信的收件身份、投递顺序和处理进度。
@highlights : 邮箱、UIDVALIDITY、UID 唯一；登记序号用于跨批次及邮箱重建后的投递排序。
@problem : 邮件发送结果无法确定时保留记录等待核对。
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import JSON, BigInteger, Index, Integer, String, UniqueConstraint
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.orm import Mapped, mapped_column

from models import Base


class ReplyStatus(StrEnum):
    """单封回信从收取、执行业务到完成或人工核对的状态。"""

    PENDING = "pending"  # 等待领取，或只读处理失败后等待重试
    RUNNING = "running"  # 已领取，尚未开始可能产生业务副作用的操作
    ACTING = "acting"  # 即将或已经发信、写入状态或操作日程，中断后须核对
    DONE = "done"  # 业务处理完成，已清除正文
    SKIPPED = "skipped"  # 不符合处理条件或为重复邮件，已跳过
    REVIEW = "review"  # 重试耗尽或外部操作结果待核对，保留正文供人工处理


class MailReply(Base):
    """记录候选人回信及其处理状态。"""

    __tablename__ = "mail_replies"
    __table_args__ = (
        UniqueConstraint("mailbox", "validity", "uid", name="uq_mail_replies_uid"),
        UniqueConstraint("mailbox", "message_digest", name="uq_mail_replies_digest"),
        Index("ix_mail_reply_ready", "mailbox", "status", "id"),
        Index("ix_mail_reply_sequence", "mailbox", "application_id", "id"),
    )
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        comment="自增登记序号，同一投递按此顺序处理回信，不依赖邮件日期",
    )
    mailbox: Mapped[str] = mapped_column(
        String(64), comment="IMAP 服务器、账号及文件夹的 SHA-256，隔离不同收件邮箱的队列"
    )
    validity: Mapped[int] = mapped_column(
        BigInteger, comment="IMAP UIDVALIDITY，与邮箱标识和 UID 共同确定一封收件"
    )
    uid: Mapped[int] = mapped_column(
        BigInteger, comment="当前 UIDVALIDITY 下的邮件 UID，用于重复扫描时去重"
    )
    message_digest: Mapped[str | None] = mapped_column(
        String(64), comment="含 Message-ID 的回信信封摘要，用于邮箱重建后的跨 UID 去重"
    )
    application_id: Mapped[str | None] = mapped_column(
        String(100), comment="回信关联的投递 ID，用于同一投递串行处理；非外键，无法识别时为空"
    )
    payload: Mapped[dict[str, str | list[str]] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="回信发件人、正文及邮件关联信息；完成或跳过后清空，待核对时保留",
    )
    status: Mapped[ReplyStatus] = mapped_column(
        SQLAlchemyEnum(
            ReplyStatus,
            native_enum=False,
            length=16,
            validate_strings=True,
            values_callable=lambda statuses: [status.value for status in statuses],
        ),
        nullable=False,
        comment="回信处理阶段，只允许 ReplyStatus 中定义的值",
    )
    attempts: Mapped[int] = mapped_column(
        default=0, comment="已记录的处理失败次数，用于限制尚未产生副作用的任务重试"
    )
    token: Mapped[str | None] = mapped_column(
        String(32), comment="本次领取的唯一执行标识，旧任务不能凭失效标识提交结果"
    )
    retry_at: Mapped[datetime | None] = mapped_column(
        comment="下次允许重试的 UTC 时间（不含时区），为空表示无需等待"
    )
    error: Mapped[str | None] = mapped_column(
        String(160), comment="安全的失败或人工核对原因，不保存供应商原始响应及凭据"
    )
