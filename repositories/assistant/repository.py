"""
@Time : 2026/11/19 17:35
@Author : yuxin
@description : 查询招聘会话、操作清单和执行租约。
@highlights : 会话按所有者和删除状态筛选，执行和恢复沿用同一事务的行锁。
@problem : 调用方负责事务提交或回滚。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import load_only

from models.assistant.model import (
    AssistantActionPlan,
    AssistantConversation,
    AssistantPlanStatus,
)
from repositories import BaseRepo


class AssistantRepo(BaseRepo):
    """管理招聘助手的会话历史和操作清单记录。"""

    async def list_conversations(self, owner_id: str, limit: int) -> list[AssistantConversation]:
        """查询成员本人最近更新的有效会话摘要。

        Args:
            owner_id: 会话所有者 ID。
            limit: 最大返回数量。

        Returns:
            按更新时间倒序排列的未删除会话。
        """
        stmt = (
            select(AssistantConversation)
            .where(
                AssistantConversation.owner_id == owner_id,
                AssistantConversation.deleted_at.is_(None),
            )
            .options(
                load_only(
                    AssistantConversation.id,
                    AssistantConversation.title,
                    AssistantConversation.created_at,
                    AssistantConversation.updated_at,
                )
            )
            .order_by(AssistantConversation.updated_at.desc())
            .limit(limit)
        )
        return list(await self.session.scalars(stmt))

    async def is_current_run(
        self, owner_id: str, conversation_id: str, token: str, now: datetime
    ) -> bool:
        """判断成员是否仍持有指定会话的回复租约。

        Args:
            owner_id: 会话所有者 ID。
            conversation_id: 会话 ID。
            token: 本轮回复的租约令牌。
            now: 判断租约是否到期的北京时间。

        Returns:
            会话有效、令牌匹配且租约未过期时为 True。
        """
        stmt = select(AssistantConversation.id).where(
            AssistantConversation.id == conversation_id,
            AssistantConversation.owner_id == owner_id,
            AssistantConversation.deleted_at.is_(None),
            AssistantConversation.run_token == token,
            AssistantConversation.run_until > now,
        )
        return await self.session.scalar(stmt) is not None

    async def get_owned_conversation(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        for_update: bool = False,
        include_deleted: bool = False,
    ) -> AssistantConversation | None:
        """按所有者和会话编号读取会话。

        Args:
            owner_id: 会话所有者 ID。
            conversation_id: 会话 ID。
            for_update: 是否锁定会话行。
            include_deleted: 是否包含供幂等删除核对的历史记录。

        Returns:
            匹配的会话，无匹配时为 None。
        """
        stmt = select(AssistantConversation).where(
            AssistantConversation.id == conversation_id, AssistantConversation.owner_id == owner_id
        )
        if not include_deleted:
            stmt = stmt.where(AssistantConversation.deleted_at.is_(None))
        if for_update:
            stmt = stmt.with_for_update()
        return await self.session.scalar(stmt)

    async def lock_conversation(self, conversation_id: str) -> AssistantConversation | None:
        """锁定指定会话供后台任务核对租约和保存回执。

        Args:
            conversation_id: 任务所属会话 ID。

        Returns:
            匹配的会话，缺失时为 None。
        """
        return await self.session.scalar(
            select(AssistantConversation)
            .where(AssistantConversation.id == conversation_id)
            .with_for_update()
        )

    async def list_plans(self, conversation_id: str, limit: int) -> list[AssistantActionPlan]:
        """读取会话中按创建时间排序的操作清单。

        Args:
            conversation_id: 会话 ID。
            limit: 最大返回数量。

        Returns:
            按创建时间升序排列的清单。
        """
        stmt = (
            select(AssistantActionPlan)
            .where(AssistantActionPlan.conversation_id == conversation_id)
            .order_by(AssistantActionPlan.created_at)
            .limit(limit)
        )
        return list(await self.session.scalars(stmt))

    async def lock_active_plans(self, conversation_id: str) -> list[AssistantActionPlan]:
        """锁定会话内待确认或执行中的清单。

        Args:
            conversation_id: 已锁定的会话 ID。

        Returns:
            本次事务锁定的清单。
        """
        stmt = (
            select(AssistantActionPlan)
            .where(
                AssistantActionPlan.conversation_id == conversation_id,
                AssistantActionPlan.status.in_(
                    (AssistantPlanStatus.PENDING, AssistantPlanStatus.EXECUTING)
                ),
            )
            .with_for_update()
        )
        return list(await self.session.scalars(stmt))

    async def lock_expired_plans(
        self, conversation_id: str, now: datetime
    ) -> list[AssistantActionPlan]:
        """锁定执行租约已过期的清单供服务恢复。

        Args:
            conversation_id: 已锁定的会话 ID。
            now: 用于判定租约到期的北京时间。

        Returns:
            需要恢复的清单。
        """
        stmt = (
            select(AssistantActionPlan)
            .where(
                AssistantActionPlan.conversation_id == conversation_id,
                AssistantActionPlan.status == AssistantPlanStatus.EXECUTING,
                AssistantActionPlan.execution_until <= now,
            )
            .with_for_update()
        )
        return list(await self.session.scalars(stmt))

    async def has_executing_plan(self, conversation_id: str) -> bool:
        """判断会话是否有执行中的清单。

        Args:
            conversation_id: 会话 ID。

        Returns:
            存在执行中的清单时为 True。
        """
        stmt = (
            select(AssistantActionPlan.id)
            .where(
                AssistantActionPlan.conversation_id == conversation_id,
                AssistantActionPlan.status == AssistantPlanStatus.EXECUTING,
            )
            .limit(1)
        )
        return await self.session.scalar(stmt) is not None

    async def get_plan_conversation_id(self, plan_id: str) -> str | None:
        """查找清单所属会话，供调用方先锁会话再锁清单。

        Args:
            plan_id: 操作清单 ID。

        Returns:
            所属会话 ID，清单不存在时为 None。
        """
        return await self.session.scalar(
            select(AssistantActionPlan.conversation_id).where(AssistantActionPlan.id == plan_id)
        )

    async def lock_plan(self, plan_id: str) -> AssistantActionPlan | None:
        """锁定指定操作清单供当前事务更新。

        Args:
            plan_id: 操作清单 ID。

        Returns:
            对应的清单，不存在时为 None。
        """
        return await self.session.scalar(
            select(AssistantActionPlan).where(AssistantActionPlan.id == plan_id).with_for_update()
        )
