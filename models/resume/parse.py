"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析任务和发布箱数据模型。
@description : 保存当前简历解析任务、最新结构化结果及待发布 Kafka 消息。
@highlights : 任务与 Outbox 在同一数据库事务内写入，避免数据库成功而消息丢失。
@problem : 只保留每份简历的当前解析结果，不保存历史版本。
"""

import enum
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.orm import Mapped, mapped_column

from models import BaseModel


class ResumeParseStatus(str, enum.Enum):
    """表示简历解析任务当前状态。"""

    PENDING = "pending"
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD = "dead"


class ResumeParseOutboxStatus(str, enum.Enum):
    """表示解析消息发布箱当前状态。"""

    PENDING = "pending"
    PROCESSING = "processing"
    PUBLISHED = "published"


class ResumeParseTaskModel(BaseModel):
    """保存一份简历当前解析任务及最新解析结果。"""

    __tablename__ = "resume_parse_tasks"

    resume_id: Mapped[str] = mapped_column(
        ForeignKey("resumes.id"), unique=True, index=True, comment="待解析的简历 ID"
    )
    file_path: Mapped[str] = mapped_column(String(255), nullable=False, comment="解析时使用的 PDF OSS 对象名")
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="本次解析截止时间")
    status: Mapped[ResumeParseStatus] = mapped_column(
        SQLAlchemyEnum(
            ResumeParseStatus,
            native_enum=False,
            length=16,
            values_callable=lambda values: [value.value for value in values],
        ),
        default=ResumeParseStatus.PENDING,
        nullable=False,
        comment="当前解析任务状态",
    )
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="已执行次数")
    error: Mapped[str | None] = mapped_column(String(500), comment="最近一次安全错误")
    result: Mapped[dict | None] = mapped_column(JSON, comment="最新结构化简历结果")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="开始处理时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, comment="结束时间")


class ResumeParseOutboxModel(BaseModel):
    """保存待发布的简历解析 Kafka 消息。"""

    __tablename__ = "resume_parse_outbox"

    task_id: Mapped[str] = mapped_column(
        ForeignKey("resume_parse_tasks.id"), unique=True, index=True, comment="解析任务 ID"
    )
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, comment="Kafka 消息体")
    status: Mapped[ResumeParseOutboxStatus] = mapped_column(
        SQLAlchemyEnum(
            ResumeParseOutboxStatus,
            native_enum=False,
            length=16,
            values_callable=lambda values: [value.value for value in values],
        ),
        default=ResumeParseOutboxStatus.PENDING,
        nullable=False,
        comment="发布箱状态",
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="发布尝试次数")
    available_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="下次可领取时间")
    published_at: Mapped[datetime | None] = mapped_column(DateTime, comment="成功发布时间")
    error: Mapped[str | None] = mapped_column(String(500), comment="最近一次发布错误")
