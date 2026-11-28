"""
@Time : 2026/11/14 10:00
@Author : yuxin
@module : 按操作者权限批量查询面试与回信的统一进度。
@description : 按操作者权限批量查询面试与回信的统一进度。
@highlights : 读取既有业务表，以固定查询次数汇总有限投递，不依赖模型描述或聊天历史。
@problem : 各查询为当前数据库事务中的快照；调用方管理会话和事务。
"""

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from models.user.model import UserModel, UserStatus
from repositories.interview.progress import InterviewProgressRepo
from schemas.interview.progress_schema import (
    AppointmentProgress,
    InterviewProgress,
    InvitationProgress,
    MailReplyProgress,
)


async def get_interview_progress(
    session: AsyncSession,
    actor: UserModel,
    candidate_ids: list[str],
) -> dict[str, InterviewProgress]:
    """返回最多 100 笔授权投递的进度；停用用户抛出 403，任一不可见投递抛出 404。

    借用当前会话，不提交事务，不读取邮件正文、发件人、令牌和内部错误。
    """
    if actor.status != UserStatus.ACTIVE:
        raise HTTPException(403, "账号已停用")
    # step1 : 去重投递 ID 并限制批量大小，避免重复计算和一次读取过多数据。
    ids = list(dict.fromkeys(candidate_ids))
    if len(ids) > 100:
        raise ValueError("面试进度单批最多查询 100 笔投递")
    if not ids:
        return {}
    repo = InterviewProgressRepo(session)
    # step2 : 先按操作者权限核对所有投递，任何一个不可见或不存在都拒绝整批请求。
    candidates = await repo.visible_candidates(actor, ids)
    if len(candidates) != len(ids):
        raise HTTPException(404, "部分投递不存在或不在授权范围内")
    # step3 : 先为每个投递建立基础结果，确保没有邀请、预约或回信时也能返回完整记录。
    result = {row.id: InterviewProgress(candidate_status=row.status) for row in candidates}

    # step4 : 批量补充每个投递最新一版面试邀请，保留发送失败或结果不确定的真实状态。
    for row in await repo.latest_proposals(ids):
        result[row.candidate_id].latest_invitation = InvitationProgress(
            version=row.version,
            delivery=row.delivery,
            proposed_time=row.proposed_time,
        )
    # step5 : 批量补充面试预约时间及日程、确认通知的处理状态。
    for row in await repo.appointments(ids):
        result[row.candidate_id].appointment = AppointmentProgress(
            scheduled_time=row.scheduled_time,
            automation_state=row.scheduling_status,
        )

    # step6 : 聚合每个投递的回信数量，并附上最新一封回信的处理状态。
    for row in await repo.reply_counts(ids):
        result[row.application_id].replies = MailReplyProgress(
            latest_status=row.status,
            pending_count=row.pending_count,
            processing_count=row.processing_count,
            review_count=row.review_count,
        )
    # step7 : 返回按投递 ID 索引的只读进度快照，不直接作为执行授权依据。
    return result
