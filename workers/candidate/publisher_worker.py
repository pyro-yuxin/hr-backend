"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分 Kafka Outbox Worker。
@description : 发布数据库中的评分消息，保证候选人创建与评分任务最终一致。
@highlights : 使用数据库租约和 Kafka Broker 确认，重复消息由评分消费者幂等处理。
@problem : Kafka 已确认但数据库标记前进程崩溃时会重复发布。
"""

import asyncio

from loguru import logger

from models import AsyncSessionFactory
from repositories.candidate.score_task import CandidateScoreTaskRepo
from settings import settings
from utils.kafka_util import KafkaUtil


class CandidateScoreOutboxWorker:
    """轮询并发布候选人评分 Outbox 消息。"""

    def __init__(self) -> None:
        self._producer = KafkaUtil().create_producer()

    async def run(self) -> None:
        """启动 Producer 并持续发布评分消息。"""
        await self._producer.start()
        try:
            while True:
                published = await self._publish_one()
                if not published:
                    await asyncio.sleep(1)
        finally:
            await self._producer.stop()

    async def _publish_one(self) -> bool:
        """领取并发布一条评分消息。"""
        async with AsyncSessionFactory() as session:
            async with session.begin():
                repo = CandidateScoreTaskRepo(session)
                item = await repo.claim_outbox()
                if item is None:
                    return False
                outbox_id = item.id
                task_id = item.task_id
                payload = item.payload
                candidate_id = str(payload["candidate_id"])
        try:
            await self._producer.send_and_wait(
                settings.KAFKA_CANDIDATE_SCORE_TOPIC,
                key=candidate_id,
                value=payload,
            )
        except Exception as exc:
            logger.warning("候选人 {} 评分消息发布失败（{}）", candidate_id, type(exc).__name__)
            async with AsyncSessionFactory() as session:
                async with session.begin():
                    await CandidateScoreTaskRepo(session).retry_outbox(
                        outbox_id, str(exc), min(2 ** min(item.attempts, 5), 30)
                    )
            return True
        async with AsyncSessionFactory() as session:
            async with session.begin():
                await CandidateScoreTaskRepo(session).mark_outbox_published(outbox_id, task_id)
        return True


async def main() -> None:
    """启动独立评分 Outbox 发布进程。"""
    await CandidateScoreOutboxWorker().run()


if __name__ == "__main__":
    asyncio.run(main())
