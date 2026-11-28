"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 招聘助手请求数据
@description : 定义招聘助手的输入与待执行动作。
@highlights : 模型只能提交动作建议，执行 API 仅接收版本号，不能替换动作内容。
@problem : 无。
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AssistantMessageInput(BaseModel):
    """接收一条有长度上限的 HR 消息。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=4000)


class RenameConversation(BaseModel):
    """接收去除首尾空白后的非空会话名称。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")


class PlanVersion(BaseModel):
    """执行或取消服务端保存的具体版本，不接收任何新动作参数。"""

    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)


class ActionDraft(BaseModel):
    """表示模型提出的一笔投递操作草稿。"""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["send_invitation", "schedule_interview"] = Field(
        description="HR 确认初筛并发送邀请，或为已通过初筛的投递安排面试"
    )
    candidate_id: str = Field(min_length=1, max_length=100)
    scheduled_time: datetime | None = None

    @model_validator(mode="after")
    def check_action(self) -> "ActionDraft":
        """校验动作所需参数，录用、拒聘及面试结果由既有人工页面处理。"""
        if self.scheduled_time is None or self.scheduled_time.tzinfo is None:
            raise ValueError("面试操作须提供含时区的具体时间")
        return self
