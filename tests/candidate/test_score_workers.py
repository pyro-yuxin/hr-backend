"""
@Time : 2026/11/17 14:00
@Author : yuxin
@module : 验证固定评分协程的并发上限、故障轮询和退出清理。
@description : 验证固定评分协程的并发上限、故障轮询和退出清理。
@highlights : 使用事件控制任务进度，验证队列积压不会产生额外执行协程。
@problem : 使用队列替身，不验证 PostgreSQL 行锁。
"""

import asyncio
import unittest
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.exc import SQLAlchemyError

from tests import load_test_settings

load_test_settings()

from services.candidate.score_queue import ScoreTask
from settings import settings
from tasks.candidate.scoring import CandidateScoreRunner


class ScoreWorkerTests(unittest.IsolatedAsyncioTestCase):
    """评分执行由固定协程限制，退出时全部结束且保留借用的客户端。"""

    async def test_workers_drain_backlog_with_bounded_concurrency(self) -> None:
        """五份积压工作由两个协程逐项处理，满载时其余工作仍留在队列。"""
        pending = deque(str(index) for index in range(5))
        busy, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        active = peak = 0
        processed: list[str] = []

        async def claim(_candidate_id: str | None) -> ScoreTask | None:
            if not pending:
                return None
            return ScoreTask(pending.popleft(), "synthetic-claim", None)

        async def process(work: ScoreTask) -> None:
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == 2:
                busy.set()
            try:
                await release.wait()
                await asyncio.sleep(0)
                processed.append(work.candidate_id)
                if len(processed) == 5:
                    completed.set()
            finally:
                active -= 1

        async with httpx.AsyncClient() as client:
            runner = CandidateScoreRunner(client, AsyncMock())
            runner._queue = SimpleNamespace(claim=claim)
            with (
                patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 2),
                patch.object(settings, "CANDIDATE_SCORE_POLL_INTERVAL", 0.01),
                patch.object(runner, "_process", side_effect=process),
            ):
                async with asyncio.timeout(5), runner.workers():
                    await busy.wait()
                    self.assertEqual(active, 2)
                    self.assertEqual(len(pending), 3)
                    release.set()
                    await completed.wait()
            self.assertFalse(client.is_closed)
        self.assertEqual(peak, 2)
        self.assertEqual(active, 0)
        self.assertCountEqual(processed, [str(index) for index in range(5)])

    async def test_shutdown_waits_for_all_running_workers(self) -> None:
        """退出时取消并等待两个在途执行，未领取的工作仍保留在队列。"""
        pending = deque(str(index) for index in range(5))
        busy, blocked = asyncio.Event(), asyncio.Event()
        started = stopped = 0

        async def claim(_candidate_id: str | None) -> ScoreTask:
            return ScoreTask(pending.popleft(), "synthetic-claim", None)

        async def process(_work: ScoreTask) -> None:
            nonlocal started, stopped
            started += 1
            if started == 2:
                busy.set()
            try:
                await blocked.wait()
            finally:
                stopped += 1

        async with httpx.AsyncClient() as client:
            runner = CandidateScoreRunner(client, AsyncMock())
            runner._queue = SimpleNamespace(claim=claim)
            with (
                patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 2),
                patch.object(runner, "_process", side_effect=process),
            ):
                async with asyncio.timeout(5), runner.workers():
                    await busy.wait()
            self.assertFalse(client.is_closed)
        self.assertEqual(started, 2)
        self.assertEqual(stopped, 2)
        self.assertEqual(len(pending), 3)

    async def test_database_error_does_not_stop_queue_polling(self) -> None:
        """领取遇到数据库异常后按轮询间隔恢复，不丢失后续工作。"""
        calls = 0
        completed = asyncio.Event()

        async def claim(_candidate_id: str | None) -> ScoreTask | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SQLAlchemyError("synthetic-database-error")
            if calls == 2:
                return ScoreTask("pending", "synthetic-claim", None)
            return None

        async def process(_work: ScoreTask) -> None:
            completed.set()

        async with httpx.AsyncClient() as client:
            runner = CandidateScoreRunner(client, AsyncMock())
            runner._queue = SimpleNamespace(claim=claim)
            with (
                patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 1),
                patch.object(settings, "CANDIDATE_SCORE_POLL_INTERVAL", 0.01),
                patch.object(runner, "_process", side_effect=process) as execute,
            ):
                async with asyncio.timeout(5), runner.workers():
                    await completed.wait()
                execute.assert_awaited_once()
        self.assertGreaterEqual(calls, 2)
