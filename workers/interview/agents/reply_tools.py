"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 面试回信 Agent 工具集。
@description : 将候选人的接受、改期和拒面意图转换为 Worker 面试服务调用。
@highlights : 工具只读取已验证运行上下文，不向模型开放评分、权限或初筛操作。
@problem : 工具会产生邮件、日历和招聘状态副作用，只能从已验证回信入口调用。
"""

import json
from datetime import datetime

from langchain.tools import ToolRuntime, tool

from workers.interview.agents.reply_runtime import InterviewReplyRuntime
from workers.interview.services.interview_service import BEIJING


@tool
async def get_interviewer_available_slot(runtime: ToolRuntime[InterviewReplyRuntime]) -> str:
    """查询这笔投递的面试官接下来七天可约的一小时面试时间，返回北京时间。"""
    _, interviewer = runtime.context.require_verified_reply()
    slots = await runtime.context.interviews.available_times(interviewer.id)
    return json.dumps(slots, ensure_ascii=False)


@tool
async def send_interview_email(
    interview_datetime_str: str, runtime: ToolRuntime[InterviewReplyRuntime]
) -> str:
    """向本投递的候选人发送包含建议时间的协商邮件，必须提供一个 ISO 8601 日期时间。"""
    candidate, _ = runtime.context.require_verified_reply()
    if runtime.context.before_effect:
        await runtime.context.before_effect()
    return await runtime.context.interviews.send_proposal(
        candidate,
        candidate.position.title,
        interview_datetime_str,
    )


@tool
async def confirm_interview_time(
    interview_datetime_str: str, runtime: ToolRuntime[InterviewReplyRuntime]
) -> str:
    """确认候选人同意的面试时间，创建日程和预约并通知投递方。"""
    candidate, interviewer = runtime.context.require_verified_reply()
    proposal = runtime.context.proposal
    if proposal is None:
        return "未匹配到本次回信的有效邀约，请发送新建议并等待确认。"
    try:
        chosen = datetime.fromisoformat(interview_datetime_str)
    except ValueError:
        return "请使用本次邀约所记录的时间。"
    if chosen != proposal.scheduled_time:
        return "确认时间与本次邀约不同，请先发送新的建议时间并等待候选人确认。"
    if runtime.context.before_effect:
        await runtime.context.before_effect()
    return await runtime.context.interviews.confirm_application(
        candidate,
        interviewer.id,
        candidate.position.title,
        proposal.scheduled_time.isoformat(),
        proposal_id=proposal.id,
    )


@tool
async def refuse_interview(runtime: ToolRuntime[InterviewReplyRuntime]) -> str:
    """处理候选人明确拒绝面试的回信，并结束协商阶段的投递。"""
    candidate, _ = runtime.context.require_verified_reply()
    if runtime.context.before_effect:
        await runtime.context.before_effect()
    return await runtime.context.interviews.mark_interview_refused(candidate.id)


@tool
def get_current_time() -> str:
    """返回带时区的当前北京时间，供解析候选人邮件中的相对日期。"""
    return datetime.now(BEIJING).isoformat(timespec="seconds")
