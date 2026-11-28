"""
@Time : 2026/11/12 10:00
@Author : yuxin
@module : 面试回信持久化队列。
@description : 保存回信、按投递顺序领取任务，并记录处理、重试和人工核对状态。
@highlights : 使用短事务和领取令牌隔离执行者，外部副作用开始后保留任务正文供恢复。
@problem : 单邮箱消费身份由 Worker 的 PostgreSQL 会话锁保证，队列本身不负责邮箱轮询。
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from models.email.reply import MailReply
from models.email.reply import ReplyStatus as S
from repositories.interview.mail_reply import MailReplyRepo


def _utc_now() -> datetime:
    """返回数据库约定的无时区 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


class ReplyMessage(BaseModel):
    """表示一封已提取业务字段的候选人回信。"""

    application_id: str
    sender: str
    body: str
    parents: list[str]
    versions: list[str]
    message_id: str = ""


@dataclass(frozen=True)
class ReplyTask:
    """表示一项待处理的回信任务及其领取令牌。"""

    id: int
    uid: int
    token: str
    envelope: ReplyMessage


class MailReplyQueue:
    """管理回信入队、领取、恢复和结案。"""

    def __init__(self, mailbox: str, sessions: sessionmaker[AsyncSession]) -> None:
        self.mailbox = mailbox
        self.sessions = sessions

    async def register(self, validity: int, batch: list[tuple[int, ReplyMessage | None]]) -> None:
        """批量登记扫描到的回信，并按 UID 和内容摘要去重。"""
        if not batch:
            return
        # 邮箱重建可能给同一原信分配新 UID。有 Message-ID 时同时核对归属和内容，避免误合并。
        digests = {
            uid: sha256(mail.model_dump_json().encode()).hexdigest()
            for uid, mail in batch
            if mail and mail.message_id
        }
        async with self.sessions.begin() as session:
            repo = MailReplyRepo(session)
            existing = await repo.registered_uids(self.mailbox, validity, [uid for uid, _ in batch])
            seen = await repo.registered_digests(self.mailbox, digests.values())
            for uid, mail in batch:
                if uid in existing:
                    continue
                digest = digests.get(uid)
                duplicate = digest is not None and digest in seen
                process = mail is not None and not duplicate
                repo.add_reply(
                    MailReply(
                        mailbox=self.mailbox,
                        validity=validity,
                        uid=uid,
                        application_id=mail.application_id if mail else None,
                        payload=mail.model_dump() if process else None,
                        message_digest=None if duplicate else digest,
                        status=S.PENDING if process else S.SKIPPED,
                    )
                )
                if digest:
                    seen.add(digest)

    async def recover(self) -> None:
        """恢复进程中断后仍未结案的回信任务。"""
        async with self.sessions.begin() as session:
            await MailReplyRepo(session).recover(self.mailbox)

    async def claim_email(self) -> ReplyTask | None:
        """领取下一封可处理的候选人回信，并保持同一投递的处理顺序。"""
        async with self.sessions.begin() as session:
            row = await MailReplyRepo(session).lock_next(self.mailbox, _utc_now())
            if row is None:
                return None
            row.status = S.RUNNING
            row.token = uuid4().hex
            return ReplyTask(row.id, row.uid, row.token, ReplyMessage.model_validate(row.payload))

    async def mark_email_acting(self, claim: ReplyTask) -> None:
        """标记回信即将产生外部副作用，并阻止失效执行者继续操作。"""
        async with self.sessions.begin() as session:
            if not await MailReplyRepo(session).mark_acting(claim.id, claim.token):
                raise RuntimeError("回信已由其他执行者接管")

    async def finish_email(
        self, claim: ReplyTask, *, handled: bool = True, error: str | None = None
    ) -> None:
        """完成回信任务，并根据处理结果设置最终状态或重试时间。"""
        async with self.sessions.begin() as session:
            row = await MailReplyRepo(session).lock_claim(claim.id, claim.token)
            if row is None:
                return
            row.token = None
            row.error = error
            row.retry_at = None
            if error is None:
                row.status = S.DONE if handled else S.SKIPPED
                row.payload = None
                return
            row.attempts += 1
            if row.status == S.ACTING or row.attempts >= 3:
                row.status = S.REVIEW
            else:
                row.status = S.PENDING
                row.retry_at = _utc_now() + timedelta(seconds=15)
