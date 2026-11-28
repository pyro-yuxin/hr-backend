"""
@Time : 2026/11/12 10:00
@Author : yuxin
@module : 验证回信调度的投递顺序、并发上限、异常重试和中断恢复。
@description : 验证回信调度的投递顺序、并发上限、异常重试和中断恢复。
@highlights : 使用隔离 SQLite 数据库保存真实队列记录，以事件控制完成次序。
@problem : 不连接真实邮箱、钉钉或模型。
"""

import asyncio
import unittest
from email.message import EmailMessage
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from models.email.reply import MailReply
from models.email.reply import ReplyStatus as S
from repositories.interview.mail_reply import mailbox_lock
from settings import settings
from settings.email.config import EmailSettings
from tests.assistant.test_assistant import SQLiteSessions
from workers.interview.services import replies
from workers.interview.services.reply_queue import MailReplyQueue, ReplyMessage


def envelope(application: str, text: str) -> ReplyMessage:
    """构造合成回信，正文用于观察调度顺序。"""
    return ReplyMessage(
        application_id=application, body=text, sender="person@example.org", parents=[], versions=[]
    )


class MailReplyQueueTests(unittest.IsolatedAsyncioTestCase):
    """让多个投递交错到达，验证重启与乱序完成时不会重复自动处理。"""

    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        MailReply.__table__.create(self.engine)
        self.addCleanup(self.engine.dispose)
        self.queue = MailReplyQueue("box", SQLiteSessions(self.engine))

    async def test_busy_mailbox_lock_is_left_with_its_owner(self) -> None:
        """邮箱已被其他进程占用时返回空值，并由原持有者释放锁。"""
        connection = AsyncMock()
        connection.scalar.return_value = None
        async with mailbox_lock(connection, "box") as pid:
            self.assertIsNone(pid)
        connection.execute.assert_not_awaited()
        connection.invalidate.assert_not_awaited()

    async def test_mailbox_lock_cancellation_discards_uncertain_connection(self) -> None:
        """取得锁或释放锁时取消，状态不明的连接都应退出连接池。"""
        for cancel_on_release in (False, True):
            with self.subTest(cancel_on_release=cancel_on_release):
                connection = AsyncMock()
                connection.scalar.return_value = 123
                if cancel_on_release:
                    connection.execute.side_effect = asyncio.CancelledError()
                else:
                    connection.commit.side_effect = asyncio.CancelledError()
                with self.assertRaises(asyncio.CancelledError):
                    async with mailbox_lock(connection, "box") as pid:
                        self.assertTrue(cancel_on_release)
                        self.assertEqual(pid, 123)
                connection.invalidate.assert_awaited_once()

    async def test_polling_respects_configured_batch_and_uid_window(self) -> None:
        """缩小扫描窗口和登记批次后逐批推进游标，后续回信不被跳过。"""
        imap = AsyncMock()
        imap.mailbox_limits.return_value = (8, 10)
        imap.search_uids.side_effect = [["1", "2", "3"], ["3", "4", "5"]]
        redis = AsyncMock()
        redis.get.side_effect = [None, "2"]
        queue = AsyncMock()
        queue.mailbox = "test"
        with (
            patch.object(settings, "EMAIL_REPLY_UID_WINDOW", 3),
            patch.object(settings, "EMAIL_REPLY_BATCH_SIZE", 2),
            patch.object(replies, "read_reply", AsyncMock(return_value=None)) as reader,
        ):
            self.assertTrue(await replies.poll_replies(imap, queue, redis))
            self.assertTrue(await replies.poll_replies(imap, queue, redis))
        self.assertEqual([call.args[0] for call in reader.await_args_list], [1, 2, 3, 4])
        self.assertEqual(
            [call.args[0] for call in imap.search_uids.await_args_list],
            ['(UID 1:3 SUBJECT "[HR:")', '(UID 3:5 SUBJECT "[HR:")'],
        )
        self.assertEqual([call.args[1] for call in redis.set.await_args_list], ["2", "4"])
        self.assertEqual(
            [call.args[1] for call in queue.register.await_args_list],
            [[(1, None), (2, None)], [(3, None), (4, None)]],
        )

    async def test_reply_body_limit_uses_character_count(self) -> None:
        """中文正文按字符计数，等于上限可登记，超过上限则忽略。"""
        mail = EmailMessage()
        mail["Subject"] = "面试 [HR:application-a]"
        mail["From"] = "person@example.org"
        mail.set_content("候选人回复")
        imap = AsyncMock()
        imap.fetch_reply.return_value = mail
        with (
            patch.object(replies, "subject_application_id", return_value="application-a"),
            patch.object(replies, "extract_body", return_value="候选人回复"),
        ):
            with patch.object(settings, "EMAIL_REPLY_MAX_BODY_CHARS", 5):
                accepted = await replies.read_reply(1, imap)
                self.assertEqual(accepted.body, "候选人回复")
            with patch.object(settings, "EMAIL_REPLY_MAX_BODY_CHARS", 4):
                self.assertIsNone(await replies.read_reply(1, imap))

    async def test_concurrency_limit_and_order_across_batches(self) -> None:
        """A1 阻塞期间 B、C 可完成；A2 在另一批登记也必须等 A1 结案。"""
        await self.queue.register(1, [(1, envelope("A", "A1")), (2, envelope("B", "B1"))])
        wake = asyncio.Event()
        started = {name: asyncio.Event() for name in ("A1", "A2", "B1", "C1")}
        releases = {name: asyncio.Event() for name in started}
        active: set[str] = set()
        peak = 0

        async def process(mail, _handler):
            nonlocal peak
            self.assertNotIn(mail.application_id, active)
            active.add(mail.application_id)
            peak = max(peak, len(active))
            started[mail.body].set()
            await releases[mail.body].wait()
            active.remove(mail.application_id)
            return True

        with patch.object(replies, "consume_reply", process):
            dispatcher = asyncio.create_task(
                replies.dispatch_replies(self.queue, AsyncMock(), 2, wake)
            )
            try:
                async with asyncio.timeout(5):
                    await started["A1"].wait()
                    await started["B1"].wait()
                    await self.queue.register(
                        1, [(3, envelope("A", "A2")), (4, envelope("C", "C1"))]
                    )
                    wake.set()
                    releases["B1"].set()
                    await started["C1"].wait()
                    self.assertFalse(started["A2"].is_set())
                    releases["A1"].set()
                    await started["A2"].wait()
                    releases["A2"].set()
                    releases["C1"].set()
                    while active:
                        await asyncio.sleep(0)
            finally:
                dispatcher.cancel()
                await asyncio.gather(dispatcher, return_exceptions=True)
        self.assertEqual(peak, 2)
        self.assertEqual(EmailSettings.model_fields["EMAIL_REPLY_CONCURRENCY"].default, 4)

    async def test_restart_preserves_completed_and_uncertain_effects(self) -> None:
        """模拟乱序完成、发送期间退出以及游标未写成功，恢复只重派安全的未完成记录。"""
        batch = [
            (1, envelope("A", "A1")),
            (2, envelope("B", "B1")),
            (3, envelope("C", "C1")),
            (4, envelope("A", "A2")),
        ]
        await self.queue.register(8, batch)
        uncertain, completed, interrupted = [await self.queue.claim_email() for _ in range(3)]
        await self.queue.mark_email_acting(uncertain)
        await self.queue.finish_email(completed)
        restarted = MailReplyQueue("box", SQLiteSessions(self.engine))
        await restarted.recover()
        await restarted.register(8, batch)
        with self.assertRaises(RuntimeError):
            await self.queue.mark_email_acting(interrupted)
        await self.queue.finish_email(uncertain)
        replay = await restarted.claim_email()
        self.assertEqual(replay.uid, 3)
        await restarted.finish_email(replay)
        self.assertIsNone(await restarted.claim_email())
        with Session(self.engine) as db:
            rows = db.scalars(select(MailReply).order_by(MailReply.uid)).all()
            self.assertEqual([r.status for r in rows], [S.REVIEW, S.DONE, S.DONE, S.PENDING])
            self.assertIsNone(rows[1].payload)
            self.assertIsNotNone(rows[0].payload)

    async def test_read_only_failure_retries_separately_and_eventually_requires_review(
        self,
    ) -> None:
        """只重试失败邮件；未结案前阻止同投递后续回信，其他投递仍可继续。"""
        await self.queue.register(
            3, [(1, envelope("A", "A1")), (2, envelope("A", "A2")), (3, envelope("B", "B1"))]
        )
        first = await self.queue.claim_email()
        await self.queue.finish_email(first, error="TimeoutError")
        other = await self.queue.claim_email()
        self.assertEqual(other.uid, 3)
        await self.queue.finish_email(other)
        for _ in range(2):
            self.assertIsNone(await self.queue.claim_email())
            with Session(self.engine) as db, db.begin():
                db.get(MailReply, first.id).retry_at = None
            attempt = await self.queue.claim_email()
            self.assertEqual(attempt.uid, 1)
            await self.queue.finish_email(attempt, error="TimeoutError")
        with Session(self.engine) as db:
            self.assertEqual(db.get(MailReply, first.id).status, S.REVIEW)
        self.assertIsNone(await self.queue.claim_email())

    async def test_mailbox_rebuild_and_identical_text_from_new_mail(self) -> None:
        """邮箱重建后同一原信不重发，候选人另发的一封同正文回信仍独立处理。"""
        mail = envelope("A", "同意")
        mail.message_id = "<original@example.org>"
        await self.queue.register(1, [(100, mail)])
        await self.queue.finish_email(await self.queue.claim_email())
        await self.queue.register(
            2, [(1, mail), (2, mail.model_copy(update={"message_id": "<new@example.org>"}))]
        )
        subsequent = await self.queue.claim_email()
        self.assertEqual(subsequent.uid, 2)
        await self.queue.finish_email(subsequent)
        self.assertIsNone(await self.queue.claim_email())
