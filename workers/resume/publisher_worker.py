"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析 Kafka Outbox Worker。
@description : 发布数据库 Outbox 中的解析消息，保证任务提交与 Kafka 发布最终一致。
@highlights : 使用数据库租约和 Kafka Broker 确认，进程崩溃后可重新领取未完成消息。
@problem : Kafka 已确认但数据库标记前进程崩溃时会重复发布，消费者必须保持幂等。
"""

import asyncio

from loguru import logger

from models import AsyncSessionFactory
from repositories.resume.parse import ResumeParseOutboxRepo
from settings import settings
from utils.kafka_util import KafkaUtil


class ResumeParseOutboxWorker:
    """轮询并发布简历解析 Outbox 消息。"""

    def __init__(self) -> None:
        self._producer = KafkaUtil().create_producer()

    async def run(self) -> None:
        """启动 Producer 并持续发布待处理消息。"""
        await self._producer.start()
        try:
            while True:
                published = await self._publish_one()
                if not published:
                    await asyncio.sleep(1)
        finally:
            await self._producer.stop()

    async def _publish_one(self) -> bool:
        """领取并发布一条消息；失败时按退避时间重新入队。"""
        async with AsyncSessionFactory() as session:
            # 1. 从发布箱取出一条可以发布到kafka的记录
            async with session.begin():
                item = await ResumeParseOutboxRepo(session).claim()
                if item is None:
                    return False
                outbox_id = item.id
                task_id = item.task_id
                payload = item.payload
                resume_id = str(payload["resume_id"])
                attempts = item.attempts
        try:
            # 2. 尝试推送kafka
            await self._producer.send_and_wait(
                settings.KAFKA_RESUME_PARSE_TOPIC,
                key=resume_id,
                value=payload,
            )
        except Exception as exc:
            logger.warning("解析任务 {} 发布失败（{}）", task_id, type(exc).__name__)
            async with AsyncSessionFactory() as session:
                async with session.begin():
                    # 3. 简历解析任务kafka推送失败，指数退避一段时间并修改发布箱状态
                    await ResumeParseOutboxRepo(session).retry(
                        outbox_id, str(exc), min(2 ** min(attempts, 5), 30)
                    )
            return True
        async with AsyncSessionFactory() as session:
            # 4. 发送成功，更新状态
            async with session.begin():
                await ResumeParseOutboxRepo(session).published(outbox_id, task_id)
        return True


async def main() -> None:
    """启动独立 Outbox 发布进程。"""
    await ResumeParseOutboxWorker().run()


if __name__ == "__main__":
    asyncio.run(main())
