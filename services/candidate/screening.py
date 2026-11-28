"""
@Time : 2026/11/10 17:00
@Author : yuxin
@module : 在 HR 明确确认后通过简历初筛并发送面试协商邀请。
@description : 在 HR 明确确认后通过简历初筛并发送面试协商邀请。
@highlights : 先核实授权、人员和可约时段，短事务提交筛选结果，再借用面试服务发信。
@problem : 筛选提交后发信仍可能失败或结果不确定，回执会明确保留筛选结果，禁止盲目重发。
"""

from datetime import datetime

import httpx
from fastapi import HTTPException
from loguru import logger
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from models import AsyncSessionFactory
from models.candidate.model import CandidateStatusEnum
from models.interview.model import (
    PENDING_SCHEDULING_STATES,
    InterviewSchedulingStatusEnum,
)
from models.user.model import UserModel, UserStatus
from repositories.candidate.repository import CandidateRepo
from repositories.interview.repository import INTERVIEW_LENGTH
from repositories.user.repository import UserRepo
from schemas.candidate.candidate_schema import CandidateSchema, CandidateUpdateStatusSchema
from services.candidate.service import CandidateService
from services.interview.service import (
    BEIJING,
    MAIL_REJECTED,
    InterviewCalendarLoginError,
    InterviewService,
)
from services.organization.positions import PositionService


class CandidateScreeningService:
    """负责 HR 确认简历初筛、校验面试时间并发送面试邀请。"""

    def __init__(
        self,
        interviews: InterviewService,
        sessions: sessionmaker[AsyncSession] = AsyncSessionFactory,
    ) -> None:
        self._interviews = interviews
        self._sessions = sessions

    async def approve_and_invite(
        self, actor: UserModel, candidate_id: str, proposed_time: datetime
    ) -> str:
        """核实 HR 权限后确认筛选及建议时间，发送邮件并返回包含真实发信结果的回执。"""
        # step1 : 先校验时间格式和未来性，避免无效请求访问数据库或日历服务。
        if proposed_time.tzinfo is None or proposed_time <= datetime.now(BEIJING):
            raise HTTPException(400, "邀请时间须为含时区的未来时间")

        # step2 : 在一个短事务内完成权限、投递状态、面试官和邮件快照校验。
        async with self._sessions.begin() as session:
            actor = await UserRepo(session).get_by_id(actor.id)
            if (
                not actor
                or actor.status != UserStatus.ACTIVE
                or not (actor.is_hr or actor.is_superuser)
            ):
                raise HTTPException(403, "只有在职 HR 或管理员可以确认简历筛选")
            repository = CandidateRepo(session)
            candidate = await repository.get_visible_for_action(actor, candidate_id)
            if not candidate:
                raise HTTPException(404, "候选人不存在")
            if not PositionService.can_manage(actor, candidate.position.department_id):
                raise HTTPException(403, "无权确认该部门的简历初筛")
            previous = candidate.status
            if previous not in {
                CandidateStatusEnum.APPLICATION,
                CandidateStatusEnum.SCREENING_FAILED,
                CandidateStatusEnum.SCREENING_PASSED,
            }:
                raise HTTPException(409, "该投递已进入后续阶段，不能重新发送筛选邀请")
            if (
                candidate.interviews
                and candidate.interviews.scheduling_status in PENDING_SCHEDULING_STATES
            ):
                raise HTTPException(409, "已有排期或通知操作待确认，请先核对结果，勿重复发送邀请")

            interview = candidate.interviews
            uses_assigned_interviewer = bool(
                interview
                and interview.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
            )
            interviewer = (
                interview.interviewer
                if uses_assigned_interviewer
                else candidate.position.interviewer
            )
            if not interviewer or interviewer.status != UserStatus.ACTIVE:
                raise HTTPException(409, "请先由用人负责人指定有效面试官")
            if not uses_assigned_interviewer and not interviewer.can_access_system:
                raise HTTPException(409, "请先由用人负责人指定有效面试官")
            interviewer_id = interviewer.id
            interviewer_name = interviewer.realname or interviewer.username
            application = CandidateSchema.model_validate(candidate)

        # step3 : 查询面试官日历，并确认建议时间仍完整落在可约时段内。
        try:
            slots = await self._interviews.available_times(interviewer_id)
        except InterviewCalendarLoginError as exc:
            raise HTTPException(
                409,
                f"面试官「{interviewer_name}」{exc}。请面试官在「个人设置 → 安全」完成钉钉授权后再发送邀请。",
            ) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise HTTPException(
                    409,
                    f"无法读取面试官「{interviewer_name}」的钉钉日历。请核对账号授权及应用的日历读取权限。",
                ) from exc
            raise HTTPException(502, "钉钉日历服务返回异常，邀请尚未发送，请稍后重试。") from exc
        except (httpx.RequestError, RedisError, TimeoutError) as exc:
            raise HTTPException(503, "暂时无法查询面试官日历，邀请尚未发送，请稍后重试。") from exc

        if not any(
            datetime.fromisoformat(left) <= proposed_time
            and proposed_time + INTERVIEW_LENGTH <= datetime.fromisoformat(right)
            for left, right in slots
        ):
            raise HTTPException(409, "建议时段已不可约，请重新选择")

        # step4 : 先提交初筛通过，再调用外部邮件服务，避免外部失败回滚可信业务事实。
        if previous != CandidateStatusEnum.SCREENING_PASSED or application.screened_by_id is None:
            async with self._sessions() as session:
                await CandidateService.update_status(
                    session,
                    actor,
                    candidate_id,
                    CandidateUpdateStatusSchema(status=CandidateStatusEnum.SCREENING_PASSED),
                    expected_status=previous,
                )

        # step5 : 发送邮件，将明确拒绝、成功和不确定结果分别返回，禁止不确定结果自动重发。
        try:
            result = await self._interviews.send_proposal(
                application, application.position.title, proposed_time.isoformat()
            )
        except MAIL_REJECTED:
            return "初筛已通过；邀请未发送，邮件服务器明确拒绝，请检查邮箱后重新准备邀请。"
        except Exception:
            logger.error("投递 {} 的初筛已通过，邀请发送结果待核实", candidate_id)
            return "初筛已通过，但邀请发送结果未能确认，请核对发件箱后处理，勿重复提交。"
        return "初筛已通过；" + result
