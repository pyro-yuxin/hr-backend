"""
@Time : 2026/11/17 15:49
@Author : yuxin
@description : 验证 Web 进程共享资源的装配、异常清理和释放顺序。
@highlights : 使用离线连接上下文覆盖部分启动失败、运行异常、任务取消和清理失败。
@problem : 不连接真实数据库、Redis、OSS 或模型服务。
"""

import asyncio
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from tests import load_test_settings

load_test_settings()

from services.assistant.service import AssistantService
from services.common import lifespan as lifecycle
from services.resume.service import ResumeService
from settings import settings
from tasks.candidate.scoring import CandidateScoreRunner
from utils.cache.redis_util import RedisUtil
from utils.storage.oss_util import OssUtil


class ApplicationResourceTests(unittest.IsolatedAsyncioTestCase):
    """连接仅装配一次，依赖连接的任务先结束，失败不遗漏其他资源的清理。"""

    def setUp(self) -> None:
        """准备不发请求的 HTTP 客户端和其余资源替身，记录生命周期事件。"""
        self.events: list[str] = []
        self.fail_enter: str | None = None
        self.redis = Mock(spec=RedisUtil)
        self.storage = Mock(spec=OssUtil)
        self.http_client = httpx.AsyncClient(trust_env=False)
        self.assistant_client = httpx.AsyncClient(trust_env=False)
        self.addAsyncCleanup(self.http_client.aclose)
        self.addAsyncCleanup(self.assistant_client.aclose)
        self.preview_close = AsyncMock(side_effect=self._close_preview)
        self.resumes = Mock(spec=ResumeService)
        self.resumes.preview = SimpleNamespace(aclose=self.preview_close)
        self.assistant = Mock(spec=AssistantService)
        self.runner = Mock(spec=CandidateScoreRunner)
        self.runner.workers.side_effect = lambda: self._context("workers", None)

        self.config = settings.model_copy(
            update={
                "OSS_REGION": "cn-hangzhou",
                "OSS_ENDPOINT": "https://oss-cn-hangzhou.aliyuncs.com",
                "OSS_BUCKET_NAME": "fixture-bucket",
                "OSS_ACCESS_KEY_ID": "fixture-key",
                "OSS_ACCESS_KEY_SECRET": SecretStr("fixture-secret"),
            }
        )
        self.enterContext(patch.object(lifecycle, "settings", self.config))
        self.enterContext(
            patch.object(
                lifecycle,
                "redis_lifespan",
                side_effect=lambda: self._context("redis", self.redis),
            )
        )
        web_http = self.enterContext(patch.object(lifecycle, "httpx", wraps=httpx))
        web_http.AsyncClient.side_effect = lambda **_: self._context(
            "http", self.http_client, self.http_client.aclose
        )
        self.enterContext(
            patch.object(
                lifecycle,
                "create_agent_http_client",
                side_effect=lambda **_: self._context(
                    "model_http", self.assistant_client, self.assistant_client.aclose
                ),
            )
        )
        self.mcp_client = object()
        self.mcp_connect = self.enterContext(
            patch.object(
                lifecycle.RecruitmentMCPClient,
                "connect",
                side_effect=lambda: self._context("mcp", self.mcp_client),
            )
        )
        self.checkpointer = object()
        self.enterContext(
            patch.object(
                lifecycle,
                "postgres_checkpointer",
                side_effect=lambda _: self._context("checkpoint", self.checkpointer),
            )
        )
        self.oss_factory = self.enterContext(
            patch.object(
                lifecycle.OssUtil,
                "connection",
                side_effect=lambda **_: self._context("oss", self.storage),
            )
        )
        self.resume_factory = self.enterContext(
            patch.object(lifecycle, "ResumeService", return_value=self.resumes)
        )
        self.assistant_factory = self.enterContext(
            patch.object(lifecycle, "AssistantService", return_value=self.assistant)
        )
        self.runner_factory = self.enterContext(
            patch.object(lifecycle, "CandidateScoreRunner", return_value=self.runner)
        )
        self.dispose = AsyncMock(side_effect=self._dispose)
        self.enterContext(patch.object(lifecycle, "engine", SimpleNamespace(dispose=self.dispose)))

    @asynccontextmanager
    async def _context[T](
        self, name: str, value: T, close: Callable[[], Awaitable[None]] | None = None
    ) -> AsyncIterator[T]:
        """模拟一个可在进入阶段失败的连接上下文，退出时执行真实 HTTP 关闭。"""
        self.events.append(f"enter:{name}")
        if self.fail_enter == name:
            raise RuntimeError("fixture startup failure")
        try:
            yield value
        finally:
            if close is not None:
                await close()
            self.events.append(f"exit:{name}")

    async def _close_preview(self) -> None:
        """验证预览停止时借用的连接仍可使用。"""
        self.assertFalse(self.http_client.is_closed)
        self.assertFalse(self.assistant_client.is_closed)
        self.events.append("close:preview")

    async def _dispose(self) -> None:
        """记录数据库连接池的最终释放。"""
        self.events.append("close:database")

    def _assert_shutdown(self) -> None:
        """检查完整启动后的逆序清理和客户端最终状态。"""
        self.assertEqual(
            self.events[-9:],
            [
                "exit:workers",
                "exit:mcp",
                "exit:checkpoint",
                "close:preview",
                "exit:oss",
                "exit:model_http",
                "exit:http",
                "exit:redis",
                "close:database",
            ],
        )
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)
        self.preview_close.assert_awaited_once()
        self.dispose.assert_awaited_once()

    async def test_lifespan_exposes_shared_resources_and_closes_in_dependency_order(self) -> None:
        """FastAPI 保留现有资源入口，业务服务和评分协程借用同一组连接。"""
        from main import lifespan

        app = FastAPI()
        async with lifespan(app):
            self.assertIs(app.state.cache._redis, self.redis)
            self.assertIs(app.state.oss, self.storage)
            self.assertIs(app.state.resumes, self.resumes)
            self.assertIs(app.state.http_client, self.http_client)
            self.assertIs(app.state.assistant, self.assistant)
            self.assertIsInstance(app.state.recruiting_slots, asyncio.BoundedSemaphore)
            self.resume_factory.assert_called_once_with(self.http_client, self.storage)
            self.assistant_factory.assert_called_once_with(
                self.assistant_client,
                self.redis,
                mcp_client=self.mcp_client,
                checkpointer=self.checkpointer,
            )
            self.mcp_connect.assert_called_once_with()
            self.runner_factory.assert_called_once_with(self.assistant_client, self.resumes)
            self.preview_close.assert_not_awaited()
            self.dispose.assert_not_awaited()
        self._assert_shutdown()

    async def test_missing_oss_keeps_other_resources_available(self) -> None:
        """OSS 未配置时不创建存储连接，其余资源仍正常启动和关闭。"""
        self.config.OSS_ACCESS_KEY_SECRET = SecretStr("")
        async with lifecycle.application_resources() as resources:
            self.assertIsNone(resources.oss)
            self.resume_factory.assert_called_once_with(self.http_client, None)
            self.assertIs(resources.assistant, self.assistant)
        self.oss_factory.assert_not_called()
        self.assertNotIn("enter:oss", self.events)
        self.assertNotIn("exit:oss", self.events)
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)
        self.dispose.assert_awaited_once()

    async def test_connection_startup_failure_closes_already_entered_resources(self) -> None:
        """OSS 初始化失败时回收之前建立的连接，不进入请求服务阶段。"""
        self.fail_enter = "oss"
        with self.assertRaisesRegex(RuntimeError, "fixture startup failure"):
            async with lifecycle.application_resources():
                self.fail("启动失败时不应提供资源")
        self.assertEqual(
            self.events[-4:],
            ["exit:model_http", "exit:http", "exit:redis", "close:database"],
        )
        self.resume_factory.assert_not_called()
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)
        self.dispose.assert_awaited_once()

    async def test_service_startup_failure_closes_preview_before_connections(self) -> None:
        """连接已建立但业务服务初始化失败时，也会清理预览服务。"""
        self.assistant_factory.side_effect = RuntimeError("fixture service failure")
        with self.assertRaisesRegex(RuntimeError, "fixture service failure"):
            async with lifecycle.application_resources():
                self.fail("启动失败时不应提供资源")
        self.assertEqual(
            self.events[-6:],
            [
                "close:preview",
                "exit:oss",
                "exit:model_http",
                "exit:http",
                "exit:redis",
                "close:database",
            ],
        )
        self.preview_close.assert_awaited_once()
        self.runner_factory.assert_not_called()
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)

    async def test_real_workers_stop_before_preview_and_connections_close(self) -> None:
        """实际评分任务组退出时，所有协程先结束，再清理其借用的服务和连接。"""
        runner = CandidateScoreRunner(self.assistant_client, self.resumes)
        self.runner_factory.return_value = runner
        started = asyncio.Event()
        active = 0

        async def blocked_worker() -> None:
            nonlocal active
            active += 1
            if active == 2:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.preview_close.assert_not_awaited()
                self.assertFalse(self.assistant_client.is_closed)
                self.events.append("stop:worker")

        with (
            patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 2),
            patch.object(runner, "_worker", side_effect=blocked_worker),
        ):
            async with asyncio.timeout(5), lifecycle.application_resources():
                await started.wait()
        self.assertEqual(self.events.count("stop:worker"), 2)
        self.assertEqual(self.events[-9:-6], ["stop:worker", "exit:mcp", "exit:checkpoint"])
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)
        self.dispose.assert_awaited_once()

    async def test_runtime_failure_propagates_after_cleanup(self) -> None:
        """运行期间的异常保持原样传播，全部资源仍被关闭。"""
        with self.assertRaisesRegex(ValueError, "fixture runtime failure"):
            async with lifecycle.application_resources():
                raise ValueError("fixture runtime failure")
        self._assert_shutdown()

    async def test_cancellation_waits_for_cleanup(self) -> None:
        """取消持有资源的任务时，等待资源清理后才向外传播取消。"""
        entered = asyncio.Event()

        async def serve() -> None:
            async with lifecycle.application_resources():
                entered.set()
                await asyncio.Event().wait()

        async with asyncio.timeout(5):
            task = asyncio.create_task(serve())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self._assert_shutdown()

    async def test_cleanup_failure_still_closes_remaining_connections(self) -> None:
        """单个服务清理失败时继续释放其他连接，并保留失败信息。"""
        self.preview_close.side_effect = RuntimeError("fixture cleanup failure")
        with self.assertRaisesRegex(RuntimeError, "fixture cleanup failure"):
            async with lifecycle.application_resources():
                pass
        self.assertIn("exit:workers", self.events)
        self.assertEqual(
            self.events[-5:],
            ["exit:oss", "exit:model_http", "exit:http", "exit:redis", "close:database"],
        )
        self.assertTrue(self.http_client.is_closed)
        self.assertTrue(self.assistant_client.is_closed)
        self.dispose.assert_awaited_once()
