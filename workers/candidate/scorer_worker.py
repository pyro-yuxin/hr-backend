"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分 Kafka Worker。
@description : 消费评分任务，读取候选人和当前简历解析结果，调用评分模型并保存当前评分。
@highlights : 评分不重复执行简历解析；任务状态、重试和 DLQ 均由数据库及 Kafka 持久化。
@problem : 模型服务不可用时任务会按配置重试，超过次数进入评分 DLQ。
"""

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime

import httpx
from loguru import logger

from models import AsyncSessionFactory
from models.candidate.model import CandidateStatusEnum
from models.resume.parse import ResumeParseStatus
from repositories.candidate.repository import CandidateRepo, CandidateScoreRepo
from repositories.candidate.score_task import CandidateScoreTaskRepo
from repositories.resume.parse import ResumeParseTaskRepo
from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.candidate.candidate_schema import CandidateSchema
from schemas.candidate.score_task_schema import CandidateScoreMessage
from services.candidate.scoring import create_score_model, score_application
from settings import settings
from utils.kafka_util import KafkaUtil


class CandidateScorer:
    """消费候选人评分消息并保存当前评分结果。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._score_model = create_score_model(client)
        self._dead_letter = KafkaUtil().create_producer()
        self._consumer = KafkaUtil().create_consumer(
            settings.KAFKA_CANDIDATE_SCORE_TOPIC,
            group_id=settings.KAFKA_CANDIDATE_SCORE_GROUP,
            value_deserializer=CandidateScoreMessage.model_validate_json,
        )

    async def run(self) -> None:
        """启动评分消费者并持续处理消息。"""
        await self._consumer.start()
        await self._dead_letter.start()
        try:
            async for message in self._consumer:
                await self._handle(message.value)
                await self._consumer.commit()
        finally:
            await self._consumer.stop()
            await self._dead_letter.stop()

    async def _handle(self, message: CandidateScoreMessage) -> None:
        """领取评分任务，读取简历解析结果并执行评分。"""
        # 1. 领任务
        async with AsyncSessionFactory() as session:
            async with session.begin():
                task = await CandidateScoreTaskRepo(session).claim(message.task_id)
                if task is None:
                    return
                candidate = await CandidateRepo(session).get_by_id(task.candidate_id)
                if candidate is None:
                    await CandidateScoreTaskRepo(session).fail(
                        task.id, "候选人记录不存在", dead=True
                    )
                    return
                candidate_snapshot = CandidateSchema.model_validate(candidate)
                parse_task = None
                if candidate.creator is None:
                    parse_task = await ResumeParseTaskRepo(session).get_by_resume_id(
                        candidate.resume_id
                    )
                deadline = task.deadline

        if candidate_snapshot.status != CandidateStatusEnum.APPLICATION:
            async with AsyncSessionFactory() as session:
                async with session.begin():
                    await CandidateScoreTaskRepo(session).skip(
                        message.task_id, "候选人已离开待初筛阶段"
                    )
            return

        if candidate_snapshot.creator is None:
            if parse_task is None or parse_task.status in {
                ResumeParseStatus.PENDING,
                ResumeParseStatus.QUEUED,
                ResumeParseStatus.PROCESSING,
            }:
                await self._wait_for_resume(message.task_id, "等待简历解析完成")
                return
            if parse_task.status in {
                ResumeParseStatus.FAILED,
                ResumeParseStatus.DEAD,
            }:
                await self._record_failure(message, "简历解析失败，暂时无法生成评分", dead=True)
                return
            attachment = AgentCandidateSchema.model_validate(parse_task.result or {})
        else:
            attachment = None

        # 2. 评分
        try:
            timeout = max(
                0, (deadline - datetime.now(UTC).replace(tzinfo=None)).total_seconds()
            )
            async with asyncio.timeout(timeout):
                score = await score_application(candidate_snapshot, self._score_model, attachment)
        except Exception as exc:
            logger.warning("候选人 {} 评分失败（{}）", message.candidate_id, type(exc).__name__)
            await self._record_failure(message, "评分服务调用失败，请稍后重试")
            return
        # 3. 保存评分信息
        async with AsyncSessionFactory() as session:
            async with session.begin():
                await CandidateScoreRepo(session).save_current_score(
                    message.candidate_id, score.model_dump()
                )
                await CandidateScoreTaskRepo(session).succeed(message.task_id)

    async def _wait_for_resume(self, task_id: str, error: str) -> None:
        """暂缓评分任务，等待简历解析完成后重新发布。"""
        async with AsyncSessionFactory() as session:
            async with session.begin():
                await CandidateScoreTaskRepo(session).wait_for_resume(task_id, error)

    async def _record_failure(
        self, message: CandidateScoreMessage, error: str, *, dead: bool = False
    ) -> None:
        """记录评分失败；超过重试次数后发送评分 DLQ。"""
        dead = dead or message.attempt + 1 > settings.KAFKA_CANDIDATE_SCORE_MAX_RETRIES
        async with AsyncSessionFactory() as session:
            async with session.begin():
                await CandidateScoreTaskRepo(session).fail(message.task_id, error, dead=dead)
        if dead:
            await self._dead_letter.send_and_wait(
                settings.KAFKA_CANDIDATE_SCORE_DLQ_TOPIC,
                key=message.candidate_id,
                value={**message.model_dump(mode="json"), "error": error},
            )


async def main() -> None:
    """创建评分模型客户端并启动独立 Worker。"""
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(trust_env=False))
        await CandidateScorer(client).run()


if __name__ == "__main__":
    asyncio.run(main())
