"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 定义候选人管理接口数据。
@highlights : 组织投递、资料编辑和状态更新的数据结构。
@problem : 无。
"""

from datetime import datetime
from typing import Literal

from pydantic import UUID4, AliasChoices, BaseModel, ConfigDict, Field, field_validator

from models.candidate.model import CandidateStatusEnum, GenderEnum
from models.interview.model import InterviewResultEnum, InterviewSchedulingStatusEnum
from schemas.interview.progress_schema import InterviewProgress
from schemas.organization.position_schema import PositionSchema, RecruitmentMemberSchema
from schemas.resume.sections_schema import ResumeSectionsSchema
from schemas.user.user_schema import UserSchema
from utils.validation.candidate_validation_util import (
    validate_candidate_email,
    validate_candidate_name,
)


# ================================ 简历 ======================================
class ResumeSchema(BaseModel):
    id: str = Field(..., description="简历ID")
    file_path: str = Field(..., description="OSS 简历文件名")
    uploader: UserSchema | None = Field(..., description="上传员工，候选人自投为空")

    model_config = ConfigDict(from_attributes=True)


class ResumeUploadRespSchema(BaseModel):
    """上传成功后返回已保存的简历，失败统一使用 HTTP 错误响应。"""

    resume: ResumeSchema = Field(description="简历信息")


class ResumeParseSchema(BaseModel):
    resume_id: str


# =============================== 候选人 =====================================
class InterviewSummarySchema(BaseModel):
    """展示已分配面试官、预约时间及真实面试反馈。"""

    model_config = ConfigDict(from_attributes=True)
    interviewer_id: str
    interviewer: RecruitmentMemberSchema | None = None
    scheduled_time: datetime | None = None
    # 接口沿用原字段名，从 ORM 的面试安排处理状态读取。
    automation_state: InterviewSchedulingStatusEnum | None = Field(
        default=None,
        validation_alias=AliasChoices("scheduling_status", "automation_state"),
        description="面试安排处理状态，包含日程创建、确认通知和日程取消进度",
    )
    updated_at: datetime | None = None
    result: InterviewResultEnum | None = None
    feedback: str | None = None


class InterviewNotificationRecovery(BaseModel):
    """针对用户看到的面试记录版本重发通知或登记人工核对结论。"""

    action: Literal["resend", "verified_delivered", "verified_unsent"]
    expected_version: datetime


class InterviewCancellationRecovery(BaseModel):
    """按所见记录版本重试取消，或登记已在对应面试官日历核实的取消结果。"""

    action: Literal["retry", "verified_cancelled"]
    expected_version: datetime


class ReplyProposal(BaseModel):
    """从已发送邀约记录取得的本次回信确认依据。"""

    id: str
    scheduled_time: datetime


class CandidateSchema(ResumeSectionsSchema):
    id: str = Field(..., description="候选人ID")
    name: str = Field(..., description="候选人姓名")
    email: str = Field(..., description="候选人邮箱")
    gender: GenderEnum = Field(GenderEnum.UNKNOWN, description="候选人性别")
    birthday: str | None = Field(
        None, description="候选人出生日期，如果只有年份，那么就把日期设置为1月1日"
    )
    phone_number: str | None = Field(None, description="候选人电话")
    status: CandidateStatusEnum = Field(description="候选人状态")
    screened_by_id: str | None = Field(
        None, description="实际确认初筛的 HR；为空时旧的自动初筛结果需要 HR 复核"
    )
    screened_at: datetime | None = Field(None, description="HR 确认简历初筛的北京时间")

    position: PositionSchema = Field(..., description="候选人申请的职位信息")
    resume: ResumeSchema = Field(..., description="候选人的简历信息")
    creator: UserSchema | None = Field(..., description="录入员工，候选人自投为空")
    interviews: InterviewSummarySchema | None = Field(None, description="已安排的面试及反馈")
    interview_progress: InterviewProgress | None = Field(
        None, description="邀约、预约与回信处理的统一事实快照"
    )

    model_config = ConfigDict(from_attributes=True)


class CandidateCreateSchema(ResumeSectionsSchema):
    submission_id: UUID4 | None = Field(None, description="本次内部录入的提交编号；重试沿用原编号")
    name: str = Field(..., description="候选人姓名")
    email: str = Field(..., description="候选人邮箱")
    gender: GenderEnum = Field(GenderEnum.UNKNOWN, description="候选人性别")
    birthday: str | None = Field(
        None, description="候选人出生日期，如果只有年份，那么就把日期设置为1月1日"
    )
    phone_number: str | None = Field(None, description="候选人电话")

    position_id: str = Field(..., description="候选人申请职位ID")
    resume_id: str = Field(..., description="候选人的简历ID")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """校验手动填写或 OCR 回填的姓名，格式错误时阻止创建。"""
        return validate_candidate_name(value)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        """校验邮箱格式，避免绕过前端提交无效地址。"""
        return validate_candidate_email(value)


class CandidateListItemSchema(CandidateSchema):
    """表示候选人列表中的一项及当前员工可执行的操作。"""

    can_manage: bool = False
    allowed_statuses: list[CandidateStatusEnum] = Field(default_factory=list)


class CandidateListRespSchema(BaseModel):
    candidates: list[CandidateListItemSchema]
    total: int


class CandidateProfileUpdateSchema(BaseModel):
    """更正投递的基础资料，保留原有职位、简历与邮件归属。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=50)
    gender: GenderEnum = GenderEnum.UNKNOWN
    birthday: str | None = Field(None, max_length=20)
    phone_number: str | None = Field(None, max_length=20)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """与创建入口共用姓名校验，避免存入 OCR 段落。"""
        return validate_candidate_name(value)

    @field_validator("birthday", "phone_number")
    @classmethod
    def normalize_optional(cls, value: str | None) -> str | None:
        """把空白可选字段统一存为 null。"""
        return value or None


class CandidateUpdateStatusSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: CandidateStatusEnum = Field(..., description="候选人新状态")
    scheduled_time: datetime | None = Field(
        None, description="如果候选人状态改为待面试，那么要创建一条新的面试记录"
    )
    rejected_reason: str | None = Field(None, description="如果状态改为面试失败，要给一个拒绝理由")
    feedback: str | None = Field(
        None, max_length=10000, description="面试官填写的面试评价，通过和未通过均需填写"
    )
