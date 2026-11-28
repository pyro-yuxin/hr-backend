"""
@Time : 2026/11/11 22:00
@Author : yuxin
@module : 候选人评分任务接口。
@description : 查询评分进度并允许授权 HR 重新提交失败的评分任务。
@highlights : 评分状态从独立任务表读取，手动重试只重置当前任务和 Outbox。
@problem : 评分结果只保存当前版本，不保留历史评分记录。
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user, get_hr_or_super_user
from models.candidate.model import CandidateStatusEnum
from models.candidate.score_task import CandidateScoreTaskStatus
from models.user.model import UserModel, UserStatus
from repositories.candidate.repository import CandidateRepo
from repositories.candidate.score_task import CandidateScoreTaskRepo
from repositories.user.repository import UserRepo
from schemas.candidate.score_task_schema import CandidateScoreProgressState
from services.organization.positions import PositionService

router = APIRouter()


class ScoreProgress(BaseModel):
    """表示评分进度、用户可见错误和补算权限。"""

    state: CandidateScoreProgressState
    error: str | None
    can_retry: bool


def _state(task_status: CandidateScoreTaskStatus) -> CandidateScoreProgressState:
    """将持久化评分任务状态转换为接口状态。"""
    return {
        CandidateScoreTaskStatus.PENDING: CandidateScoreProgressState.PENDING,
        CandidateScoreTaskStatus.QUEUED: CandidateScoreProgressState.PENDING,
        CandidateScoreTaskStatus.WAITING_FOR_RESUME: CandidateScoreProgressState.PENDING,
        CandidateScoreTaskStatus.PROCESSING: CandidateScoreProgressState.RUNNING,
        CandidateScoreTaskStatus.SUCCEEDED: CandidateScoreProgressState.COMPLETED,
        CandidateScoreTaskStatus.FAILED: CandidateScoreProgressState.FAILED,
        CandidateScoreTaskStatus.DEAD: CandidateScoreProgressState.FAILED,
        CandidateScoreTaskStatus.SKIPPED: CandidateScoreProgressState.SKIPPED,
    }[task_status]


def _progress(task_status: CandidateScoreTaskStatus, error: str | None, can_retry: bool) -> ScoreProgress:
    """创建评分进度响应。"""
    return ScoreProgress(state=_state(task_status), error=error, can_retry=can_retry)


@router.get("/{candidate_id}/scoring", summary="查看投递的 AI 评分进度")
async def get_score_progress(
    candidate_id: str,
    user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ScoreProgress:
    """按当前账号的投递可见范围返回评分进度。"""
    async with session.begin():
        candidate = await CandidateRepo(session).get_visible_by_id(user, candidate_id)
        if candidate is None:
            raise HTTPException(404, "候选人不存在")
        task = await CandidateScoreTaskRepo(session).get_by_candidate_id(candidate_id)
        if task is None:
            raise HTTPException(404, "评分任务不存在")
        can_retry = task.status in {
            CandidateScoreTaskStatus.FAILED,
            CandidateScoreTaskStatus.DEAD,
        } and PositionService.can_manage(user, candidate.position.department_id)
        return _progress(task.status, task.error, can_retry)


@router.post("/{candidate_id}/scoring/retry", summary="将失败的评分任务重新排队")
async def retry_score(
    candidate_id: str,
    user: UserModel = Depends(get_hr_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ScoreProgress:
    """由管辖 HR 或管理员重新提交失败的评分任务。"""
    async with session.begin():
        actor = await UserRepo(session).get_by_id(user.id, for_share=True)
        if actor is None or actor.status != UserStatus.ACTIVE:
            raise HTTPException(403, "当前账号不可用")
        candidate = await CandidateRepo(session).get_visible_by_id(
            actor, candidate_id, for_update=True
        )
        if candidate is None:
            raise HTTPException(404, "候选人不存在")
        if not PositionService.can_manage(actor, candidate.position.department_id):
            raise HTTPException(403, "无权为该部门补算评分")
        task = await CandidateScoreTaskRepo(session).get_by_candidate_id(candidate_id)
        if task is None:
            raise HTTPException(404, "评分任务不存在")
        if candidate.status != CandidateStatusEnum.APPLICATION:
            raise HTTPException(409, "该投递已离开待初筛阶段")
        if task.status in {CandidateScoreTaskStatus.FAILED, CandidateScoreTaskStatus.DEAD}:
            await CandidateScoreTaskRepo(session).retry(task.id)
        can_retry = task.status in {
            CandidateScoreTaskStatus.FAILED,
            CandidateScoreTaskStatus.DEAD,
        }
        return _progress(task.status, task.error, can_retry)
