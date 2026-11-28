"""
@Time : 2026/11/04 10:57
@Author : yuxin
@module : 面试回信 Worker 的预约与邀约服务。
@description : 为回信 Agent 提供可约时间查询、邀约发送、日程确认和拒面处理。
@highlights : 事务内锁定投递与面试官，事务外调用钉钉和 SMTP，并持久化每个外部阶段。
@problem : 日历或邮件结果不确定时禁止自动重放，必须保留状态供人工核对。
"""

import asyncio
import smtplib
from datetime import datetime, time, timedelta, timezone
from email.utils import make_msgid

import httpx
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from models import AsyncSessionFactory
from models.candidate.model import CandidateStatusEnum
from models.interview.model import (
    InterviewProposal,
    InterviewProposalDeliveryEnum,
    InterviewResultEnum,
    InterviewSchedulingStatusEnum,
)
from repositories.candidate.repository import CandidateRepo
from repositories.interview.repository import INTERVIEW_LENGTH, InterviewRepo
from repositories.user.repository import UserRepo
from schemas.candidate.candidate_schema import (
    CandidateSchema,
)
from services.common.cache import HRCache
from services.dingtalk.service import DingTalkHttp
from settings import settings
from utils.common.dates_util import datetime_to_iso8601_beijing, iso8601_to_datetime_beijing
from utils.email.interview_mail_util import interview_email_content, send_application_email
from utils.email.mailbox_util import MailNotSubmitted

BEIJING = timezone(timedelta(hours=8))
INTERVIEW_WINDOWS = ((time(9), time(12)), (time(14), time(18)))
MAIL_REJECTED = (
    MailNotSubmitted,
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPDataError,
)


def _beijing_now() -> datetime:
    """返回数据库约定的无时区北京时间。"""
    return datetime.now(BEIJING).replace(tzinfo=None)


class InterviewCalendarLoginError(ValueError):
    """表示面试官无法使用钉钉日历的登录错误。"""


class InterviewService:
    """为同一工作流查询面试时段、发送邀约、确认预约和记录拒面。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        cache: HRCache,
        sessions: sessionmaker[AsyncSession] = AsyncSessionFactory,
    ) -> None:
        self._calendar = DingTalkHttp(client)
        self._cache = cache
        self._sessions = sessions

    async def send_proposal(self, candidate: CandidateSchema, title: str, time_string: str) -> str:
        """发送一个未来时段的邀请；相同投递和时段在七天协商窗口内只尝试一次。"""
        # step1 : 校验建议时间并在缓存中抢占同一投递、同一时段的发送资格。
        proposed = iso8601_to_datetime_beijing(time_string)
        if proposed <= datetime.now(BEIJING):
            return "建议时间已过去，请重新选择。"
        proposed_iso = proposed.isoformat()
        if not await self._cache.reserve_proposal(candidate.id, proposed_iso):
            return "该投递相同时段的邀请已经处理，请等待答复或人工核对送达情况。"
        try:
            # step2 : 在投递和岗位锁内重查初筛、面试官及历史邀约，生成不可变邀约记录。
            proposal = await self._prepare_proposal(candidate, proposed)
        except BaseException:
            await self._cache.release_proposal(candidate.id, proposed_iso)
            raise
        if proposal is None:
            await self._cache.release_proposal(candidate.id, proposed_iso)
            return "初筛、面试官或邀约已变化，请刷新核对。"
        try:
            # step3 : 事务外发送邮件，避免 SMTP 延迟占用数据库事务。
            subject, body = interview_email_content(candidate, title, proposed_iso)
            await send_application_email(
                candidate,
                f"{subject} [邀约:{proposal.version}]",
                body,
                message_id=proposal.message_id,
            )
        except MAIL_REJECTED:
            # step4 : 明确拒绝可以安全重试，释放发送占用并记录 rejected。
            await self._finish_proposal(proposal.id, InterviewProposalDeliveryEnum.REJECTED)
            await self._cache.release_proposal(candidate.id, proposed_iso)
            raise
        except Exception:
            # step5 : 超时或未知异常可能已送达，记录 uncertain，禁止自动重发。
            await self._finish_proposal(proposal.id, InterviewProposalDeliveryEnum.UNCERTAIN)
            logger.error("投递 {} 的协商邀请发送结果不确定，请人工核对", candidate.id)
            raise
        # step6 : SMTP 明确成功后记录 sent，并等待候选人回信。
        await self._finish_proposal(proposal.id, InterviewProposalDeliveryEnum.SENT)
        return "面试邀请已发送，请等待候选人回复。"

    async def _prepare_proposal(
        self, candidate: CandidateSchema, proposed: datetime
    ) -> InterviewProposal | None:
        """在投递锁内分配单调递增版本，返回已提交的待发邀约；状态过期或重复则返回 None。"""
        async with self._sessions.begin() as session:
            repo = InterviewRepo(session)
            assigned = await repo.lock_position_interviewer(candidate.id)
            status = await CandidateRepo(session).lock_status(candidate.id, screened_only=True)
            interviewer = candidate.position.interviewer
            if (
                status != CandidateStatusEnum.SCREENING_PASSED
                or not interviewer
                or interviewer.id != assigned
            ):
                return None
            last = await repo.latest_proposal(candidate.id, include_rejected=True)
            local = proposed.replace(tzinfo=None)
            if (
                last
                and last.delivery != InterviewProposalDeliveryEnum.REJECTED
                and last.proposed_time == local
                and last.interviewer_id == assigned
            ):
                return None
            proposal = InterviewProposal(
                candidate_id=candidate.id,
                interviewer_id=assigned,
                version=last.version + 1 if last else 1,
                proposed_time=local,
                delivery=InterviewProposalDeliveryEnum.SENDING,
                message_id=make_msgid(domain=settings.EMAIL_BOT_EMAIL.rsplit("@", 1)[-1]),
            )
            return await repo.save(proposal)

    async def _finish_proposal(
        self, proposal_id: str, delivery: InterviewProposalDeliveryEnum
    ) -> None:
        """保存本次 SMTP 提交结果并更新对应邀约版本。"""
        async with self._sessions.begin() as session:
            await InterviewRepo(session).set_proposal_delivery(proposal_id, delivery)

    async def _get_dingding_credentials(self, user_id: str) -> tuple[str, str]:
        """返回面试官绑定身份和有效访问令牌，旧缓存或临期令牌在锁内更新一次。"""
        async with self._sessions() as session:
            ding_user = await UserRepo(session).get_dingding_user(user_id)
            if ding_user is None:
                raise InterviewCalendarLoginError("尚未绑定钉钉")
            union_id = ding_user.union_id
        token_info = await self._cache.get_dingtalk_info(user_id)
        if token_info is None:
            raise InterviewCalendarLoginError("钉钉授权已过期")
        if token_info.union_id == union_id and token_info.access_valid:
            return union_id, token_info.access_token
        async with self._cache.dingtalk_token_lock(user_id):
            # 等锁期间其他进程可能已刷新或重新绑定，不能继续使用之前读到的刷新令牌。
            token_info = await self._cache.get_dingtalk_info(user_id)
            if token_info is None or token_info.union_id not in (None, union_id):
                raise InterviewCalendarLoginError("钉钉授权已过期或绑定已变更")
            if not token_info.access_valid:
                token_info = await self._calendar.refresh_access_token(token_info)
                token_info.union_id = union_id
                await self._cache.set_dingtalk_info(token_info)
            return union_id, token_info.access_token

    async def available_times(self, user_id: str) -> list[tuple[str, str]]:
        """查询面试官从明天开始七天的空闲时段，返回带北京时间偏移的起止时间。"""
        # step1 : 计算查询窗口并取得面试官有效的钉钉授权。
        start = datetime.combine(
            datetime.now(BEIJING).date() + timedelta(days=1), time.min, BEIJING
        )
        union_id, token = await self._get_dingding_credentials(user_id)
        # step2 : 合并钉钉日程和本地已预约时段，形成统一的占用区间。
        events = await self._calendar.get_calendar_list(
            union_id, token, start, start + timedelta(days=7)
        )
        local_start = start.replace(tzinfo=None)
        async with self._sessions() as session:
            appointments = await InterviewRepo(session).list_occupied_times(
                user_id, local_start - INTERVIEW_LENGTH, local_start + timedelta(days=7)
            )
            busy = self.busy_times(events) + [
                (slot, slot + INTERVIEW_LENGTH) for slot in appointments
            ]
        slots = self.find_available_slot(busy, start_date=start)
        return [
            (datetime_to_iso8601_beijing(left), datetime_to_iso8601_beijing(right))
            for left, right in slots
        ]

    async def _reserve(
        self,
        candidate_id: str,
        interviewer_id: str,
        local_time: datetime,
        *,
        proposal_id: str | None = None,
    ) -> InterviewSchedulingStatusEnum | str:
        """锁定面试官和投递，返回可执行阶段枚举或阻止原因；重试复用已有阶段。"""
        async with self._sessions.begin() as session:
            repo = InterviewRepo(session)
            assigned_id = await repo.lock_position_interviewer(candidate_id)
            await repo.lock_interviewer(interviewer_id)
            status = await CandidateRepo(session).lock_status(candidate_id, screened_only=True)
            existing = await repo.get_by_candidate_id(candidate_id)
            if proposal_id is not None:
                latest = await repo.latest_proposal(candidate_id)
                if (
                    latest is None
                    or latest.id != proposal_id
                    or latest.delivery != InterviewProposalDeliveryEnum.SENT
                    or latest.interviewer_id != interviewer_id
                    or latest.proposed_time != local_time
                ):
                    return "此回信对应的邀约已变更，请按最新邀请重新确认。"

            # step1 : 校验回信邀约、投递阶段和已有面试记录，拒绝过期或重复确认。
            if (
                existing
                and existing.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
            ):
                if (
                    existing.scheduled_time != local_time
                    or existing.interviewer_id != interviewer_id
                ):
                    return "本投递已有其他预约，请人工核对。"
                if (
                    existing.scheduling_status == InterviewSchedulingStatusEnum.NOTIFY_PENDING
                    and status == CandidateStatusEnum.WAITING_FOR_INTERVIEW
                ):
                    return InterviewSchedulingStatusEnum.NOTIFY_PENDING
                if existing.scheduling_status in (
                    InterviewSchedulingStatusEnum.CREATING_CALENDAR,
                    InterviewSchedulingStatusEnum.NOTIFYING,
                    InterviewSchedulingStatusEnum.NOTIFY_UNCERTAIN,
                ):
                    return "上次外部操作结果尚未确认，请人工核对，勿重复执行。"
                return "该投递已有面试记录。"
            if status != CandidateStatusEnum.SCREENING_PASSED:
                return "当前投递的状态不允许自动预约。"
            # step2 : 以岗位当前指定的面试官为准，并检查本地时间冲突。
            if interviewer_id != assigned_id:
                return "面试官已改变，请重新查询空闲时段并确认。"
            if await repo.has_overlap(interviewer_id, candidate_id, local_time):
                return "面试官该时段已有预约，请另选时间。"

            # step3 : 创建或更新本地面试记录，先写入 creating_calendar 再调用外部日历。
            if existing is None:
                existing = await repo.create_interview(
                    {"candidate_id": candidate_id, "interviewer_id": interviewer_id}
                )
            existing.interviewer_id = interviewer_id
            existing.scheduled_time = local_time
            existing.result = InterviewResultEnum.PENDING
            existing.scheduling_status = InterviewSchedulingStatusEnum.CREATING_CALENDAR
            return InterviewSchedulingStatusEnum.CREATING_CALENDAR

    async def _advance(
        self,
        candidate_id: str,
        expected: InterviewSchedulingStatusEnum,
        target: InterviewSchedulingStatusEnum,
        *,
        claim_version: datetime | None = None,
        created_event: tuple[str, str] | None = None,
    ) -> datetime | None:
        """原子推进外部操作并返回面试记录版本。认领已过期或阶段改变时返回 None。"""
        async with self._sessions.begin() as session:
            candidates = CandidateRepo(session)
            status = await candidates.lock_status(candidate_id)
            if (
                expected == InterviewSchedulingStatusEnum.NOTIFY_PENDING
                and target == InterviewSchedulingStatusEnum.NOTIFYING
                and status != CandidateStatusEnum.WAITING_FOR_INTERVIEW
            ):
                return None

            version = await InterviewRepo(session).advance_state(
                candidate_id,
                expected,
                target,
                claim_version=claim_version,
                created_event=created_event,
            )

            if (
                version is not None
                and target == InterviewSchedulingStatusEnum.NOTIFY_PENDING
                and expected == InterviewSchedulingStatusEnum.CREATING_CALENDAR
            ):
                # 日程创建成功后推进已由 HR 确认通过的投递，并检查是否被其他操作改变。
                if not await candidates.advance_to_interview(candidate_id):
                    raise ValueError("投递状态已被人工变更，请核对已创建的日程")
            return version

    async def confirm_application(
        self,
        candidate: CandidateSchema,
        interviewer_id: str,
        title: str,
        time_string: str,
        *,
        proposal_id: str | None = None,
    ) -> str:
        """为指定投递预约面试并发送确认；不确定的外部写入交给人工核对，禁止盲目重试。"""
        # step1 : 校验未来时间，并在短事务内锁定投递、面试官和预约阶段。
        start_time = iso8601_to_datetime_beijing(time_string)
        # .replace(tzinfo=None) 去掉时区
        start = start_time.replace(tzinfo=None)
        if start_time <= datetime.now(BEIJING):
            return "无法确认已过去的面试时间。"

        phase = await self._reserve(candidate.id, interviewer_id, start, proposal_id=proposal_id)

        if phase == InterviewSchedulingStatusEnum.CREATING_CALENDAR:
            # step2 : 查询外部日历并创建事件；未知结果保留 creating_calendar 供人工核对。
            posting = False
            try:
                union_id, token = await self._get_dingding_credentials(interviewer_id)
                end = start_time + INTERVIEW_LENGTH
                events = await self._calendar.get_calendar_list(union_id, token, start_time, end)
                if any(
                    left < end.replace(tzinfo=None) and right > start
                    for left, right in self.busy_times(events)
                ):
                    await self._advance(
                        candidate.id,
                        InterviewSchedulingStatusEnum.CREATING_CALENDAR,
                        InterviewSchedulingStatusEnum.CALENDAR_FAILED,
                    )
                    return "面试官该时段已被占用，请重新协商。"
                posting = True
                event = await self._calendar.create_calendar(
                    union_id, token, f"面试安排：{title} - {candidate.name}", start_time, end
                )
                event_id = event.get("id")
                if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
                    raise ValueError("创建回执缺少可保存的事件编号")
            except Exception as exc:
                # 仅在确定未发起 POST、或收到明确拒绝时开放重试。超时和 5xx 可能已在对方落库。
                rejected = (
                    isinstance(exc, httpx.HTTPStatusError)
                    and 400 <= exc.response.status_code < 500
                    and exc.response.status_code != 408
                )
                if not posting or rejected:
                    await self._advance(
                        candidate.id,
                        InterviewSchedulingStatusEnum.CREATING_CALENDAR,
                        InterviewSchedulingStatusEnum.CALENDAR_FAILED,
                    )
                    return "钉钉日程未创建，请检查授权或重新选择时段。"
                logger.error("投递 {} 的日程写入结果不确定，需人工核对", candidate.id)
                return "日程写入结果不确定，需人工核对。"
            if not await self._advance(
                candidate.id,
                InterviewSchedulingStatusEnum.CREATING_CALENDAR,
                InterviewSchedulingStatusEnum.NOTIFY_PENDING,
                created_event=(union_id, event_id),
            ):
                return "预约状态已变化，请人工核对。"
        elif phase != InterviewSchedulingStatusEnum.NOTIFY_PENDING:
            return phase
        # step3 : 认领通知发送权，确保同一预约只有一个任务发送确认邮件。
        version = await self._advance(
            candidate.id,
            InterviewSchedulingStatusEnum.NOTIFY_PENDING,
            InterviewSchedulingStatusEnum.NOTIFYING,
        )
        if version is None:
            return "已由其他任务处理该预约通知。"
        return await self._send_claimed_notification(candidate, title, start_time, version)

    async def _send_claimed_notification(
        self,
        candidate: CandidateSchema,
        title: str,
        start_time: datetime,
        version: datetime,
    ) -> str:
        """使用已认领的面试时间发确认信，保留明确拒收和不确定送达的不同恢复路径。"""
        # step1 : 在限定时间内发送确认邮件，并按异常类型区分可重试和需核对结果。
        try:
            subject, body = interview_email_content(
                candidate, title, start_time.isoformat(), confirmed=True
            )
            async with asyncio.timeout(settings.INTERVIEW_NOTIFICATION_TIMEOUT):
                await send_application_email(candidate, subject, body)
        except MAIL_REJECTED:
            target = InterviewSchedulingStatusEnum.NOTIFY_PENDING
            receipt = "面试已预约，邮件被明确拒绝，请检查邮箱后重试通知。"
        except Exception:
            logger.error("投递 {} 的预约已创建，但确认邮件送达情况不确定，需人工核对", candidate.id)
            target = InterviewSchedulingStatusEnum.NOTIFY_UNCERTAIN
            receipt = "面试已预约，邮件送达情况需人工核对。"
        else:
            target = InterviewSchedulingStatusEnum.NOTIFIED
            receipt = "面试日程已创建，投递状态已更新，确认邮件已发送。"
        # step2 : 只有认领版本仍有效时才推进通知状态，避免旧任务覆盖新处理结果。
        if not await self._advance(
            candidate.id, InterviewSchedulingStatusEnum.NOTIFYING, target, claim_version=version
        ):
            return "通知状态已变化，请刷新核对结果。"
        return receipt

    async def mark_interview_refused(self, candidate_id: str) -> str:
        """按已核实的投递编号记录候选人拒面，返回处理结果或阻止状态变更的原因。"""
        async with self._sessions.begin() as session:
            # step1 : 与预约操作串行检查状态，避免已预约后又被旧回信覆盖。
            current = await CandidateRepo(session).lock_status(candidate_id)
            if current != CandidateStatusEnum.SCREENING_PASSED:
                return "当前不在面试协商阶段，未更改状态。"
            interview = await InterviewRepo(session).get_by_candidate_id(candidate_id)
            if (
                interview is not None
                and interview.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
            ):
                return "该投递已有预约操作，请人工处理。"
            await CandidateRepo(session).update_candidate_status(
                candidate_id, CandidateStatusEnum.REFUSED_INTERVIEW
            )
        # step2 : 本地拒面提交成功，后续日程取消由恢复流程继续处理。
        return "已将本投递标记为拒绝面试。"

    @staticmethod
    def find_available_slot(
        busy_slots: list[tuple[datetime, datetime]],
        hour_interval: float = 1.0,
        start_date: datetime | None = None,
        max_days_to_search: int = 7,
    ) -> list[tuple[datetime, datetime]]:
        """从指定日期（默认明天）起，在工作窗口内返回完整的面试时段。时长非正时抛出 ValueError。"""
        duration = timedelta(hours=hour_interval)
        if duration <= timedelta(0):
            raise ValueError("面试时长必须大于零")
        first_day = (
            start_date.date()
            if start_date is not None
            else _beijing_now().date() + timedelta(days=1)
        )
        busy = sorted(
            (min(start, end), max(start, end)) for start, end in busy_slots if start != end
        )
        available = []
        for offset in range(max_days_to_search):
            day = first_day + timedelta(days=offset)
            for opening, closing in INTERVIEW_WINDOWS:
                cursor = datetime.combine(day, opening)
                window_end = datetime.combine(day, closing)
                # 以关窗时间作为最后一个边界，尾部空档和冲突前的空档按相同方式处理。
                conflicts = [
                    (start, end) for start, end in busy if start < window_end and end > cursor
                ]
                conflicts.append((window_end, window_end))
                for start, end in conflicts:
                    while start - cursor >= duration:
                        available.append((cursor, cursor + duration))
                        cursor += duration
                    cursor = max(cursor, end)
        return available

    @staticmethod
    def busy_times(events: list[dict]) -> list[tuple[datetime, datetime]]:
        """将钉钉日程（含全天日程）转换为排期使用的北京时间区间，忽略已取消日程。"""
        slots = []
        for event in events:
            if event.get("status") == "cancelled":
                continue
            start = event["start"]
            end = event["end"]
            slots.append(
                (
                    iso8601_to_datetime_beijing(start.get("dateTime") or start["date"]).replace(
                        tzinfo=None
                    ),
                    iso8601_to_datetime_beijing(end.get("dateTime") or end["date"]).replace(
                        tzinfo=None
                    ),
                )
            )
        return slots
