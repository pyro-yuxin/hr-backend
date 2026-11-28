"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 招聘助手数据模型
@description : 保存招聘助手的用户会话及待执行、已执行的操作清单。
@highlights : 会话归属独立于投递；清单保存不可变操作快照与逐项结果。
@problem : 外部操作结果不确定时保留核对状态，不自动重放。
"""

import enum
from datetime import datetime

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from models import BaseModel


class AssistantPlanStatus(str, enum.Enum):
    """助手操作清单的整体状态，包含查询时计算的过期状态。"""

    PENDING = "pending"  # 等待 HR 执行
    EXECUTING = "executing"  # 正在逐项执行
    CANCELLED = "cancelled"  # 已取消，或被新清单替代
    EXPIRED = "expired"  # 尚未执行且已过期，查询时计算
    NEEDS_REVIEW = "needs_review"  # 外部操作结果待人工核对
    COMPLETED = "completed"  # 所有操作均成功
    PARTIAL_FAILED = "partial_failed"  # 存在失败或未执行的操作


class AssistantActionStatus(str, enum.Enum):
    """操作清单中单项动作的执行状态，按字符串值保存到 JSON。"""

    PENDING = "pending"  # 等待执行
    RUNNING = "running"  # 执行中，尚未确认结果
    SUCCEEDED = "succeeded"  # 执行成功
    FAILED = "failed"  # 执行失败
    UNCERTAIN = "uncertain"  # 结果不确定，须人工核对
    SKIPPED = "skipped"  # 执行中断后未再运行


class AssistantConversation(BaseModel):
    """保存一名 HR 或管理员的独立对话，通过运行租约防止消息并发覆盖。"""

    __tablename__ = "assistant_conversations"

    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True, comment="创建并拥有此会话的 HR 或管理员 ID"
    )
    title: Mapped[str] = mapped_column(String(100), default="新对话", comment="会话标题")
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="会话逻辑删除的北京时间，空值表示未删除，记录仍保留"
    )
    messages: Mapped[list[dict]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        default=list,
        comment="完整用户及助手消息，包含候选人引用和清单编号；生成摘要后仍保留原文",
    )
    memory_checkpoint_id: Mapped[str | None] = mapped_column(
        String(64), comment="最近一次通过权限与租约复核的 LangGraph 会话检查点"
    )
    run_token: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="本轮对话的唯一运行标识，防止旧任务覆盖新结果"
    )
    run_until: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="本轮对话占用会话的截止时间（北京时间），结束后清空"
    )


class AssistantActionPlan(BaseModel):
    """绑定会话及具体操作快照的确认单，执行进度逐项提交。"""

    __tablename__ = "assistant_action_plans"

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("assistant_conversations.id"), index=True, comment="生成此操作清单的会话 ID"
    )
    version: Mapped[int] = mapped_column(
        Integer, default=1, comment="确认或取消时校验的快照版本，当前每份新清单固定为 1"
    )
    status: Mapped[AssistantPlanStatus] = mapped_column(
        Enum(
            AssistantPlanStatus,
            native_enum=False,
            values_callable=lambda statuses: [status.value for status in statuses],
            validate_strings=True,
            length=32,
        ),
        default=AssistantPlanStatus.PENDING,
        comment="操作清单整体状态，允许值见 AssistantPlanStatus",
    )
    actions: Mapped[list[dict]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        comment="动作快照及逐项结果，含投递、面试时间和邮件内容；单项状态见 AssistantActionStatus",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime, comment="清单允许被执行的截止时间（北京时间），到期须重新生成"
    )
    execution_token: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="本次清单执行的唯一标识，更新逐项结果时校验执行权"
    )
    execution_until: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="清单执行租约的到期时间（北京时间），用于识别中断任务"
    )
