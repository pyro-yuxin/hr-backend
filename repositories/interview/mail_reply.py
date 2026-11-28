"""
@Time : 2026/11/19 17:35
@Author : yuxin
@description : 保存邮箱回信及其处理状态，管理轮询进程的数据库锁。
@highlights : 按邮箱去重，按投递领取队首，使用令牌隔离失效执行者。
@problem : 调用方负责事务提交或回滚。
"""

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import aliased

from models.email.reply import MailReply
from models.email.reply import ReplyStatus as S
from repositories import BaseRepo


class MailReplyRepo(BaseRepo):
    """管理回信去重、领取及处理进度的持久化记录。"""

    async def registered_uids(self, mailbox: str, validity: int, uids: list[int]) -> set[int]:
        """查找本次扫描已经登记的邮件编号。

        Args:
            mailbox: 邮箱标识。
            validity: IMAP UIDVALIDITY。
            uids: 本批扫描的 UID。

        Returns:
            已登记的 UID 集合。
        """
        return set(
            await self.session.scalars(
                select(MailReply.uid).where(
                    MailReply.mailbox == mailbox,
                    MailReply.validity == validity,
                    MailReply.uid.in_(uids),
                )
            )
        )

    async def registered_digests(self, mailbox: str, digests: Collection[str]) -> set[str]:
        """查询当前邮箱中已登记的邮件摘要。

        Args:
            mailbox: 邮箱标识。
            digests: 本批邮件摘要。

        Returns:
            已登记的非空摘要。
        """
        if not digests:
            return set()
        stmt = select(MailReply.message_digest).where(
            MailReply.mailbox == mailbox, MailReply.message_digest.in_(digests)
        )
        return set(await self.session.scalars(stmt))

    def add_reply(self, reply: MailReply) -> None:
        """将一封新增回信加入本批事务。

        Args:
            reply: 已完成去重和初始状态判定的回信。
        """
        self.session.add(reply)

    async def recover(self, mailbox: str) -> None:
        """恢复中断的回信，已开始外部写入的回信标记为待核对。

        Args:
            mailbox: 当前进程已独占的邮箱标识。
        """
        rows = update(MailReply).where(MailReply.mailbox == mailbox)
        await self.session.execute(
            rows.where(MailReply.status == S.RUNNING).values(status=S.PENDING, token=None)
        )
        await self.session.execute(
            rows.where(MailReply.status == S.ACTING).values(
                status=S.REVIEW, token=None, error="外部操作期间进程中断，请核对后处理"
            )
        )

    async def lock_next(self, mailbox: str, now: datetime) -> MailReply | None:
        """锁定一封可处理的回信；同一投递按邮件先后处理，并跳过已被其他协程锁定的记录。

        Args:
            mailbox: 邮箱标识。
            now: 判定重试时间的 UTC 时间。

        Returns:
            锁定的回信，没有到期任务时为 None。
        """
        older = aliased(MailReply)
        blocked = (
            select(older.id)
            .where(
                older.mailbox == MailReply.mailbox,
                older.application_id == MailReply.application_id,
                older.id < MailReply.id,
                older.status.not_in((S.DONE, S.SKIPPED)),
            )
            .exists()
        )
        return await self.session.scalar(
            select(MailReply)
            .where(
                MailReply.mailbox == mailbox,
                MailReply.status == S.PENDING,
                ~blocked,
                or_(
                    MailReply.retry_at.is_(None),
                    MailReply.retry_at <= now,
                ),
            )
            .order_by(MailReply.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )

    async def mark_acting(self, reply_id: int, token: str) -> bool:
        """确认回信仍归本任务领取并标记外部操作即将开始。

        Args:
            reply_id: 回信记录 ID。
            token: 当前任务领取令牌。

        Returns:
            持有令牌并成功标记时为 True。
        """
        updated = await self.session.scalar(
            update(MailReply)
            .where(
                MailReply.id == reply_id,
                MailReply.token == token,
                MailReply.status.in_((S.RUNNING, S.ACTING)),
            )
            .values(status=S.ACTING)
            .returning(MailReply.id)
        )
        return updated is not None

    async def lock_claim(self, reply_id: int, token: str) -> MailReply | None:
        """锁定当前执行者领取的回信。

        Args:
            reply_id: 回信记录 ID。
            token: 任务领取令牌。

        Returns:
            匹配的记录，执行权变化时为 None。
        """
        return await self.session.scalar(
            select(MailReply)
            .where(MailReply.id == reply_id, MailReply.token == token)
            .with_for_update()
        )


@asynccontextmanager
async def mailbox_lock(connection: AsyncConnection, mailbox: str) -> AsyncIterator[int | None]:
    """在专用连接上独占邮箱，退出时释放 PostgreSQL 会话锁。

    Args:
        connection: 邮件进程持有的专用数据库连接。
        mailbox: 用于确定锁键的邮箱标识。

    Yields:
        持锁连接的数据库进程 ID，邮箱已被占用时为 None。
    """
    params = {"mailbox": mailbox}
    try:
        pid = await connection.scalar(
            text(
                "SELECT pg_backend_pid() WHERE pg_try_advisory_lock(hashtextextended(:mailbox, 0))"
            ),
            params,
        )
        await connection.commit()
    except BaseException:
        # 取消或断线时可能已经持锁，不能把状态不明的连接归还给连接池。
        await connection.invalidate()
        raise
    if pid is None:
        yield None
        return
    try:
        yield pid
    finally:
        try:
            await connection.execute(
                text("SELECT pg_advisory_unlock(hashtextextended(:mailbox, 0))"), params
            )
            await connection.commit()
        except BaseException:
            # 无法确认锁已释放时，丢弃物理连接，防止锁随连接归还到池中。
            await connection.invalidate()
            raise


async def verify_mailbox_lock(connection: AsyncConnection, pid: int) -> None:
    """核对邮箱锁仍由同一个数据库连接持有。

    Args:
        connection: 轮询进程的专用连接。
        pid: 取得邮箱锁时的数据库进程 ID。

    Raises:
        RuntimeError: 底层连接已更换，需要停止该邮箱的消费者。
    """
    if await connection.scalar(text("SELECT pg_backend_pid()")) != pid:
        raise RuntimeError("邮件进程的数据库锁已丢失")
    await connection.commit()
