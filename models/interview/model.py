"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 定义面试记录和自动排期状态。
@highlights : 记录面试结果及日程、通知的处理进度。
@problem : 无。
"""

import enum
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models import BaseModel
from models.user.model import UserModel


class InterviewResultEnum(str, enum.Enum):
    """表示面试官登记的面试结论。"""

    PENDING = "PENDING"  # 待面试官评定
    PASSED = "PASSED"  # 面试通过
    FAILED = "FAILED"  # 面试未通过


class InterviewSchedulingStatusEnum(str, enum.Enum):
    """表示面试安排处理进度。"""

    CREATING_CALENDAR = "creating_calendar"  # 正在准备或创建日程，或创建结果待核实
    CALENDAR_FAILED = "calendar_failed"  # 已确认日程未创建成功，可以重新预约
    NOTIFY_PENDING = "notify_pending"  # 日程已创建，等待发送确认邮件
    NOTIFYING = "notifying"  # 已认领发送，进程中断后需要人工核实
    NOTIFY_UNCERTAIN = "notify_uncertain"  # SMTP 未给出明确结果，禁止自动重试
    NOTIFIED = "notified"  # 确认邮件发送调用成功
    CANCEL_PENDING = "cancel_pending"  # 拒面已提交，待按事件编号取消钉钉日程
    CANCELLING = "cancelling"  # 正在取消指定日程，超时后可安全核对或重试
    CANCEL_MANUAL = "cancel_manual"  # 历史日程无标识，等待人工核对取消
    CANCELLED = "cancelled"  # 已确认外部日程取消


class InterviewProposalDeliveryEnum(str, enum.Enum):
    """表示面试邀请邮件的发送结果。"""

    SENDING = "sending"
    SENT = "sent"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


# 日程创建或通知结果尚未确认时，暂停人工变更投递阶段。
PENDING_SCHEDULING_STATES = (
    InterviewSchedulingStatusEnum.CREATING_CALENDAR,
    InterviewSchedulingStatusEnum.NOTIFY_PENDING,
    InterviewSchedulingStatusEnum.NOTIFYING,
    InterviewSchedulingStatusEnum.NOTIFY_UNCERTAIN,
)

# 尚未确认日程已取消的阶段，用于拒面后的恢复和人工核对。
OPEN_CANCELLATION_STATES = (
    InterviewSchedulingStatusEnum.CANCEL_PENDING,
    InterviewSchedulingStatusEnum.CANCELLING,
    InterviewSchedulingStatusEnum.CANCEL_MANUAL,
)


class InterviewModel(BaseModel):
    """保存一份投递的单条面试记录，分别记录面试结论及日程、通知、取消进度。"""

    __tablename__ = "interviews"
    calendar_event_id: Mapped[str | None] = mapped_column(
        String(255), comment="已创建的钉钉日程事件 ID，用于按原事件核对和取消"
    )
    calendar_owner_id: Mapped[str | None] = mapped_column(
        String(255), comment="创建该日程时面试官的钉钉 unionId，非系统用户 ID，取消时须校验原账号"
    )

    # -------------------------- 面试核心信息 --------------------------
    scheduled_time: Mapped[datetime | None] = mapped_column(
        DateTime, comment="已安排的面试开始时间（北京时间，不含时区），未安排时为空"
    )
    feedback: Mapped[str | None] = mapped_column(Text, comment="实际面试官填写的面试评价和反馈")
    result: Mapped[InterviewResultEnum | None] = mapped_column(
        Enum(InterviewResultEnum),
        comment="面试官登记的结论，允许值见 InterviewResultEnum，未记录时可为空",
    )
    # 映射既有列名，保留历史数据和数据库触发器的兼容性。
    scheduling_status: Mapped[InterviewSchedulingStatusEnum | None] = mapped_column(
        "automation_state",
        Enum(
            InterviewSchedulingStatusEnum,
            name="interviewautomationstateenum",
            native_enum=False,
            values_callable=lambda states: [state.value for state in states],
            validate_strings=True,
            length=32,
        ),
        comment="面试安排处理状态，允许值见 InterviewSchedulingStatusEnum；NULL 表示未记录处理状态",
    )

    # -------------------------- 外键关联 --------------------------
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("candidates.id"),
        unique=True,
        comment="关联的投递 ID，唯一约束保证每份投递最多一条面试记录",
    )
    interviewer_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"),
        comment="此次面试的实际面试官用户 ID，岗位后来改派时仍保留原记录",
    )

    # -------------------------- ORM 关系映射 --------------------------
    candidate: Mapped["CandidateModel"] = relationship(
        back_populates="interviews",
        doc="一对一：此次面试对应的岗位投递，与投递的 interviews 属性互相访问。",
    )
    interviewer: Mapped["UserModel"] = relationship(
        lazy="joined",
        doc="多对一：实际负责此次面试的员工，同一员工可以参与多份投递的面试。",
    )


class InterviewProposal(BaseModel):
    """保存一次邀约的版本、实际面试官、发送结果及用于关联回信的邮件编号。"""

    __tablename__ = "interview_proposals"
    __table_args__ = (UniqueConstraint("candidate_id", "version"),)
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("candidates.id"), comment="此次邀约对应的投递 ID，同一投递可有多个历史邀约版本"
    )
    version: Mapped[int] = mapped_column(
        Integer, comment="同一投递内递增的邀约版本，从 1 开始，与投递 ID 共同唯一"
    )
    interviewer_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), comment="此次邀约准备时指定的面试官 ID，用于拦截改派后的旧回信"
    )
    proposed_time: Mapped[datetime] = mapped_column(
        DateTime, comment="此次邀请建议的面试开始时间（北京时间，不含时区），尚不代表预约已确认"
    )
    message_id: Mapped[str] = mapped_column(
        String(255), unique=True, comment="邀请邮件的 Message-ID，用于将候选人回信关联到具体邀约"
    )
    delivery: Mapped[InterviewProposalDeliveryEnum] = mapped_column(
        Enum(
            InterviewProposalDeliveryEnum,
            native_enum=False,
            values_callable=lambda values: [value.value for value in values],
            validate_strings=True,
            length=16,
        ),
        nullable=False,
        comment="邀请邮件发送结果，只允许 InterviewProposalDeliveryEnum 中的值",
    )


if TYPE_CHECKING:
    from models.candidate.model import CandidateModel
