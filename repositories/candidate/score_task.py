"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分任务和发布箱数据访问。
@description : 创建、领取、重试和完成候选人评分任务。
@highlights : 任务状态与 Kafka Outbox 在数据库中持久化，评分消费者支持重复投递幂等处理。
@problem : 模型调用在事务外执行，结果保存时必须再次校验任务状态。
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.candidate.score_task import (
    CandidateScoreOutboxModel,
    CandidateScoreTaskModel,
    CandidateScoreTaskStatus,
)
from schemas.candidate.score_task_schema import CandidateScoreMessage


def _utc_now() -> datetime:
    """返回数据库无时区列使用的 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


class CandidateScoreTaskRepo:
    """读写候选人评分任务和评分消息 Outbox。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        candidate_id: str,
        resume_id: str,
        deadline: datetime,
    ) -> CandidateScoreTaskModel:
        """创建一份当前评分任务及待发布消息。"""
        previous = await self.session.scalar(
            select(CandidateScoreTaskModel)
            .where(CandidateScoreTaskModel.candidate_id == candidate_id)
            .with_for_update()
        )
        if previous is not None:
            await self.session.execute(
                delete(CandidateScoreOutboxModel).where(
                    CandidateScoreOutboxModel.task_id == previous.id
                )
            )
            await self.session.execute(
                delete(CandidateScoreTaskModel).where(CandidateScoreTaskModel.id == previous.id)
            )
            await self.session.flush()
        task = CandidateScoreTaskModel(
            candidate_id=candidate_id,
            resume_id=resume_id,
            deadline=deadline,
            status=CandidateScoreTaskStatus.PENDING,
        )
        self.session.add(task)
        await self.session.flush()
        self.session.add(
            CandidateScoreOutboxModel(
                task_id=task.id,
                payload=self._payload(task, 0),
                available_at=_utc_now(),
            )
        )
        await self.session.flush()
        return task

    async def get(self, task_id: str) -> CandidateScoreTaskModel | None:
        """按任务 ID 查询评分任务。"""
        return await self.session.get(CandidateScoreTaskModel, task_id)

    async def get_by_candidate_id(self, candidate_id: str) -> CandidateScoreTaskModel | None:
        """按候选人 ID 查询当前评分任务。"""
        return await self.session.scalar(
            select(CandidateScoreTaskModel).where(
                CandidateScoreTaskModel.candidate_id == candidate_id
            )
        )

    async def retry(self, task_id: str) -> None:
        """将失败或死信任务重新排入评分 Outbox。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is None:
            return
        task.status = CandidateScoreTaskStatus.PENDING
        task.error = None
        task.finished_at = None
        await self._schedule(task, delay_seconds=0, message_attempt=0)

    async def claim(self, task_id: str) -> CandidateScoreTaskModel | None:
        """领取评分任务；重复消息和终态任务不重复执行。"""
        task = await self.session.scalar(
            select(CandidateScoreTaskModel)
            .where(CandidateScoreTaskModel.id == task_id)
            .with_for_update()
        )
        if task is None or task.status in {
            CandidateScoreTaskStatus.PROCESSING,
            CandidateScoreTaskStatus.SUCCEEDED,
            CandidateScoreTaskStatus.SKIPPED,
            CandidateScoreTaskStatus.DEAD,
        }:
            return None
        task.status = CandidateScoreTaskStatus.PROCESSING
        task.attempt += 1
        task.started_at = _utc_now()
        task.error = None
        return task

    async def mark_queued(self, task_id: str) -> None:
        """标记评分消息已进入 Kafka。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is not None and task.status == CandidateScoreTaskStatus.PENDING:
            task.status = CandidateScoreTaskStatus.QUEUED

    async def wait_for_resume(self, task_id: str, error: str) -> None:
        """等待简历解析完成，并重新安排评分消息。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is None:
            return
        task.status = CandidateScoreTaskStatus.WAITING_FOR_RESUME
        task.error = error[:500]
        await self._schedule(task, delay_seconds=5, message_attempt=0)

    async def succeed(self, task_id: str) -> None:
        """将评分任务标记为成功。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is not None:
            task.status = CandidateScoreTaskStatus.SUCCEEDED
            task.error = None
            task.finished_at = _utc_now()

    async def skip(self, task_id: str, error: str | None = None) -> None:
        """将已不需要评分的任务标记为跳过。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is not None:
            task.status = CandidateScoreTaskStatus.SKIPPED
            task.error = error
            task.finished_at = _utc_now()

    async def fail(self, task_id: str, error: str, *, dead: bool) -> None:
        """保存评分失败并按结果进入重试或死信状态。"""
        task = await self.session.get(CandidateScoreTaskModel, task_id, with_for_update=True)
        if task is None:
            return
        task.error = error[:500]
        if dead:
            task.status = CandidateScoreTaskStatus.DEAD
            task.finished_at = _utc_now()
            return
        task.status = CandidateScoreTaskStatus.PENDING
        await self._schedule(task, delay_seconds=min(2 ** min(task.attempt, 5), 30))

    async def claim_outbox(self) -> CandidateScoreOutboxModel | None:
        """领取一条到期的评分消息发布箱记录。"""
        now = _utc_now()
        item = await self.session.scalar(
            select(CandidateScoreOutboxModel)
            .where(
                CandidateScoreOutboxModel.available_at <= now,
                or_(
                    CandidateScoreOutboxModel.status == "pending",
                    CandidateScoreOutboxModel.status == "processing",
                ),
            )
            .order_by(CandidateScoreOutboxModel.created_at)
            .with_for_update(skip_locked=True)
        )
        if item is None:
            return None
        item.status = "processing"
        item.attempts += 1
        item.available_at = now + timedelta(seconds=60)
        return item

    async def mark_outbox_published(self, outbox_id: str, task_id: str) -> None:
        """标记评分消息已发布，并同步任务状态。"""
        item = await self.session.get(CandidateScoreOutboxModel, outbox_id, with_for_update=True)
        if item is not None:
            item.status = "published"
            item.published_at = _utc_now()
            item.error = None
        await self.mark_queued(task_id)

    async def retry_outbox(self, outbox_id: str, error: str, delay_seconds: int) -> None:
        """恢复评分发布箱记录并安排下一次发送。"""
        item = await self.session.get(CandidateScoreOutboxModel, outbox_id, with_for_update=True)
        if item is not None:
            item.status = "pending"
            item.available_at = _utc_now() + timedelta(seconds=delay_seconds)
            item.error = error[:500]

    async def _schedule(
        self,
        task: CandidateScoreTaskModel,
        delay_seconds: int,
        message_attempt: int | None = None,
    ) -> None:
        """更新现有评分 Outbox，避免同一任务产生多条待发布消息。"""
        attempt = task.attempt if message_attempt is None else message_attempt
        outbox = await self.session.scalar(
            select(CandidateScoreOutboxModel)
            .where(CandidateScoreOutboxModel.task_id == task.id)
            .with_for_update()
        )
        if outbox is None:
            outbox = CandidateScoreOutboxModel(
                task_id=task.id,
                payload=self._payload(task, attempt),
                available_at=_utc_now(),
            )
            self.session.add(outbox)
        else:
            outbox.payload = self._payload(task, attempt)
            outbox.status = "pending"
            outbox.available_at = _utc_now() + timedelta(seconds=delay_seconds)
            outbox.error = None
        await self.session.flush()

    @staticmethod
    def _payload(task: CandidateScoreTaskModel, attempt: int) -> dict[str, object]:
        """生成只包含标识的评分 Kafka 消息。"""
        return CandidateScoreMessage(
            task_id=task.id,
            candidate_id=task.candidate_id,
            resume_id=task.resume_id,
            requested_at=datetime.now(UTC),
            attempt=attempt,
        ).model_dump(mode="json")
