"""
@Time : 2026/11/14 22:15
@Author : yuxin
@module : 提供候选人查询、资料更正、流程更新和面试恢复接口。
@description : 提供候选人查询、资料更正、流程更新和面试恢复接口。
@highlights : 复用业务服务校验权限与状态，详情附带统一面试进度。
@problem : 外部操作的确定结果以业务服务回执为准。
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from dependencies.common.resources import get_session_factory, get_session_instance
from dependencies.user.auth import get_current_user, get_hr_or_super_user
from models.candidate.model import CandidateStatusEnum
from models.user.model import UserModel
from repositories.candidate.repository import CandidateRepo, CandidateScoreRepo
from router.candidate.scoring import router as candidate_scoring_router
from router.resume.routes import router as resume_router
from schemas.candidate.candidate_schema import (
    CandidateCreateSchema,
    CandidateListItemSchema,
    CandidateListRespSchema,
    CandidateProfileUpdateSchema,
    CandidateUpdateStatusSchema,
    InterviewCancellationRecovery,
    InterviewNotificationRecovery,
)
from schemas.common.response_schema import ResponseSchema
from services.candidate.entry import save_internal_application
from services.candidate.screening import CandidateScreeningService
from services.candidate.service import CandidateService
from services.interview.progress import get_interview_progress
from services.organization.positions import PositionService
from settings import settings

router = APIRouter(prefix="/candidate", tags=["candidate"])
router.include_router(resume_router)
router.include_router(candidate_scoring_router)


@router.post(
    "/create",
    summary="创建候选人",
    response_model=ResponseSchema,
)
async def create_candidate(
    candidate_data: CandidateCreateSchema,
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_hr_or_super_user),
) -> ResponseSchema:
    """为首次录入登记投递及评分；同一操作者重试已提交表单时返回原成功回执。"""
    await save_internal_application(session, current_user, candidate_data)
    return ResponseSchema()


@router.get("/list", summary="获取候选人列表", response_model=CandidateListRespSchema)
async def get_candidate_list(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    position_id: str | None = None,
    status: CandidateStatusEnum | None = None,
    candidate_id: str | None = None,
    keyword: str = Query("", max_length=100),
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_current_user),
) -> CandidateListRespSchema:
    """分页返回可见投递、面试进度及当前员工能执行的操作。"""
    async with session.begin():
        # step1 : 按当前用户的授权范围和页面筛选条件查询一页候选人，并取得分页总数。
        candidates, total = await CandidateRepo(session).get_candidate_list(
            current_user, page, size, position_id, status, candidate_id, keyword=keyword
        )
        # step2 : 用本页真实投递 ID 批量读取面试邀请、预约和邮件回复进度，避免逐个候选人查询。
        progress = await get_interview_progress(
            session, current_user, [candidate.id for candidate in candidates]
        )
        details = []
        for candidate in candidates:
            # step3 : 将候选人基础资料转换为响应模型，并附加进度及当前操作者可执行的操作。
            item = CandidateListItemSchema.model_validate(candidate)
            item.interview_progress = progress[candidate.id]
            item.can_manage = PositionService.can_manage(
                current_user, candidate.position.department_id
            )
            item.allowed_statuses = CandidateService.allowed_statuses(
                current_user, candidate, can_manage=item.can_manage
            )
            details.append(item)
        # step4 : 返回本页候选人和总数，供前端继续分页查询。
        return CandidateListRespSchema(candidates=details, total=total)


@router.patch("/{candidate_id}/status", summary="更改候选人状态")
async def update_candidate_status(
    candidate_id: str,
    status_data: CandidateUpdateStatusSchema,
    request: Request,
    sessions: sessionmaker[AsyncSession] = Depends(get_session_factory),
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_current_user),
):
    """复用候选人服务校验权限并更新投递状态及关联面试记录。"""
    if status_data.status == CandidateStatusEnum.SCREENING_PASSED:
        if status_data.scheduled_time is None:
            raise HTTPException(400, "确认初筛通过时请选择面试邀请的建议时间")
        receipt = await CandidateScreeningService(
            request.app.state.assistant.interviews, sessions
        ).approve_and_invite(
            current_user,
            candidate_id,
            status_data.scheduled_time,
        )
        return {"result": "success", "invitation_message": receipt}
    cancellation = await CandidateService.update_status(
        session, current_user, candidate_id, status_data
    )
    if cancellation is not None:
        receipt = await request.app.state.assistant.interviews.recover_cancellation(
            current_user.id, candidate_id
        )
        return {"result": "success", "cancellation_message": receipt}
    return ResponseSchema()


@router.get("/ai-score", summary="获取候选人AI评分")
async def get_candidate_ai_score(
    candidate_id: str,
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_current_user),
):
    async with session.begin():
        if not await CandidateRepo(session).get_visible_by_id(current_user, candidate_id):
            raise HTTPException(404, "候选人不存在")
        score = await CandidateScoreRepo(session).get_by_candidate_id(candidate_id)
        if not score:
            raise HTTPException(404, "候选人的AI评分不存在")
        return {
            "ai_score": score,
            "recommended_pass": score.overall_score > settings.CANDIDATE_SCORE_THRESHOLD,
            "score_threshold": settings.CANDIDATE_SCORE_THRESHOLD,
            "requires_hr_confirmation": True,
        }


@router.patch(
    "/{candidate_id}/profile", summary="更正候选人基础资料", response_model=ResponseSchema
)
async def update_candidate_profile(
    candidate_id: str,
    data: CandidateProfileUpdateSchema,
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_hr_or_super_user),
) -> ResponseSchema:
    """校验招聘权限后更正姓名、性别、生日和电话，保留既有流程与回信归属。"""
    await CandidateService.update_profile(session, current_user, candidate_id, data)
    return ResponseSchema()


@router.post("/{candidate_id}/interview/notification", summary="重发或核对已预约面试的确认通知")
async def recover_interview_notification(
    candidate_id: str,
    command: InterviewNotificationRecovery,
    request: Request,
    current_user: UserModel = Depends(get_hr_or_super_user),
) -> dict[str, str]:
    """按记录版本处理通知，返回处理回执；重复操作或过期页面返回 409。"""
    result = await request.app.state.assistant.interviews.recover_notification(
        current_user.id, candidate_id, command
    )
    return {"message": result}


@router.post("/{candidate_id}/interview/cancellation", summary="重试取消日程或登记人工核对结果")
async def recover_interview_cancellation(
    candidate_id: str,
    command: InterviewCancellationRecovery,
    request: Request,
    current_user: UserModel = Depends(get_hr_or_super_user),
) -> dict[str, str]:
    """处理已拒面投递的原日程，返回回执；过期版本返回 409，越权请求返回 403 或 404。"""
    receipt = await request.app.state.assistant.interviews.recover_cancellation(
        current_user.id, candidate_id, command
    )
    return {"message": receipt}
