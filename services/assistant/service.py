"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 招聘助手业务服务
@description : 管理招聘对话、待执行清单及逐项执行。
@highlights : 数据库短事务维护归属、租约和执行快照；模型及外部操作在事务外调用。
@problem : 进程中断或外部写入结果不确定时标记需核对，不自动重放。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime, timedelta
from html import escape
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
from fastapi import HTTPException
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from agents.assistant.memory import ChatMemory, MemorySummaryError
from agents.assistant.runtime import AssistantRuntime
from agents.common.chat_models import create_chat_model
from agents.common.observability import agent_run
from models import AsyncSessionFactory
from models.assistant.model import (
    AssistantActionPlan,
    AssistantActionStatus,
    AssistantConversation,
    AssistantPlanStatus,
)
from models.candidate.model import CandidateStatusEnum as Status
from models.interview.model import InterviewSchedulingStatusEnum
from models.user.model import UserModel
from repositories.assistant.repository import AssistantRepo
from repositories.candidate.repository import CandidateRepo
from repositories.interview.repository import InterviewRepo
from schemas.assistant.assistant_schema import ActionDraft
from schemas.candidate.candidate_schema import CandidateSchema
from services.assistant.data import AssistantDataService, assistant_actor
from services.candidate.screening import CandidateScreeningService
from services.common.cache import HRCache
from services.email.application import application_subject, interview_email_content
from services.interview.service import BEIJING, MAIL_REJECTED, InterviewService
from services.organization.positions import PositionService
from settings import settings
from utils.cache.redis_util import RedisUtil

if TYPE_CHECKING:
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from agents.assistant.agent import AssistantAgents
    from agents.mcp.client import RecruitmentMCPClient


_LEASE_GRACE_SECONDS = 30  # 执行截止后留给取消、结果落库及释放执行权的时间。


def _now() -> datetime:
    return datetime.now(BEIJING).replace(tzinfo=None)


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=BEIJING).isoformat()


def _model_error_message(exc: BaseException) -> str:
    """将助手处理异常转换为可向用户展示的提示。

    Args:
        exc: 本轮发生的异常，也可以是 MCP 任务组抛出的异常组。

    Returns:
        与故障类型对应的中文提示，未知错误使用通用提示。
    """
    from openai import APIConnectionError, APIStatusError

    if isinstance(exc, BaseExceptionGroup):
        return _model_error_message(exc.exceptions[0])
    if isinstance(exc, MemorySummaryError):
        return "历史摘要未能生成，本轮未继续处理。原始记录已保留，请稍后重试或调整摘要预算。"
    if isinstance(exc, TimeoutError):
        return "本轮处理超时，请缩小候选人范围后重试。"
    if isinstance(exc, APIConnectionError):
        return "模型服务连接失败或超时，请检查服务连接后重试。"
    if isinstance(exc, APIStatusError):
        if exc.code == "AllocationQuota.FreeTierOnly":
            return "助手模型的免费额度不可用，请联系管理员调整模型或额度。"
        if exc.code == "Arrearage":
            return "百炼因账单状态拒绝调用，请核对账户账单状态后重试。"
        if exc.status_code in (401, 403, 404):
            return "模型服务拒绝访问，请联系管理员检查模型配置与权限。"
        if exc.status_code == 429:
            return "模型调用受限，请核对模型额度或稍后重试。"
        if exc.status_code == 400:
            return "当前模型未接受工具调用，请联系管理员检查模型能力与配置。"
    return "本轮处理未完成，请稍后再试。"


def _receipt_text(value: str) -> str:
    """将服务回执中的普通数据转为单行 Markdown 字面文本，避免名称伪造额外结果。"""
    text = escape(" ".join(value.splitlines()), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|~>\-])", r"\\\1", text)


class AssistantService:
    """负责招聘助手会话、待执行操作清单及其执行结果。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        redis: RedisUtil,
        *,
        mcp_client: RecruitmentMCPClient,
        checkpointer: BaseCheckpointSaver,
        sessions: sessionmaker[AsyncSession] = AsyncSessionFactory,
        agents: AssistantAgents | None = None,
        interviews: InterviewService | None = None,
    ) -> None:
        """创建处理招聘会话和操作清单的服务。

        Args:
            client: 应用共享的异步 HTTP 客户端。
            redis: 用于招聘业务缓存的 Redis 客户端。
            mcp_client: 当前 Web 进程共享的招聘工具客户端。
            checkpointer: 按招聘会话持久化短期记忆的存储。
            sessions: 业务数据库的异步会话工厂。
            agents: 可选的招聘助手实例，默认在首次对话时创建。
            interviews: 可选的面试服务，默认使用当前客户端、缓存和会话工厂创建。
        """
        self.sessions = sessions
        self.redis = redis
        self._client = client
        self._mcp_client = mcp_client
        self._agents = agents
        # 上下文管理工具
        self._memory = ChatMemory(
            create_chat_model(
                settings.ASSISTANT_MODEL,
                client,
                timeout=settings.ASSISTANT_MODEL_TIMEOUT,
                max_tokens=settings.ASSISTANT_SUMMARY_MAX_TOKENS,
                provider=settings.ASSISTANT_MODEL_PROVIDER,
            ),
            checkpointer,
        )
        self.interviews = (
            interviews
            if interviews is not None
            else InterviewService(client, HRCache(redis), sessions)
        )
        self._slots = asyncio.BoundedSemaphore(settings.ASSISTANT_MAX_CONCURRENT)

    async def _conversation(
        self,
        session: AsyncSession,
        actor_id: str,
        conversation_id: str,
        *,
        lock: bool = False,
    ) -> tuple[AssistantConversation, UserModel]:
        """获取当前操作者有权读取的会话及其账户。

        Args:
            session: 当前业务数据库会话。
            actor_id: 操作者的用户 ID。
            conversation_id: 招聘会话 ID。
            lock: 是否锁定会话行，并为执行租约已过期的清单生成回执。

        Returns:
            招聘会话和通过权限校验的操作者账户。

        Raises:
            HTTPException: 账户无权使用助手、会话已删除或不属于当前账号。
        """
        actor = await assistant_actor(session, actor_id)
        repo = AssistantRepo(session)
        conversation = await repo.get_owned_conversation(actor_id, conversation_id, for_update=lock)
        if conversation is None:
            raise HTTPException(404, "会话不存在")
        if lock:
            # 进程崩溃时没有 finally；首个访问者在相同锁序下收尾，不重放外部操作。
            abandoned = await repo.lock_expired_plans(conversation_id, _now())
            for plan in abandoned:
                self._finalize_locked(conversation, plan)
        return conversation, actor

    @staticmethod
    def _conversation_summary(conversation: AssistantConversation) -> dict:
        return {
            "id": conversation.id,
            "title": conversation.title,
            "created_at": _iso(conversation.created_at),
            "updated_at": _iso(conversation.updated_at),
        }

    @staticmethod
    def _action_plan_summary(plan: AssistantActionPlan) -> dict:
        """返回脱敏的清单快照，超过有效期限的待执行清单展示为已过期。"""
        status = AssistantPlanStatus(plan.status)
        actions = deepcopy(plan.actions)
        if status == AssistantPlanStatus.PENDING and plan.expires_at <= _now():
            status = AssistantPlanStatus.EXPIRED
        for action in actions:
            action.pop("expected_status", None)
            action.pop("interviewer_id", None)
        return {
            "id": plan.id,
            "conversation_id": plan.conversation_id,
            "version": plan.version,
            "status": status.value,
            "created_at": _iso(plan.created_at),
            "expires_at": _iso(plan.expires_at),
            "actions": actions,
        }

    async def list_conversations(self, actor_id: str) -> list[dict]:
        """列出当前员工有权查看的最近会话。

        Args:
            actor_id: 当前员工 ID。

        Returns:
            按更新时间倒序排列的会话摘要，仅包含未删除的本人会话。

        Raises:
            HTTPException: 员工账号已停用或没有招聘助手权限。
        """
        async with self.sessions.begin() as session:
            await assistant_actor(session, actor_id)
            rows = await AssistantRepo(session).list_conversations(
                actor_id, settings.ASSISTANT_CONVERSATION_LIST_LIMIT
            )
            return [self._conversation_summary(row) for row in rows]

    async def create_conversation(self, actor_id: str) -> dict:
        """创建属于当前 HR 的空会话。"""
        async with self.sessions.begin() as session:
            # 与权限变更共享成员锁序，先获得成员锁的一方决定新会话属于哪次授权。
            await assistant_actor(session, actor_id, for_share=True)
            conversation = AssistantConversation(
                owner_id=actor_id,
                title="新对话",
                messages=[],
                created_at=_now(),
                updated_at=_now(),
            )
            await AssistantRepo(session).save(conversation)
            return {**self._conversation_summary(conversation), "messages": [], "plans": []}

    async def rename_conversation(self, actor_id: str, conversation_id: str, title: str) -> dict:
        """锁定本人可见的会话，保存用户标题并返回摘要；无权读取时抛出 HTTP 错误。"""
        async with self.sessions.begin() as session:
            conversation, _ = await self._conversation(
                session, actor_id, conversation_id, lock=True
            )
            conversation.title = title
            conversation.updated_at = _now()
            return self._conversation_summary(conversation)

    async def delete_conversation(self, actor_id: str, conversation_id: str) -> None:
        """逻辑删除本人会话并取消待执行清单；不存在或越权返回 404，仍在处理返回 409。

        保留已执行操作的记录供回执收尾和核对，重复删除返回成功。
        """
        async with self.sessions.begin() as session:
            await assistant_actor(session, actor_id)
            # 与发消息、执行清单保持相同的会话→清单锁序，避免删除与外部操作同时开始。
            repo = AssistantRepo(session)
            conversation = await repo.get_owned_conversation(
                actor_id, conversation_id, for_update=True, include_deleted=True
            )
            if conversation is None:
                raise HTTPException(404, "会话不存在")
            if conversation.deleted_at is not None:
                return
            if (
                conversation.run_token and conversation.run_until
                and conversation.run_until > _now()
            ):
                raise HTTPException(409, "助手正在回复，请等待回复结束后删除")
            plans = await repo.lock_active_plans(conversation_id)
            if any(
                plan.status == AssistantPlanStatus.EXECUTING
                and (plan.execution_until is None or plan.execution_until > _now())
                for plan in plans
            ):
                raise HTTPException(409, "对话中有正在执行的操作，请刷新核对执行结果后删除")
            for plan in plans:
                if plan.status == AssistantPlanStatus.EXECUTING:
                    # 过期执行租约按原有恢复规则收尾，保留待核对结果供迟到任务读取。
                    self._finalize_locked(conversation, plan)
                    continue
                plan.status = AssistantPlanStatus.CANCELLED
                plan.updated_at = _now()
            conversation.deleted_at = _now()
            conversation.run_token = None
            conversation.run_until = None

    async def get_conversation(self, actor_id: str, conversation_id: str) -> dict:
        """返回本人会话信息，消息和操作清单；不向前端暴露运行令牌。"""
        async with self.sessions.begin() as session:
            conversation, _ = await self._conversation(
                session, actor_id, conversation_id, lock=True
            )
            plans = await AssistantRepo(session).list_plans(
                conversation_id, settings.ASSISTANT_PLAN_LIST_LIMIT
            )
            messages = [
                {k: v for k, v in message.items() if k != "accessed_candidate_ids"}
                for message in conversation.messages
            ]
            return {
                **self._conversation_summary(conversation),
                "messages": messages,
                "is_processing": bool(
                    conversation.run_token
                    and conversation.run_until
                    and conversation.run_until > _now()
                ),
                "plans": [self._action_plan_summary(plan) for plan in plans],
            }

    async def message(
        self,
        actor_id: str,
        conversation_id: str,
        content: str,
        on_text: Callable[[str], Awaitable[None]] | None = None,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict:
        """回复用户在招聘会话中提出的问题，并保存本轮聊天记录。

        Args:
            actor_id: 发言用户的 ID。
            conversation_id: 该用户拥有的招聘会话 ID。
            content: 本轮用户消息正文。
            on_text: 可选的异步回调，逐段接收助手的公开回复。
            on_progress: 可选的异步回调，接收本轮处理进度。

        Returns:
            当前用户可见的会话详情，含聊天记录、操作清单和处理状态。模型失败时，
            聊天记录包含本轮错误提示。

        Raises:
            HTTPException: 会话不可访问、会话或清单正在处理，或并发名额已满。
            asyncio.CancelledError: 本轮请求被取消。
        """
        # step1 : 领取会话租约，按本轮预算设定截止时间并保存用户消息。
        if self._slots.locked():
            raise HTTPException(429, "助手正在处理其他任务，请稍后重试")
        async with self._slots:
            token = str(uuid4())
            async with self.sessions.begin() as session:
                conversation, _ = await self._conversation(
                    session, actor_id, conversation_id, lock=True
                )
                if (
                    conversation.run_token
                    and conversation.run_until
                    and conversation.run_until > _now()
                ):
                    raise HTTPException(409, "本会话仍在处理上一条消息")
                if await AssistantRepo(session).has_executing_plan(conversation_id):
                    raise HTTPException(409, "本会话有正在执行的清单，请稍后重试")
                conversation.run_token = token
                deadline = asyncio.get_running_loop().time() + settings.ASSISTANT_TURN_TIMEOUT
                conversation.run_until = _now() + timedelta(
                    seconds=settings.ASSISTANT_TURN_TIMEOUT + _LEASE_GRACE_SECONDS
                )
                conversation.messages = [
                    *conversation.messages,
                    {
                        "id": str(uuid4()),
                        "role": "user",
                        "content": content,
                        "created_at": _iso(_now()),
                    },
                ]
                if len(conversation.messages) == 1 and conversation.title == "新对话":
                    conversation.title = content[:60]
                conversation.updated_at = _now()
                original_messages = deepcopy(conversation.messages)
                checkpoint_id = conversation.memory_checkpoint_id
            backend = AssistantDataService(self, actor_id, conversation_id, token)
            response = "本轮处理未完成，请稍后再试。"
            incomplete = False
            try:
                # step2 : 历史摘要、工具调用与最终回复共用领取租约时确定的截止时间。
                async with asyncio.timeout_at(deadline):
                    if on_progress:
                        await on_progress("分析招聘需求")
                    from agents.assistant.agent import AssistantAgents

                    if self._agents is None:
                        self._agents = AssistantAgents(self._client)
                    with agent_run("recruitment_supervisor", conversation_id):
                        # 上下文管理，生成摘要
                        history, new_checkpoint = await self._memory.prepare(
                            conversation_id, original_messages, checkpoint_id
                        )
                        # 摘要可能耗时，只有权限、租约及消息快照仍有效时才能发布新检查点。
                        async with self.sessions.begin() as session:
                            row, _ = await self._conversation(
                                session, actor_id, conversation_id, lock=True
                            )
                            if (
                                row.run_token != token
                                or row.run_until is None
                                or row.run_until <= _now()
                                or row.messages != original_messages
                            ):
                                raise HTTPException(409, "会话已改变，请重试")
                            row.memory_checkpoint_id = new_checkpoint
                        with self._mcp_client.bind_run(token, backend):
                            runtime = AssistantRuntime(self._mcp_client, token)
                            if on_text is None:
                                response = await self._agents.run(history, runtime)
                            else:

                                async def publish(text: str) -> None:
                                    """发布本轮正文片段，租约失效时抛出 HTTPException。"""
                                    async with self.sessions.begin() as session:
                                        active = await AssistantRepo(session).is_current_run(
                                            actor_id, conversation_id, token, _now()
                                        )
                                    if not active:
                                        raise HTTPException(409, "本轮对话已结束，请刷新结果")
                                    await on_text(text)

                                response = await self._agents.run(
                                    history, runtime, on_text=publish, on_progress=on_progress
                                )
                    if not response or not response.strip():
                        response = "未取得有效回复，请补充岗位或投递信息后重试。"
                        incomplete = True
            except asyncio.CancelledError:
                response = "本轮请求已中断，请重试。"
                incomplete = True
                raise
            except Exception as exc:
                logger.warning("助手会话 {} 处理失败（{}）", conversation_id, type(exc).__name__)
                response = _model_error_message(exc)
                incomplete = True
            finally:
                if incomplete and backend.plan_id:
                    response += " 已生成的清单仍待执行，请在下方核对。"
                # step3: 仅由持有本轮租约的任务写入结果并释放会话。
                async with self.sessions.begin() as session:
                    conversation = await AssistantRepo(session).lock_conversation(conversation_id)
                    if (
                        conversation
                        and conversation.deleted_at is None
                        and conversation.run_token == token
                    ):
                        conversation.messages = [
                            *conversation.messages,
                            {
                                "id": str(uuid4()),
                                "role": "assistant",
                                "content": response[: settings.ASSISTANT_REPLY_MAX_CHARS],
                                "created_at": _iso(_now()),
                                "plan_id": backend.plan_id,
                                "candidates": list(backend.cards.values())[
                                    -settings.ASSISTANT_MAX_CANDIDATE_CARDS :
                                ],
                                "candidate_searches": list(backend.candidate_searches.values()),
                            },
                        ]
                        conversation.run_token = None
                        conversation.run_until = None
                        conversation.updated_at = _now()
            return await self.get_conversation(actor_id, conversation_id)

    async def _snapshot(self, session: AsyncSession, actor: UserModel, draft: ActionDraft) -> dict:
        """从可信数据库补全动作和邮件内容，不接受模型指定收件人或任意邮件正文。"""
        # step1 : 在授权范围内读取投递及生成快照所需的关联数据。
        candidate = await CandidateRepo(session).get_visible_for_action(actor, draft.candidate_id)
        if not candidate:
            raise HTTPException(404, "投递不存在或不在授权范围内")
        if not PositionService.can_manage(actor, candidate.position.department_id):
            raise HTTPException(403, "只能为 HR 管辖部门的投递准备操作")
        # step2 : 校验当前招聘阶段和面试官，拒绝模型携带的过期业务事实。
        status = candidate.status
        allowed = {Status.SCREENING_PASSED}
        if draft.kind == "send_invitation":
            allowed.update({Status.APPLICATION, Status.SCREENING_FAILED})
        if status not in allowed:
            raise HTTPException(409, "当前招聘阶段不允许该操作")
        interviewer_id = await CandidateRepo(session).get_visible_interviewer_id(
            actor, candidate.id
        )
        from models.user.model import UserStatus
        from repositories.user.repository import UserRepo

        interviewer = await UserRepo(session).get_by_id(interviewer_id)
        if not interviewer or interviewer.status != UserStatus.ACTIVE:
            raise HTTPException(409, "面试官账号不可用")
        item = {
            "id": str(uuid4()),
            "kind": draft.kind,
            "candidate_id": candidate.id,
            "candidate_name": candidate.name,
            "position_title": candidate.position.title,
            "interviewer_id": interviewer.id,
            "interviewer_name": interviewer.realname,
            "expected_status": status.value,
            "status": AssistantActionStatus.PENDING.value,
            "result": None,
        }
        # step3 : 根据动作类型补全时间、收件人和可信邮件正文。
        if draft.scheduled_time is not None:
            time = draft.scheduled_time.astimezone(BEIJING)
            if time <= datetime.now(BEIJING):
                raise HTTPException(400, "面试时间必须在未来")
            if time.date() > datetime.now(BEIJING).date() + timedelta(days=7):
                raise HTTPException(400, "助手第一版仅安排未来七天内的面试")
            if not candidate.email:
                raise HTTPException(409, "候选人缺少邮箱")
            item["scheduled_time"] = time.isoformat()
            application = CandidateSchema.model_validate(candidate)
            title, body = interview_email_content(
                application,
                candidate.position.title,
                time.isoformat(),
                confirmed=draft.kind == "schedule_interview",
            )
            item.update(
                recipient=candidate.email,
                subject=application_subject(title, candidate.id),
                body=body,
            )
        return item

    async def create_plan(
        self,
        actor_id: str,
        conversation_id: str,
        drafts: list[ActionDraft],
        *,
        run_token: str | None = None,
    ) -> dict:
        """保存完整且不可编辑的待执行清单；同一投递在一份清单里只允许一项操作。"""
        if not drafts or len(drafts) > settings.ASSISTANT_MAX_ACTIONS:
            raise HTTPException(400, "操作数量超出限制")
        if len({draft.candidate_id for draft in drafts}) != len(drafts):
            raise HTTPException(400, "同一候选人只能有一项操作")

        async with self.sessions.begin() as session:
            # step1 : 锁定会话并核对本轮运行租约，避免旧对话覆盖新清单。
            conversation, actor = await self._conversation(
                session, actor_id, conversation_id, lock=True
            )
            if run_token is not None and (
                conversation.run_token != run_token
                or conversation.run_until is None
                or conversation.run_until <= _now()
            ):
                raise HTTPException(409, "该轮对话已结束，请重新生成清单")

            repo = AssistantRepo(session)
            # step2 : 锁定已有清单，拒绝并发执行并取消旧版本。
            existing = await repo.lock_active_plans(conversation_id)
            if any(p.status == AssistantPlanStatus.EXECUTING for p in existing):
                raise HTTPException(409, "已有执行中的清单")

            # step3 : 从数据库重建每项动作快照，不接受模型指定的敏感字段。
            actions = [await self._snapshot(session, actor, draft) for draft in drafts]

            for old in existing:
                old.status = AssistantPlanStatus.CANCELLED

            # step4 : 保存不可编辑的待执行清单，并设置有效期限。
            plan = AssistantActionPlan(
                conversation_id=conversation_id,
                version=1,
                status=AssistantPlanStatus.PENDING,
                actions=actions,
                expires_at=_now() + timedelta(seconds=settings.ASSISTANT_PLAN_TTL),
                created_at=_now(),
                updated_at=_now(),
            )
            await repo.save(plan)
            return self._action_plan_summary(plan)

    async def _owned_plan(
        self, session: AsyncSession, actor_id: str, plan_id: str
    ) -> tuple[AssistantActionPlan, AssistantConversation, UserModel]:
        """先锁定会话，再锁定操作清单，并在同一事务中核对操作者权限。"""
        repo = AssistantRepo(session)
        conversation_id = await repo.get_plan_conversation_id(plan_id)
        if conversation_id is None:
            raise HTTPException(404, "清单不存在")
        conversation, actor = await self._conversation(
            session, actor_id, conversation_id, lock=True
        )
        plan = await repo.lock_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "清单不存在")
        return plan, conversation, actor

    async def cancel_plan(self, actor_id: str, plan_id: str, version: int) -> dict:
        """取消尚未执行的指定版本，不撤销已发生的外部操作。"""
        async with self.sessions.begin() as session:
            plan, _, _ = await self._owned_plan(session, actor_id, plan_id)
            if version != plan.version:
                raise HTTPException(409, "清单版本已变化，请刷新")
            if plan.status == AssistantPlanStatus.EXECUTING:
                raise HTTPException(409, "清单已经开始执行，不能取消已提交的操作")
            if plan.status == AssistantPlanStatus.PENDING:
                plan.status = AssistantPlanStatus.CANCELLED
                plan.updated_at = _now()
            return self._action_plan_summary(plan)

    async def _execute_action(
        self,
        actor_id: str,
        conversation_id: str,
        action: dict,
    ) -> tuple[AssistantActionStatus, str]:
        """重查权限、状态及收件对象后执行快照，实际结果由服务和数据库返回。"""
        async with self.sessions.begin() as session:
            # step1 : 在执行前重新读取权限、投递状态和邮件快照，防止清单过期执行。
            _, actor = await self._conversation(session, actor_id, conversation_id)
            draft = ActionDraft(
                kind=action["kind"],
                candidate_id=action["candidate_id"],
                scheduled_time=action.get("scheduled_time"),
            )
            current = await self._snapshot(session, actor, draft)
            keys = (
                "candidate_name",
                "position_title",
                "interviewer_id",
                "expected_status",
                "recipient",
                "subject",
                "body",
            )
            if any(current.get(key) != action.get(key) for key in keys):
                raise HTTPException(409, "投递、面试官或邮件内容已变化，请重新生成清单")
            candidate = await CandidateRepo(session).get_by_id(action["candidate_id"])
            application = CandidateSchema.model_validate(candidate)
        # step2 : 事务外调用日历和邮件服务，避免长时间占用数据库连接。
        if action["kind"] == "send_invitation":
            result = await CandidateScreeningService(
                self.interviews, self.sessions
            ).approve_and_invite(
                actor,
                application.id,
                datetime.fromisoformat(action["scheduled_time"]),
            )
            if result.endswith("面试邀请已发送，请等待候选人回复。"):
                return AssistantActionStatus.SUCCEEDED, result
            return (
                AssistantActionStatus.UNCERTAIN
                if "核对" in result
                else AssistantActionStatus.FAILED
            ), result
        else:
            result = await self.interviews.confirm_application(
                application,
                action["interviewer_id"],
                action["position_title"],
                action["scheduled_time"],
            )
            async with self.sessions.begin() as session:
                interview = await InterviewRepo(session).get_by_candidate_id(application.id)
                phase = interview.scheduling_status if interview else None
                matches = bool(
                    interview
                    and interview.interviewer_id == action["interviewer_id"]
                    and interview.scheduled_time
                    == datetime.fromisoformat(action["scheduled_time"])
                    .astimezone(BEIJING)
                    .replace(tzinfo=None)
                )
            if phase == InterviewSchedulingStatusEnum.NOTIFIED and matches:
                return AssistantActionStatus.SUCCEEDED, result
            pending_phases = (
                InterviewSchedulingStatusEnum.CREATING_CALENDAR,
                InterviewSchedulingStatusEnum.NOTIFY_PENDING,
                InterviewSchedulingStatusEnum.NOTIFYING,
                InterviewSchedulingStatusEnum.NOTIFY_UNCERTAIN,
            )
            return (
                AssistantActionStatus.UNCERTAIN
                if phase in pending_phases
                else AssistantActionStatus.FAILED
            ), result

    async def _record_action(
        self,
        conversation_id: str,
        plan_id: str,
        token: str,
        index: int,
        status: AssistantActionStatus,
        result: str | None,
    ) -> bool:
        """登记当前执行任务的单项状态及回执。

        Args:
            conversation_id: 清单所属会话 ID。
            plan_id: 清单 ID。
            token: 本次清单执行的租约令牌。
            index: 动作在清单中的下标。
            status: 动作的新状态。
            result: 执行结果，领取动作时为空。

        Returns:
            状态已保存时为 True，因会话失效而停止领取新动作时为 False。

        Raises:
            RuntimeError: 清单缺失或执行租约已失效。
        """
        async with self.sessions.begin() as session:
            repo = AssistantRepo(session)
            if status == AssistantActionStatus.RUNNING:
                # 与撤权保持会话→清单锁序。已发出的动作仍可登记真实结果。
                conversation = await repo.lock_conversation(conversation_id)
                if conversation is None or conversation.deleted_at is not None:
                    return False
            plan = await repo.lock_plan(plan_id)
            if (
                plan is None
                or plan.execution_token != token
                or plan.status
                not in (AssistantPlanStatus.EXECUTING, AssistantPlanStatus.NEEDS_REVIEW)
                or plan.execution_until is None
                or plan.execution_until <= _now()
            ):
                raise RuntimeError("清单执行权已变化")
            actions = deepcopy(plan.actions)
            actions[index].update(status=status.value, result=result)
            plan.actions = actions
            plan.updated_at = _now()
            return True

    async def _run_plan_actions(
        self,
        actor_id: str,
        conversation_id: str,
        plan_id: str,
        token: str,
        actions: list[dict],
        deadline: float,
    ) -> None:
        """持 token 顺序执行指定会话和清单的动作，逐项落库。超过事件循环截止时间抛出 TimeoutError。"""
        loop = asyncio.get_running_loop()
        async with asyncio.timeout_at(deadline):
            for index, action in enumerate(actions):
                # step1 : 领取前为一次完整动作预留时间，剩余动作由收尾事务标为未执行。
                if deadline - loop.time() < settings.ASSISTANT_PLAN_SECONDS_PER_ACTION:
                    break
                # step2 : 先持久化 running，再提交外部操作，中断时才能识别需要核对的项。
                if not await self._record_action(
                    conversation_id, plan_id, token, index, AssistantActionStatus.RUNNING, None
                ):
                    break
                try:
                    status, result = await self._execute_action(actor_id, conversation_id, action)
                except HTTPException as exc:
                    status, result = AssistantActionStatus.FAILED, str(exc.detail)
                except MAIL_REJECTED:
                    status, result = (
                        AssistantActionStatus.FAILED,
                        "邮件服务器明确拒绝，请检查邮箱配置",
                    )
                except Exception as exc:
                    logger.warning(
                        "助手清单 {} 操作 {} 结果需核对（{}）", plan_id, index, type(exc).__name__
                    )
                    status, result = (
                        AssistantActionStatus.UNCERTAIN,
                        "操作结果未能确认，请人工核对；系统不会自动重试",
                    )
                # step3 : 将本项回执单独提交，再开始下一项。
                await self._record_action(conversation_id, plan_id, token, index, status, result)

    async def _finish_plan(self, conversation_id: str, plan_id: str, token: str) -> dict:
        """收尾本次执行并保存服务回执；正常结束、异常和取消都经过同一事务。"""
        async with self.sessions.begin() as session:
            # 保持会话→清单锁序；仅持有执行令牌的任务能更新结果，避免旧任务覆盖新结果。
            repo = AssistantRepo(session)
            conversation = await repo.lock_conversation(conversation_id)
            plan = await repo.lock_plan(plan_id)
            if conversation is None or plan is None:
                raise RuntimeError("执行记录不存在")
            if plan.execution_token != token:
                return self._action_plan_summary(plan)

            self._finalize_locked(conversation, plan)
            return self._action_plan_summary(plan)

    @staticmethod
    def _finalize_locked(conversation: AssistantConversation, plan: AssistantActionPlan) -> None:
        """持有会话和清单行锁时归档当前计划清单中的各个动作的结果、撤销该清单租约并写入一次回执。"""
        # step1 : 处理尚未结束的动作，把中断中的动作改为需核对或未执行。
        items = deepcopy(plan.actions)
        for item in items:
            if item["status"] == AssistantActionStatus.RUNNING:
                item.update(
                    status=AssistantActionStatus.UNCERTAIN.value,
                    result="执行超时或中断，请人工核对，勿重复提交",
                )
            elif item["status"] == AssistantActionStatus.PENDING:
                item.update(
                    status=AssistantActionStatus.SKIPPED.value, result="执行已中断，本项尚未执行"
                )
        plan.actions = items
        # step2 : 根据全部单项结果确定清单整体状态。
        if any(item["status"] == AssistantActionStatus.UNCERTAIN for item in items):
            plan.status = AssistantPlanStatus.NEEDS_REVIEW
        elif all(item["status"] == AssistantActionStatus.SUCCEEDED for item in items):
            plan.status = AssistantPlanStatus.COMPLETED
        else:
            plan.status = AssistantPlanStatus.PARTIAL_FAILED
        # step3 : 撤销本次清单执行租约，阻止旧任务继续写入。
        plan.execution_token = None
        plan.execution_until = None
        plan.updated_at = _now()

        # step4 : 生成用户可读的逐项执行回执。
        labels = {
            AssistantActionStatus.SUCCEEDED: "成功",
            AssistantActionStatus.FAILED: "失败",
            AssistantActionStatus.UNCERTAIN: "需人工核对",
            AssistantActionStatus.SKIPPED: "未执行",
        }
        succeeded = sum(item["status"] == AssistantActionStatus.SUCCEEDED for item in items)
        lines = [f"**执行结果：{succeeded}/{len(items)} 项成功。**", ""]
        for item in items:
            name = _receipt_text(item["candidate_name"])
            position = _receipt_text(item["position_title"])
            result = _receipt_text(item["result"] or "")
            lines.append(f"- {name} · {position}：**{labels[item['status']]}**。{result}")
        # step5 : 将回执和内部投递引用追加到聊天历史。
        conversation.messages = [
            *conversation.messages,
            {
                "id": str(uuid4()),
                "role": "assistant",
                "content": "\n".join(lines),
                "created_at": _iso(_now()),
                "plan_id": plan.id,
                # 回执保留内部投递定位信息，页面无需重复展示整批候选人卡片。
                "candidate_refs": [
                    {
                        "id": item["candidate_id"],
                        "name": item["candidate_name"],
                        "position_title": item["position_title"],
                    }
                    for item in items
                ],
            },
        ]
        conversation.updated_at = _now()

    async def execute_plan(self, actor_id: str, plan_id: str, version: int) -> dict:
        """执行一次具体快照，重复执行只返回已有结果，不重放副作用。"""
        # step1: 在同一事务内核对版本并认领清单，重复执行直接返回已有状态。
        if self._slots.locked():
            raise HTTPException(429, "助手执行任务已满，请稍后重试")
        async with self._slots:
            token = str(uuid4())
            async with self.sessions.begin() as session:
                plan, conversation, _ = await self._owned_plan(session, actor_id, plan_id)
                if plan.version != version:
                    raise HTTPException(409, "清单版本已变化，请刷新")
                if plan.status != AssistantPlanStatus.PENDING:
                    return self._action_plan_summary(plan)
                if plan.expires_at <= _now():
                    raise HTTPException(409, "清单已过期，请重新生成")
                if (
                    conversation.run_token
                    and conversation.run_until
                    and conversation.run_until > _now()
                ):
                    raise HTTPException(409, "请等待本轮对话完成再执行清单")
                # step2: 按快照中的实际动作数计算一次预算，将执行截止时间与租约对齐。
                actions = deepcopy(plan.actions)
                budget = settings.plan_timeout(len(actions))
                deadline = asyncio.get_running_loop().time() + budget
                plan.status = AssistantPlanStatus.EXECUTING
                plan.execution_token = token
                plan.execution_until = _now() + timedelta(seconds=budget + _LEASE_GRACE_SECONDS)
                plan.updated_at = _now()
                conversation_id = conversation.id
            # step3: 事务外逐项执行，超时或中断都归档已知结果并写入一次回执。
            try:
                await self._run_plan_actions(
                    actor_id, conversation_id, plan_id, token, actions, deadline
                )
            except Exception as exc:
                logger.warning("助手清单 {} 执行中断（{}）", plan_id, type(exc).__name__)
            finally:
                response = await self._finish_plan(conversation_id, plan_id, token)
            # 外部写入可能耗时；即使此时已撤权，也要先持久化回执，再决定是否返回。
            async with self.sessions.begin() as session:
                await self._conversation(session, actor_id, conversation_id)
            return response
