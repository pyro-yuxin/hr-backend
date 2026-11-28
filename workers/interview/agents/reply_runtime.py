"""
@Time : 2026/11/14 10:00
@Author : yuxin
@module : 面试回信 Agent 运行上下文。
@description : 保存单封回信对应的候选人、面试官、邀约和副作用确认回调。
@highlights : 每次处理回信重新注入可信业务对象，检查点只保存对话消息。
@problem : 上下文必须由收件服务完成发件人、投递和邀约校验后创建。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from schemas.candidate.candidate_schema import CandidateSchema, ReplyProposal
from schemas.user.user_schema import UserSchema
from workers.interview.services.interview_service import InterviewService


@dataclass(frozen=True)
class InterviewReplyRuntime:
    """提供面试回信 Agent 运行期间共用的业务服务。"""

    interviews: InterviewService
    before_effect: Callable[[], Awaitable[None]] | None = None
    candidate: CandidateSchema | None = None
    interviewer: UserSchema | None = None
    proposal: ReplyProposal | None = None
    from_verified_reply: bool = False

    def require_verified_reply(self) -> tuple[CandidateSchema, UserSchema]:
        """返回本次校验的投递和面试官；未授权上下文抛出 PermissionError，禁止工具执行。"""
        if not self.from_verified_reply or self.candidate is None or self.interviewer is None:
            raise PermissionError("面试协商工具仅允许已验证的邮件入口调用")
        return self.candidate, self.interviewer
