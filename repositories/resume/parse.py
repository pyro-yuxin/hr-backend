"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析任务和发布箱数据访问。
@description : 原子创建解析任务，领取 Kafka 发布箱消息并保存解析状态。
@highlights : 任务与 Outbox 同事务写入，Kafka 重复投递由任务终态和行锁幂等处理。
@problem : 外部模型和 Kafka 调用均在数据库事务之外执行。
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.resume.parse import (
    ResumeParseOutboxModel,
    ResumeParseOutboxStatus,
    ResumeParseStatus,
    ResumeParseTaskModel,
)


class ResumeParseTaskRepo:
    """读写简历解析任务及其 Kafka 发布箱。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        task_id: str,
        resume_id: str,
        file_path: str,
        deadline: datetime,
    ) -> ResumeParseTaskModel:
        """原子创建当前解析任务和待发布消息。"""
        previous = await self.session.scalar(
            select(ResumeParseTaskModel)
            .where(ResumeParseTaskModel.resume_id == resume_id)
            .with_for_update()
        )
        if previous is not None:
            await self.session.execute(
                delete(ResumeParseOutboxModel).where(
                    ResumeParseOutboxModel.task_id == previous.id
                )
            )
            await self.session.execute(
                delete(ResumeParseTaskModel).where(ResumeParseTaskModel.id == previous.id)
            )
            await self.session.flush()
        task = ResumeParseTaskModel(
            id=task_id,
            resume_id=resume_id,
            file_path=file_path,
            deadline=deadline,
            status=ResumeParseStatus.PENDING,
        )
        self.session.add(task)
        await self.session.flush()
        self.session.add(
            ResumeParseOutboxModel(
                task_id=task_id,
                payload={
                    "task_id": task_id,
                    "resume_id": resume_id,
                    "file_path": file_path,
                    "requested_at": datetime.now(UTC).isoformat(),
                    "attempt": 0,
                },
                available_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        await self.session.flush()
        return task

    async def get(self, task_id: str) -> ResumeParseTaskModel | None:
        """读取指定解析任务。"""
        return await self.session.get(ResumeParseTaskModel, task_id)

    async def get_by_resume_id(self, resume_id: str) -> ResumeParseTaskModel | None:
        """读取简历当前解析任务。"""
        return await self.session.scalar(
            select(ResumeParseTaskModel).where(ResumeParseTaskModel.resume_id == resume_id)
        )

    async def claim(self, task_id: str) -> ResumeParseTaskModel | None:
        """锁定并领取未完成任务；重复投递或终态任务不重复执行。"""
        task = await self.session.scalar(
            select(ResumeParseTaskModel)
            .where(ResumeParseTaskModel.id == task_id)
            .with_for_update()
        )
        if task is None or task.status in {
            ResumeParseStatus.PROCESSING,
            ResumeParseStatus.SUCCEEDED,
            ResumeParseStatus.DEAD,
        }:
            return None
        task.status = ResumeParseStatus.PROCESSING
        task.attempt += 1
        task.started_at = datetime.now(UTC).replace(tzinfo=None)
        task.error = None
        return task

    async def succeed(self, task_id: str, result: dict) -> None:
        """保存最新解析结果并结束任务。"""
        task = await self.session.get(ResumeParseTaskModel, task_id, with_for_update=True)
        if task is None:
            return
        task.status = ResumeParseStatus.SUCCEEDED
        task.result = result
        task.finished_at = datetime.now(UTC).replace(tzinfo=None)
        task.error = None

    async def fail(self, task_id: str, error: str, *, dead: bool) -> None:
        """保存解析错误并将任务标记为失败或死信。"""
        task = await self.session.get(ResumeParseTaskModel, task_id, with_for_update=True)
        if task is None:
            return
        task.status = ResumeParseStatus.DEAD if dead else ResumeParseStatus.FAILED
        task.error = error[:500]
        task.finished_at = datetime.now(UTC).replace(tzinfo=None) if dead else None


class ResumeParseOutboxRepo:
    """领取和更新简历解析 Kafka 发布箱。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def claim(self, lease_seconds: int = 60) -> ResumeParseOutboxModel | None:
        """领取一条到期的发布箱消息，并设置租约防止并发发布。"""
        now = datetime.now(UTC).replace(tzinfo=None)
        item = await self.session.scalar(
            select(ResumeParseOutboxModel)
            .where(
                ResumeParseOutboxModel.available_at <= now,
                or_(
                    ResumeParseOutboxModel.status == ResumeParseOutboxStatus.PENDING,
                    ResumeParseOutboxModel.status == ResumeParseOutboxStatus.PROCESSING,
                ),
            )
            .order_by(ResumeParseOutboxModel.created_at)
            .with_for_update(skip_locked=True)
        )
        if item is None:
            return None
        item.status = ResumeParseOutboxStatus.PROCESSING
        item.attempts += 1
        item.available_at = now + timedelta(seconds=lease_seconds)
        return item

    async def published(self, outbox_id: str, task_id: str) -> None:
        """标记消息发布成功，并将解析任务置为 queued。"""
        item = await self.session.get(ResumeParseOutboxModel, outbox_id, with_for_update=True)
        if item is not None:
            item.status = ResumeParseOutboxStatus.PUBLISHED
            item.published_at = datetime.now(UTC).replace(tzinfo=None)
            item.error = None
        task = await self.session.get(ResumeParseTaskModel, task_id, with_for_update=True)
        if task is not None and task.status == ResumeParseStatus.PENDING:
            task.status = ResumeParseStatus.QUEUED

    async def retry(self, outbox_id: str, error: str, delay_seconds: int) -> None:
        """恢复发布箱待发布状态并安排下一次尝试。"""
        item = await self.session.get(ResumeParseOutboxModel, outbox_id, with_for_update=True)
        if item is not None:
            item.status = ResumeParseOutboxStatus.PENDING
            item.available_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(
                seconds=delay_seconds
            )
            item.error = error[:500]
