"""
@Time : 2026/11/03 16:59
@Author : yuxin
@module : 面试回信收件校验与任务调度。
@description : 解析邮箱回信、核对投递和邀约身份，并将可信回信交给 Agent 处理。
@highlights : 以 IMAP UID 批量登记邮件，按投递保持回信顺序，并限制并发处理数量。
@problem : 缺少投递关联信息或超过重试次数的回信不会自动推进，需要人工处理。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from email.utils import getaddresses
from functools import partial
from typing import Protocol

from loguru import logger

from models import AsyncSessionFactory
from models.candidate.model import CandidateStatusEnum
from models.interview.model import InterviewProposalDeliveryEnum, InterviewSchedulingStatusEnum
from models.user.model import UserStatus
from repositories.candidate.repository import CandidateRepo
from repositories.interview.repository import InterviewRepo
from repositories.user.repository import UserRepo
from schemas.candidate.candidate_schema import CandidateSchema, ReplyProposal
from schemas.user.user_schema import UserSchema
from settings import settings
from utils.cache.redis_util import RedisUtil
from utils.email.imap_util import ImapClient
from utils.email.interview_mail_util import subject_application_id
from utils.email.parser_util import decode_header_value, extract_body
from workers.interview.services.interview_service import BEIJING
from workers.interview.services.reply_queue import MailReplyQueue, ReplyMessage, ReplyTask


class ReplyHandler(Protocol):
    """定义处理已通过业务校验的候选人回信的调用接口。"""

    async def __call__(
        self,
        candidate: CandidateSchema,
        interviewer: UserSchema,
        body: str,
        proposal: ReplyProposal | None,
        *,
        before_effect: Callable[[], Awaitable[None]],
        message_id: str,
    ) -> None: ...


async def read_reply(uid: int, imap: ImapClient) -> ReplyMessage | None:
    """读取一封回信并提取后续业务需要的字段。"""
    # step1 : 读取邮件并提取主题、发件人和正文。
    raw = await imap.fetch_reply(uid)
    if raw is None:
        return None

    subject = decode_header_value(raw.get("Subject"))
    application_id = subject_application_id(subject)
    senders = getaddresses(raw.get_all("From", []))
    if not application_id or len(senders) != 1:
        return None
    body = extract_body(raw)
    if not body or len(body) > settings.EMAIL_REPLY_MAX_BODY_CHARS:
        return None

    # step2 : 保存邀约关联信息，后续处理阶段会核对当前仍有效的邀约。
    return ReplyMessage(
        application_id=application_id,
        sender=senders[0][1].strip(),
        body=body,
        parents=re.findall(r"<[^<>\s]+>", str(raw.get("In-Reply-To", ""))),
        versions=sorted(set(re.findall(r"\[邀约:(\d{1,10})\]", subject))),
        message_id=(raw.get("Message-ID") or "").strip(),
    )


async def consume_reply(mail: ReplyMessage, handle_reply: ReplyHandler) -> bool:
    """校验回信对应的投递和邀约，并在通过后交给回信处理器。"""
    application_id = mail.application_id
    async with AsyncSessionFactory() as session:
        # step1 : 重新查询候选人、面试官和当前招聘状态，确认发件人确实有权触发流程。
        candidate = await CandidateRepo(session).get_by_id(application_id)
        if (
            candidate is None
            or not candidate.email
            or candidate.email.casefold() != mail.sender.casefold()
        ):
            logger.warning("投递 {} 与回信发件人不匹配", application_id)
            return False
        if candidate.status not in (
            CandidateStatusEnum.SCREENING_PASSED,
            CandidateStatusEnum.WAITING_FOR_INTERVIEW,
        ):
            return False
        if (
            candidate.status == CandidateStatusEnum.SCREENING_PASSED
            and candidate.screened_by_id is None
        ):
            logger.warning("投递 {} 尚待 HR 确认初筛，回信不触发自动预约", application_id)
            return False
        application = CandidateSchema.model_validate(candidate)
        repo = InterviewRepo(session)
        interview = await repo.get_by_candidate_id(application_id)
        interviewer = application.position.interviewer
        if (
            interview is not None
            and interview.scheduling_status != InterviewSchedulingStatusEnum.CALENDAR_FAILED
        ):
            assigned = await UserRepo(session).get_by_id(interview.interviewer_id)
            if assigned is None:
                return False
            interviewer = UserSchema.model_validate(assigned)
        if interviewer is None or interviewer.status != UserStatus.ACTIVE:
            logger.warning("投递 {} 尚未指定面试官，回信需要 HR 处理", application_id)
            return False
        linked = None
        latest = await repo.latest_proposal(application_id)
        # step2 : 优先匹配 Message-ID，同时核对邀约版本；旧邮件或歧义回信不能授权预约。
        parents = mail.parents
        versions = set(mail.versions)
        if (
            latest
            and latest.delivery == InterviewProposalDeliveryEnum.SENT
            and latest.interviewer_id == interviewer.id
            and (parents or versions)
            and (not parents or parents == [latest.message_id])
            and (not versions or versions == {str(latest.version)})
        ):
            proposed = latest.proposed_time.replace(tzinfo=BEIJING)
            if proposed > datetime.now(proposed.tzinfo):
                linked = ReplyProposal(id=latest.id, scheduled_time=proposed)
    # step3 : 权限和邀约核对完成后，才在任务时限内交给面试回信 Agent。
    async with asyncio.timeout(settings.EMAIL_REPLY_TASK_TIMEOUT):
        await handle_reply(application, interviewer, mail.body, linked)
    return True


async def poll_replies(imap: ImapClient, queue: MailReplyQueue, redis: RedisUtil) -> bool:
    """扫描邮箱回信，登记新邮件并推进 Redis 扫描游标。"""
    # step1 : 读取邮箱代际和扫描游标，限制本轮 UID 范围和批量大小。
    validity, uid_next = await imap.mailbox_limits()
    cursor_key = f"email:cursor:{queue.mailbox}:{validity}"
    last = int(await redis.get(cursor_key) or 0)
    upper = min(last + settings.EMAIL_REPLY_UID_WINDOW, uid_next - 1)
    if upper <= last:
        return False
    found = await imap.search_uids(f'(UID {last + 1}:{upper} SUBJECT "[HR:")')
    uids = sorted(map(int, found))
    batch_limit = settings.EMAIL_REPLY_BATCH_SIZE
    batch = [(uid, await read_reply(uid, imap)) for uid in uids[:batch_limit]]
    # step2 : 再次确认邮箱代际未变化，避免混用不同版本的 UID。
    current_validity, _ = await imap.mailbox_limits()
    if current_validity != validity:
        return True
    # step3 : 先持久化收件记录，再推进 Redis 游标，失败时允许安全重扫去重。
    await queue.register(validity, batch)
    scanned = batch[-1][0] if len(uids) > batch_limit else upper
    await redis.set(cursor_key, str(scanned), ex=0)
    return scanned < uid_next - 1


async def dispatch_replies(
    queue: MailReplyQueue, handler: ReplyHandler, concurrency: int, wake: asyncio.Event
) -> None:
    """并行运行不同投递的队首回信；任务结束或有新邮件时补满空位，退出时收回所有子任务。"""

    async def process(claim: ReplyTask) -> None:
        # 副作用标记通过本次调用上下文注入，不与其他投递共用可变状态。
        bound = partial(
            handler,
            before_effect=partial(queue.mark_email_acting, claim),
            message_id=f"mail-reply-{claim.id}",
        )
        try:
            handled = await consume_reply(claim.envelope, bound)
        except Exception as exc:
            logger.error(
                "回信记录 {}（UID {}）处理异常：{}", claim.id, claim.uid, type(exc).__name__
            )
            await queue.finish_email(claim, error=type(exc).__name__)
        else:
            await queue.finish_email(claim, handled=handled)

    active: set[asyncio.Task[None]] = set()

    def completed(task: asyncio.Task[None]) -> None:
        active.discard(task)
        wake.set()

    async with asyncio.TaskGroup() as tasks:
        while True:
            # step1 : 只领取每份投递的队首回信，并把不同投递限制在并发上限内。
            wake.clear()
            while len(active) < concurrency:
                claim = await queue.claim_email()
                if claim is None:
                    break
                task = tasks.create_task(process(claim))
                active.add(task)
                task.add_done_callback(completed)
            try:
                async with asyncio.timeout(15):
                    await wake.wait()
            except TimeoutError:
                # step2 : 周期性唤醒，检查重试到期、人工解锁及新入库回信。
                pass


class EmailReplyService:
    """封装邮件回信 Worker 的收件、校验、领取和 Agent 分发接口。"""

    def __init__(
        self, queue: MailReplyQueue, handler: ReplyHandler, concurrency: int
    ) -> None:
        self._queue = queue
        self._handler = handler
        self._concurrency = concurrency

    @staticmethod
    async def read_email(uid: int, imap: ImapClient) -> ReplyMessage | None:
        """读取并解析一封候选人回信。"""
        return await read_reply(uid, imap)

    async def reply_email(self, mail: ReplyMessage) -> bool:
        """校验回信并交给面试回信 Agent。"""
        return await consume_reply(mail, self._handler)

    async def poll_email(self, imap: ImapClient, redis: RedisUtil) -> bool:
        """扫描邮箱并登记新回信。"""
        return await poll_replies(imap, self._queue, redis)

    async def dispatch_emails(self, wake: asyncio.Event) -> None:
        """领取回信任务并按并发上限交给 Agent 处理。"""
        await dispatch_replies(self._queue, self._handler, self._concurrency, wake)
