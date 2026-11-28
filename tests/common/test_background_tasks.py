"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 验证员工邀请发送结果和简历解析任务的中断恢复。
@highlights : 以 SMTP、数据库和 Redis 替身覆盖拒收、超时、取消及过期查询，不调用外部服务。
@problem : 不验证真实邮箱服务的投递行为。
"""

import asyncio
import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiosmtplib import SMTPResponseException
from fastapi import HTTPException

from tests import load_test_settings

load_test_settings()

from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.common.cache_schema import TaskInfoSchema
from services.common.cache import HRCache
from services.email.invitation import send_invitation
from settings import settings
from tasks.resume.parsing import parse_resume_task


class BackgroundTaskTests(unittest.IsolatedAsyncioTestCase):
    """使用真实任务函数检查邮件确认边界和解析任务最终状态。"""

    def setUp(self) -> None:
        self.smtp = MagicMock(
            connect=AsyncMock(), login=AsyncMock(), send_message=AsyncMock(), quit=AsyncMock()
        )
        self.mail_factory = self.enterContext(
            patch("services.email.invitation.SMTP", return_value=self.smtp)
        )

    async def test_rejected_mail_is_not_reported_as_success(self) -> None:
        """SMTP 明确拒收时传播失败，且不自动重发。"""
        self.smtp.send_message.side_effect = SMTPResponseException(550, "fixture rejection")
        with self.assertRaises(HTTPException) as caught:
            await send_invitation("employee@example.org", "fixture-code")
        self.assertEqual(caught.exception.status_code, 502)
        self.smtp.send_message.assert_awaited_once()
        self.smtp.close.assert_called_once()

    async def test_connection_failure_never_submits_mail(self) -> None:
        """连接失败返回未发送，并关闭会话。"""
        self.smtp.connect.side_effect = OSError("fixture offline")
        with self.assertRaises(HTTPException) as caught:
            await send_invitation("employee@example.org", "fixture-code")
        self.assertEqual(caught.exception.status_code, 502)
        self.smtp.send_message.assert_not_awaited()
        self.smtp.close.assert_called_once()

    async def test_submission_timeout_is_uncertain_and_not_retried(self) -> None:
        """提交后超时不能误报未发送，也不能自动重发。"""

        async def blocked(*args: object) -> None:
            await asyncio.Event().wait()

        self.smtp.send_message.side_effect = blocked
        with (
            patch.object(settings, "MAIL_TIMEOUT", 0.01),
            self.assertRaises(HTTPException) as caught,
        ):
            await send_invitation("employee@example.org", "fixture-code")
        self.assertEqual(caught.exception.status_code, 504)
        self.smtp.send_message.assert_awaited_once()
        self.smtp.close.assert_called_once()

    async def test_quit_failure_does_not_hide_smtp_acceptance(self) -> None:
        """只依据 DATA 提交结果判定成功，退出失败不引导用户重发。"""
        self.smtp.quit.side_effect = SMTPResponseException(-1, "fixture invalid QUIT")
        await send_invitation("employee@example.org", "fixture-code")
        self.smtp.close.assert_called_once()
        self.assertEqual(self.mail_factory.call_args.kwargs["timeout"], settings.MAIL_TIMEOUT)
        self.assertTrue(self.mail_factory.call_args.kwargs["validate_certs"])

    async def test_system_mail_switches_do_not_override_project_settings(self) -> None:
        """环境里的其他库禁发开关不能让接口伪装发送成功。"""
        with patch.dict(os.environ, {"SUPPRESS_SEND": "1", "TIMEOUT": "invalid"}):
            await send_invitation("employee@example.org", "fixture-code")
        self.smtp.send_message.assert_awaited_once()
        self.assertEqual(self.mail_factory.call_args.kwargs["timeout"], settings.MAIL_TIMEOUT)

    async def test_resume_deadline_cancels_blocked_parser(self) -> None:
        """完整任务超时会实际取消未结束的解析调用，并写入可重试的失败状态。"""
        stopped = asyncio.Event()

        async def blocked(*args: object) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = TaskInfoSchema(
            task_id="timeout-task",
            resume_id="resume",
            status="running",
            deadline=datetime.now(UTC) + timedelta(seconds=0.02),
        )
        sessions = MagicMock()
        sessions.return_value.__aenter__ = AsyncMock()
        sessions.return_value.__aexit__ = AsyncMock(return_value=False)
        repo = SimpleNamespace(
            get_by_id=AsyncMock(return_value=SimpleNamespace(file_path="fixture.pdf"))
        )
        cache = SimpleNamespace(set_task_info=AsyncMock())
        with (
            patch("tasks.resume.parsing.AsyncSessionFactory", sessions),
            patch("tasks.resume.parsing.ResumeRepo", return_value=repo),
        ):
            await parse_resume_task(task, SimpleNamespace(parse=blocked), cache)
        self.assertTrue(stopped.is_set())
        self.assertEqual(task.status, "failed")
        self.assertIn("超时", task.error)
        cache.set_task_info.assert_awaited_once()

    async def test_cancellation_closes_mail_connection(self) -> None:
        """请求取消必须关闭独占会话，并继续传播取消信号。"""
        self.smtp.send_message.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await send_invitation("employee@example.org", "fixture-code")
        self.smtp.close.assert_called_once()

    async def test_resume_terminal_states_and_partial_result(self) -> None:
        """成功、取消、总超时均写入终态，模型失败保留可人工核对的部分结果。"""
        from services.resume.service import ResumeModelError

        partial = ResumeModelError("fixture model failure")
        partial.partial = AgentCandidateSchema(name="测试候选人")
        for failure, expected in [
            (None, "done"),
            (asyncio.CancelledError(), "failed"),
            (TimeoutError(), "failed"),
            (partial, "failed"),
        ]:
            with self.subTest(failure=type(failure).__name__):
                task = TaskInfoSchema(
                    task_id="task",
                    resume_id="resume",
                    status="running",
                    deadline=datetime.now(UTC) + timedelta(seconds=30),
                )
                sessions = MagicMock()
                sessions.return_value.__aenter__ = AsyncMock()
                sessions.return_value.__aexit__ = AsyncMock(return_value=False)
                repo = SimpleNamespace(
                    get_by_id=AsyncMock(return_value=SimpleNamespace(file_path="fixture.pdf"))
                )
                service = SimpleNamespace(
                    parse=AsyncMock(
                        side_effect=failure, return_value=AgentCandidateSchema(name="测试候选人")
                    )
                )
                cache = SimpleNamespace(set_task_info=AsyncMock())
                with (
                    patch("tasks.resume.parsing.AsyncSessionFactory", sessions),
                    patch("tasks.resume.parsing.ResumeRepo", return_value=repo),
                ):
                    if isinstance(failure, asyncio.CancelledError):
                        with self.assertRaises(asyncio.CancelledError):
                            await parse_resume_task(task, service, cache)
                    else:
                        await parse_resume_task(task, service, cache)
                cache.set_task_info.assert_awaited_once()
                self.assertEqual(task.status, expected)
                if failure is partial:
                    self.assertEqual(task.result.name, "测试候选人")

    async def test_crashed_resume_expires_without_overwriting_completed_result(self) -> None:
        """进程消失后可根据截止时间报告失败；读取不会覆盖并发完成结果。"""
        task = TaskInfoSchema(
            task_id="task",
            resume_id="resume",
            status="running",
            deadline=datetime.now(UTC) - timedelta(seconds=1),
        )
        redis = SimpleNamespace(get=AsyncMock(return_value=task.model_dump_json()), set=AsyncMock())
        cache = HRCache(redis)
        self.assertEqual((await cache.get_task_info("task")).status, "failed")
        redis.set.assert_not_awaited()
        task.status = "done"
        redis.get.return_value = task.model_dump_json()
        self.assertEqual((await cache.get_task_info("task")).status, "done")
        redis.get.return_value = None
        self.assertIsNone(await cache.get_task_info("task"))
