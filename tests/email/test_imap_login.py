"""
@Time : 2026/11/04 09:55
@Author : yuxin
@module : 离线验证面试邮箱认证失败、临时断线和清理流程。
@description : 离线验证面试邮箱认证失败、临时断线和清理流程。
@highlights : 模拟 IMAP 响应，核对重连次数和认证失败时的资源释放。
@problem : 不连接真实邮箱。
"""

import imaplib
import unittest
from contextlib import AsyncExitStack, nullcontext
from unittest.mock import AsyncMock, Mock, patch

from tests import load_test_settings
from utils.email.imap_util import ImapClient, ImapLoginError

load_test_settings()
from workers.interview import reply_worker as email_worker


class ImapLoginTests(unittest.IsolatedAsyncioTestCase):
    """区分邮箱拒绝凭据与临时断线，避免重试无效凭据。"""

    async def test_login_rejection_is_redacted_but_disconnect_can_retry(self) -> None:
        """认证异常只包含标准状态；连接中止由上层重试，注销失败仍关闭 socket。"""
        client = ImapClient("example.invalid")
        connection = Mock()
        connection.login.side_effect = [
            imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] sensitive-server-text"),
            imaplib.IMAP4.abort("connection closed"),
        ]
        with patch("utils.email.imap_util.imaplib.IMAP4_SSL", return_value=connection):
            await client.connect()
        with self.assertRaises(ImapLoginError) as error:
            await client.login("employee", "test")
        self.assertEqual(str(error.exception), "AUTHENTICATIONFAILED")
        with self.assertRaises(imaplib.IMAP4.abort):
            await client.login("employee", "test")
        connection.logout.side_effect = EOFError()
        with self.assertRaises(EOFError):
            await client.logout()
        connection.shutdown.assert_called_once()
        await client.logout()
        connection.logout.assert_called_once()

    async def test_worker_retries_disconnect_but_stops_on_authentication_failure(self) -> None:
        """临时断线重连一次；认证被拒后释放邮箱、数据库锁和引擎。"""
        mailbox = AsyncMock()
        mailbox.login.side_effect = [
            imaplib.IMAP4.abort(),
            ImapLoginError("AUTHENTICATIONFAILED"),
        ]
        mailbox.logout.side_effect = EOFError()
        lock = AsyncMock()
        lock.scalar.return_value = 123
        engine = Mock(connect=Mock(return_value=nullcontext(lock)), dispose=AsyncMock())
        async with AsyncExitStack() as stack:
            for target, replacement in (
                ("redis_lifespan", Mock(return_value=nullcontext(Mock()))),
                ("engine", engine),
                ("InterviewReplyAgent", Mock(return_value=nullcontext(Mock()))),
                ("ImapClient", Mock(return_value=mailbox)),
            ):
                stack.enter_context(patch.object(email_worker, target, replacement))
            delay = stack.enter_context(
                patch.object(email_worker.asyncio, "sleep", new_callable=AsyncMock)
            )
            stack.enter_context(
                patch.object(email_worker, "MailReplyQueue", return_value=AsyncMock())
            )
            stack.enter_context(
                patch.object(email_worker, "EmailReplyService", return_value=AsyncMock())
            )
            with self.assertRaises(ImapLoginError):
                await email_worker.main()
        delay.assert_awaited_once_with(email_worker.POLL_INTERVAL)
        self.assertEqual(mailbox.login.await_count, 2)
        self.assertEqual(mailbox.logout.await_count, 2)
        mailbox.select.assert_not_awaited()
        self.assertIn("pg_advisory_unlock", str(lock.execute.await_args.args[0]))
        engine.dispose.assert_awaited_once()
