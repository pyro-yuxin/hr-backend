"""
@Time : 2026/11/06 16:00
@Author : yuxin
@description : 为页面和招聘助手统一维护候选人基础资料与流程状态。
@highlights : 在同一事务内校验权限和预期状态，复用面试官锁与预约冲突规则。
@problem : 外部日历和通知由面试服务管理，本服务只更新本地招聘状态。
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from models.candidate.model import CandidateModel, CandidateStatusEnum
from models.interview.model import (
    PENDING_SCHEDULING_STATES,
    InterviewResultEnum,
    InterviewSchedulingStatusEnum,
)
from models.user.model import UserModel
from repositories.candidate.repository import CandidateRepo
from repositories.interview.repository import InterviewRepo
from schemas.candidate.candidate_schema import (
    CandidateProfileUpdateSchema,
    CandidateUpdateStatusSchema,
)
from services.organization.positions import PositionService

_INTERVIEW_OUTCOMES = {
    CandidateStatusEnum.INTERVIEW_PASSED: InterviewResultEnum.PASSED,
    CandidateStatusEnum.INTERVIEW_REJECTED: InterviewResultEnum.FAILED,
}

_TRANSITIONS = {
    CandidateStatusEnum.APPLICATION: {
        CandidateStatusEnum.SCREENING_FAILED,
        CandidateStatusEnum.SCREENING_PASSED,
    },
    CandidateStatusEnum.SCREENING_FAILED: {
        CandidateStatusEnum.SCREENING_PASSED,
        CandidateStatusEnum.REJECTED,
    },
    CandidateStatusEnum.SCREENING_PASSED: {
        CandidateStatusEnum.WAITING_FOR_INTERVIEW,
        CandidateStatusEnum.REFUSED_INTERVIEW,
    },
    CandidateStatusEnum.WAITING_FOR_INTERVIEW: {
        *_INTERVIEW_OUTCOMES,
        CandidateStatusEnum.REFUSED_INTERVIEW,
    },
    CandidateStatusEnum.INTERVIEW_PASSED: {CandidateStatusEnum.HIRED, CandidateStatusEnum.REJECTED},
    CandidateStatusEnum.INTERVIEW_REJECTED: {CandidateStatusEnum.REJECTED},
    CandidateStatusEnum.REFUSED_INTERVIEW: {CandidateStatusEnum.REJECTED},
}


def _transition_error(
    candidate: CandidateModel, target: CandidateStatusEnum, can_manage: bool, can_evaluate: bool
) -> tuple[int, str] | None:
    """判断候选人是否可以流转到目标状态，不能流转时返回状态码和原因。"""
    if target in _INTERVIEW_OUTCOMES:
        if not can_evaluate:
            return 403, "仅本次实际面试官可以填写面试结果"
    elif not can_manage:
        return 403, "简历筛选、协调面试和跟进录用由 HR 负责"

    screening = (CandidateStatusEnum.SCREENING_PASSED, CandidateStatusEnum.SCREENING_FAILED)
    legacy_review = candidate.screened_by_id is None and candidate.status in screening
    if target not in _TRANSITIONS.get(candidate.status, ()) and not (
        legacy_review and target in screening
    ):
        return 400, "当前招聘阶段不允许变更为该状态"
    if target == CandidateStatusEnum.WAITING_FOR_INTERVIEW and candidate.screened_by_id is None:
        return 409, "请先由 HR 明确确认简历初筛，旧 AI 自动结果不能代替人工确认"
    if candidate.interviews and candidate.interviews.scheduling_status in PENDING_SCHEDULING_STATES:
        return 409, "自动排期正在执行或等待确认，请先核对日程和通知结果"
    return None


def _can_evaluate(user: UserModel, candidate: CandidateModel) -> bool:
    """判断当前用户是否可以填写这份面试记录的结果。"""
    interview = candidate.interviews
    return user.is_superuser or (
        interview is not None
        and interview.interviewer_id == user.id
        and interview.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
    )


class CandidateService:
    """统一候选人资料、状态流转的权限、事务和面试记录同步规则。"""

    @staticmethod
    async def update_profile(
        session: AsyncSession,
        user: UserModel,
        candidate_id: str,
        data: CandidateProfileUpdateSchema,
    ) -> None:
        """由 HR 在管辖范围内更正基础资料；越权抛出 403，不可见投递抛出 404。"""
        if not (user.is_superuser or user.is_hr):
            raise HTTPException(403, "只有 HR 或管理员可以编辑候选人资料")
        async with session.begin():
            # step1 : 按授权范围锁定投递，避免编辑越权或覆盖并发更新。
            candidate = await CandidateRepo(session).get_visible_by_id(
                user, candidate_id, for_update=True
            )
            if not candidate:
                raise HTTPException(404, "候选人不存在")
            if not PositionService.can_manage(user, candidate.position.department_id):
                raise HTTPException(403, "无权更正该部门的候选人资料")
            # step2 : 只更新允许人工修正的资料，邮箱、职位和简历保持不变。
            for field, value in data.model_dump(exclude_unset=True).items():
                setattr(candidate, field, value)

    @staticmethod
    def allowed_statuses(
        user: UserModel, candidate: CandidateModel, *, can_manage: bool
    ) -> list[CandidateStatusEnum]:
        """按当前员工职责返回列表操作选项，写入时在投递锁内复核相同规则。"""
        can_evaluate = _can_evaluate(user, candidate)
        return [
            target
            for target in CandidateStatusEnum
            if _transition_error(candidate, target, can_manage, can_evaluate) is None
        ]

    @staticmethod
    async def update_status(
        session: AsyncSession,
        current_user: UserModel,
        candidate_id: str,
        status_data: CandidateUpdateStatusSchema,
        *,
        expected_status: CandidateStatusEnum | None = None,
    ) -> InterviewSchedulingStatusEnum | None:
        """按操作者权限更新投递及面试记录。拒面需取消外部日程时返回待处理阶段。

        session 应尚未开启事务；expected_status 用于确认方案的并发校验。
        不可见投递抛出 404，越权抛出 403，非法流转抛出 400，状态或排期冲突抛出 409。
        """
        target = status_data.status
        async with session.begin():
            # step1 : 先锁岗位、面试官和投递，保证排期与人员改派使用同一锁序。
            repo = CandidateRepo(session)
            interview_repo = InterviewRepo(session)
            arranging = target == CandidateStatusEnum.WAITING_FOR_INTERVIEW
            scheduled_time = status_data.scheduled_time
            if arranging:
                if scheduled_time is None:
                    raise HTTPException(400, "安排面试时必须填写面试时间")
                if scheduled_time.tzinfo is None or scheduled_time <= datetime.now(
                    timezone(timedelta(hours=8))
                ):
                    raise HTTPException(400, "面试时间必须是含时区的未来时间")
                # step2 : 手动与自动排期均先锁岗位，再锁面试官和投递。
                await interview_repo.lock_position_interviewer(candidate_id)
                interviewer_id = await repo.get_visible_interviewer_id(current_user, candidate_id)
                if interviewer_id is None:
                    raise HTTPException(409, "请先由用人负责人为岗位指定面试官")
                await interview_repo.lock_interviewer(interviewer_id)
            candidate = await repo.get_visible_by_id(current_user, candidate_id, for_update=True)
            if not candidate:
                raise HTTPException(404, "候选人不存在")
            if expected_status is not None and candidate.status != expected_status:
                raise HTTPException(409, "投递状态已改变，请重新生成操作清单")
            error = _transition_error(
                candidate,
                target,
                PositionService.can_manage(current_user, candidate.position.department_id),
                _can_evaluate(current_user, candidate),
            )
            if error:
                raise HTTPException(*error)
            # step3 : 校验状态流转、人工初筛和面试反馈，拒绝过期操作覆盖最新状态。
            interview = candidate.interviews
            reason = (status_data.rejected_reason or "").strip()
            feedback = (status_data.feedback or reason).strip()
            if target in _INTERVIEW_OUTCOMES and not feedback:
                raise HTTPException(400, "填写面试结果时必须提供面试评价")
            if arranging:
                if (
                    interview.interviewer_id
                    if interview
                    and interview.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
                    else candidate.position.interviewer_id
                ) != interviewer_id:
                    raise HTTPException(409, "面试官已改变，请重新提交")
                scheduled_time = scheduled_time.astimezone(timezone(timedelta(hours=8))).replace(
                    tzinfo=None
                )
                if await interview_repo.has_overlap(interviewer_id, candidate_id, scheduled_time):
                    raise HTTPException(409, "面试官该时段已有预约")
            # step4 : 保存投递状态并同步面试记录，所有本地事实在同一事务提交。
            if target in _INTERVIEW_OUTCOMES or arranging:
                if interview is None:
                    interview = await interview_repo.create_interview(
                        {
                            "candidate_id": candidate.id,
                            "interviewer_id": candidate.position.interviewer_id,
                        }
                    )
                    candidate.interviews = interview
                if interview.scheduling_status == InterviewSchedulingStatusEnum.CALENDAR_FAILED:
                    interview.scheduling_status = None
                if arranging:
                    interview.interviewer_id = interviewer_id
                    interview.scheduled_time = scheduled_time
                interview.result = _INTERVIEW_OUTCOMES.get(target, InterviewResultEnum.PENDING)
                if target in _INTERVIEW_OUTCOMES:
                    interview.feedback = feedback
            candidate.status = target
            if target == CandidateStatusEnum.REFUSED_INTERVIEW and interview is not None:
                # step5 : 拒面只提交本地取消责任，外部日程取消交给后续恢复流程。
                if interview.calendar_event_id and interview.calendar_owner_id:
                    interview.scheduling_status = InterviewSchedulingStatusEnum.CANCEL_PENDING
                    return interview.scheduling_status
                if interview.scheduling_status == InterviewSchedulingStatusEnum.NOTIFIED:
                    interview.scheduling_status = InterviewSchedulingStatusEnum.CANCEL_MANUAL
                    return interview.scheduling_status
            if target in {
                CandidateStatusEnum.SCREENING_PASSED,
                CandidateStatusEnum.SCREENING_FAILED,
            }:
                candidate.screened_by_id = current_user.id
                candidate.screened_at = datetime.now(timezone(timedelta(hours=8))).replace(
                    tzinfo=None
                )
        return None
