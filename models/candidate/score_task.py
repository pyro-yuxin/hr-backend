"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分任务和发布箱数据模型。
@description : 保存评分任务状态和待发布 Kafka 消息。
@highlights : 评分任务与 Outbox 在同一数据库事务内创建，避免候选人已保存但评分消息丢失。
@problem : 评分结果不保留历史版本，仅更新当前候选人的评分建议。
"""

import enum
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.orm import Mapped, mapped_column

from models import BaseModel


class CandidateScoreTaskStatus(str, enum.Enum):
    """表示候选人评分任务状态。"""

    PENDING = "pending"
    QUEUED = "queued"
    WAITING_FOR_RESUME = "waiting_for_resume"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    DEAD = "dead"


class CandidateScoreTaskModel(BaseModel):
    """保存一份候选人当前评分任务。"""

    __tablename__ = "candidate_score_tasks"

    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("candidates.id"), unique=True, index=True, comment="候选人投递 ID"
    )
    resume_id: Mapped[str] = mapped_column(
        ForeignKey("resumes.id"), nullable=False, comment="评分使用的简历 ID"
    )
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="评分截止时间")
    status: Mapped[CandidateScoreTaskStatus] = mapped_column(
        SQLAlchemyEnum(
            CandidateScoreTaskStatus,
            native_enum=False,
            length=24,
            values_callable=lambda values: [value.value for value in values],
        ),
        default=CandidateScoreTaskStatus.PENDING,
        nullable=False,
        comment="评分任务状态",
    )
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="评分执行次数")
    error: Mapped[str | None] = mapped_column(String(500), comment="最近一次评分错误")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="开始评分时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, comment="评分结束时间")


class CandidateScoreOutboxModel(BaseModel):
    """保存待发布的候选人评分 Kafka 消息。"""

    __tablename__ = "candidate_score_outbox"

    task_id: Mapped[str] = mapped_column(
        ForeignKey("candidate_score_tasks.id"), unique=True, index=True, comment="评分任务 ID"
    )
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, comment="Kafka 消息体")
    status: Mapped[str] = mapped_column(
        String(16), default="pending", nullable=False, comment="发布箱状态"
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="发布尝试次数")
    available_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="下次可领取时间")
    published_at: Mapped[datetime | None] = mapped_column(DateTime, comment="成功发布时间")
    error: Mapped[str | None] = mapped_column(String(500), comment="最近一次发布错误")
