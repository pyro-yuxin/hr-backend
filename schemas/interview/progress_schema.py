"""
@Time : 2026/11/14 10:00
@Author : yuxin
@description : 定义页面与招聘助手共用的面试处理结果视图。
@highlights : 分开表达投递、邀约、预约与收件处理状态，不暴露邮件正文和执行凭据。
@problem : 结果为查询时快照，回信处理完成不等于预约成功。
"""

from datetime import datetime

from pydantic import BaseModel, Field

from models.candidate.model import CandidateStatusEnum
from models.email.reply import ReplyStatus
from models.interview.model import (
    InterviewProposalDeliveryEnum,
    InterviewSchedulingStatusEnum,
)


class InvitationProgress(BaseModel):
    """最近一次邀约尝试的真实发送状态与建议时间。"""

    version: int
    delivery: InterviewProposalDeliveryEnum
    proposed_time: datetime


class AppointmentProgress(BaseModel):
    """表示预约、日历和确认通知的处理进度。"""

    scheduled_time: datetime | None
    automation_state: InterviewSchedulingStatusEnum | None = Field(
        description="面试安排处理状态，包含日程创建、确认通知和日程取消进度"
    )


class MailReplyProgress(BaseModel):
    """表示当前投递的回信处理进度。"""

    latest_status: ReplyStatus | None = None
    pending_count: int = 0
    processing_count: int = 0
    review_count: int = 0
    note: str = "回信处理完成不代表预约成功，请结合投递状态和预约记录判断。"


class InterviewProgress(BaseModel):
    """各入口共用的只读事实，不能作为执行授权或直接重试的依据。"""

    candidate_status: CandidateStatusEnum
    latest_invitation: InvitationProgress | None = None
    appointment: AppointmentProgress | None = None
    replies: MailReplyProgress = Field(default_factory=MailReplyProgress)
    timezone: str = "Asia/Shanghai"
