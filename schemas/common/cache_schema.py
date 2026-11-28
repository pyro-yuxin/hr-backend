"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 定义注册邀请、钉钉令牌和简历解析任务的缓存数据。
@highlights : 缓存结构显式校验，解析任务记录带时区的截止时间。
@problem : 缓存过期后不提供任务历史。
"""

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel

from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.user.user_schema import UserInviteSchema


class InviteInfoSchema(UserInviteSchema):
    """保存管理员签发的注册邀请，包含邮箱、角色、所属部门及 HR 管辖范围。"""

    invite_code: str


class DingTalkTokenInfoSchema(BaseModel):
    """缓存指定员工的钉钉访问令牌和刷新令牌。"""

    access_token: str
    refresh_token: str
    user_id: str
    union_id: str | None = None
    access_expires_at: AwareDatetime | None = None

    @property
    def access_valid(self) -> bool:
        """留出请求时间；旧缓存缺少到期时间时按需刷新。"""
        return self.access_expires_at is not None and self.access_expires_at > datetime.now(
            UTC
        ) + timedelta(seconds=30)


class TaskInfoSchema(BaseModel):
    """简历解析进度；截止时间用于识别进程中断后遗留的运行状态。"""

    task_id: str
    resume_id: str
    status: Literal["running", "done", "failed"]
    deadline: AwareDatetime  # 带时区的类型，普通datetime不带时区
    result: AgentCandidateSchema | None = None
    error: str | None = None
