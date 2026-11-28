"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析 Kafka Worker。
@description : 独立消费 Kafka 简历解析任务并保存 PostgreSQL 解析结果。
@highlights : Kafka 至少一次投递，数据库终态和任务行锁保证重复消息幂等。
@problem : Kafka 或 OSS 不可用时 Worker 需要在进程管理器中重启。
"""

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime

import httpx
from loguru import logger

from models import AsyncSessionFactory
from repositories.resume.parse import ResumeParseTaskRepo
from schemas.resume.document_schema import ResumeParseMessage
from services.resume.parse import ResumeParseService
from settings import settings
from utils.kafka_util import KafkaUtil
from utils.storage.oss_util import OssUtil


class ResumeParserWorker:
    """消费并执行简历解析任务。"""

    def __init__(self, parser: ResumeParseService) -> None:
        self._parser = parser
        kafka = KafkaUtil()
        self._consumer = kafka.create_consumer(
            settings.KAFKA_RESUME_PARSE_TOPIC,
            group_id=settings.KAFKA_RESUME_PARSE_GROUP,
            value_deserializer=ResumeParseMessage.model_validate_json,
        )
        self._dead_letter = kafka.create_producer()

    async def run(self) -> None:
        """启动消费者并持续处理解析消息。"""
        await self._consumer.start()
        await self._dead_letter.start()
        try:
            async for message in self._consumer:
                await self._handle(message.value)
                await self._consumer.commit()
        finally:
            await self._consumer.stop()
            await self._dead_letter.stop()

    async def _handle(self, message: ResumeParseMessage) -> None:
        """领取任务、执行解析并保存结果。"""
        async with AsyncSessionFactory() as session:
            async with session.begin():
                # 1. 领取一个待处理的简历解析的任务
                task = await ResumeParseTaskRepo(session).claim(message.task_id)
                if task is None:
                    return
                file_path = task.file_path
                deadline = task.deadline

        try:
            timeout = max(
                0, (deadline - datetime.now(UTC).replace(tzinfo=None)).total_seconds()
            )
            async with asyncio.timeout(timeout):
                # 2. 处理简历解析任务
                result = await self._parser.parse(file_path, message.task_id)
        except Exception as exc:
            logger.warning("简历解析任务 {} 失败（{}）", message.task_id, type(exc).__name__)
            await self._record_failure(message, str(exc))
            return

        async with AsyncSessionFactory() as session:
            async with session.begin():
                # 3. 更新简历解析任务数据库记录
                await ResumeParseTaskRepo(session).succeed(
                    message.task_id, result.model_dump(mode="json")
                )

    async def _record_failure(self, message: ResumeParseMessage, error: str) -> None:
        """按次数重发失败任务，超过上限后发送死信并结束任务。"""
        next_attempt = message.attempt + 1
        dead = next_attempt > settings.KAFKA_RESUME_PARSE_MAX_RETRIES
        async with AsyncSessionFactory() as session:
            async with session.begin():
                await ResumeParseTaskRepo(session).fail(message.task_id, error, dead=dead)
        # 1. 超过最大重试次数，发送该任务信息到死信队列
        if dead:
            await self._dead_letter.send_and_wait(
                settings.KAFKA_RESUME_PARSE_DLQ_TOPIC,
                value={**message.model_dump(mode="json"), "error": error},
            )
            return
        # 2. 指数退避一段时间并重新尝试发送消息到简历解析kafka队列
        await asyncio.sleep(min(2**message.attempt, 30))
        await self._dead_letter.send_and_wait(
            settings.KAFKA_RESUME_PARSE_TOPIC,
            key=message.resume_id,
            value={**message.model_dump(mode="json"), "attempt": next_attempt},
        )


async def main() -> None:
    """创建 Worker 资源并启动 Kafka 消费循环。"""
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(trust_env=False))
        storage = await stack.enter_async_context(
            OssUtil.connection(
                region=settings.OSS_REGION,
                endpoint=settings.OSS_ENDPOINT,
                bucket=settings.OSS_BUCKET_NAME,
                access_key_id=settings.OSS_ACCESS_KEY_ID,
                access_key_secret=settings.OSS_ACCESS_KEY_SECRET.get_secret_value(),
                prefix=settings.OSS_OBJECT_PREFIX,
                connect_timeout=settings.OSS_CONNECT_TIMEOUT,
                read_timeout=settings.OSS_READ_TIMEOUT,
                max_connections=settings.OSS_MAX_CONNECTIONS,
                max_attempts=settings.OSS_MAX_ATTEMPTS,
                operation_timeout=settings.OSS_OPERATION_TIMEOUT,
            )
        )
        await ResumeParserWorker(ResumeParseService(client, storage)).run()


if __name__ == "__main__":
    asyncio.run(main())
