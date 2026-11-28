"""
@Time : 2026/11/14 22:15
@Author : yuxin
@module : 验证招聘助手摘要压缩、持久化与用户会话隔离。
@description : 验证招聘助手摘要压缩、持久化与用户会话隔离。
@highlights : 用模型替身和隔离数据库覆盖并发、权限撤销、失效租约和摘要失败。
@problem : 不调用真实模型或数据库。
"""

import asyncio
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from agents.assistant.memory import ChatMemory
from models.assistant.model import AssistantConversation
from models.candidate.model import CandidateModel
from models.user.model import UserModel
from services.assistant.service import AssistantService
from settings import settings
from tests.assistant import test_assistant as fixtures


def history(prefix: str, count: int = 6) -> list[dict]:
    """返回 count 条模拟历史消息，以 prefix 和序号标识每条消息。"""
    return [
        {
            "id": f"{prefix}-{index}",
            "role": "user" if index % 2 == 0 else "assistant",
            "content": f"{prefix}-{index}:" + "合成历史" * 450,
            "accessed_candidate_ids": [],
        }
        for index in range(count)
    ]


class AssistantMemoryTests(unittest.IsolatedAsyncioTestCase):
    """摘要仅属于当前数据库会话，生成期间权限或租约变化时禁止写回和继续执行。"""

    async def asyncSetUp(self) -> None:
        await fixtures.AssistantTests.asyncSetUp(self)
        self.enterContext(
            patch.multiple(
                settings, ASSISTANT_SUMMARY_TRIGGER_TOKENS=1400, ASSISTANT_SUMMARY_KEEP_TOKENS=520
            )
        )
        self.model = FakeMessagesListChatModel(responses=[])
        self.summarize = self.enterContext(
            patch.object(
                type(self.model),
                "ainvoke",
                new=AsyncMock(return_value=AIMessage(content="已保留历史目标和待核对事项。")),
            )
        )
        self.service._memory = ChatMemory(self.model, self.checkpointer)

    def seed(self, conversation_id: str, prefix: str, *, count: int = 6) -> list[dict]:
        """为 conversation_id 保存并返回 count 条带有 prefix 标记的原始消息。"""
        messages = history(prefix, count)
        with Session(self.engine) as session, session.begin():
            session.get(AssistantConversation, conversation_id).messages = messages
        return messages

    async def test_summary_persists_and_new_service_reuses_it_without_losing_originals(
        self,
    ) -> None:
        """已有 60 条消息的会话可继续回复并保留原文，重建服务后仍可复用摘要续聊。"""
        original = self.seed(self.conversation_id, "alpha", count=60)
        result = await self.service.message("hr", self.conversation_id, "继续安排")
        self.assertEqual(
            result["messages"][:-2],
            [{k: v for k, v in item.items() if k != "accessed_candidate_ids"} for item in original],
        )
        supplied = self.agents.run.await_args.args[0]
        self.assertIn("已保留历史目标", supplied[0]["content"])
        self.assertEqual(supplied[-1]["content"], "继续安排")
        self.summarize.assert_awaited_once()
        with Session(self.engine) as session:
            row = session.get(AssistantConversation, self.conversation_id)
            self.assertTrue(row.memory_checkpoint_id)
            self.assertEqual(row.messages[:-2], original)
        replacement = AssistantService(
            self.http,
            self.redis,
            sessions=self.sessions,
            mcp_client=self.mcp_client,
            checkpointer=self.checkpointer,
            agents=self.agents,
            interviews=self.interviews,
        )
        replacement._memory = ChatMemory(self.model, self.checkpointer)
        continued = await replacement.message("hr", self.conversation_id, "继续")
        self.assertEqual(continued["id"], self.conversation_id)
        self.assertEqual(len(continued["messages"]), 64)
        resumed = self.agents.run.await_args.args[0]
        self.assertIn("已保留历史目标", resumed[0]["content"])
        self.assertEqual([m["content"] for m in resumed[-3:]], ["继续安排", "已完成分析。", "继续"])
        self.summarize.assert_awaited_once()

    async def test_concurrent_users_and_same_user_conversations_keep_separate_summaries(
        self,
    ) -> None:
        """共享模型实例不共享摘要内容，跨用户和同一用户的不同会话均隔离。"""
        other = await self.service.create_conversation("hr2")
        same_user = await self.service.create_conversation("hr")
        for conversation_id, marker in (
            (self.conversation_id, "alpha"),
            (other["id"], "beta"),
            (same_user["id"], "gamma"),
        ):
            self.seed(conversation_id, marker)

        async def summarize(messages):
            await asyncio.sleep(0)
            content = messages[-1].text
            markers = [marker for marker in ("alpha", "beta", "gamma") if marker in content]
            self.assertEqual(len(markers), 1)
            return AIMessage(content=f"{markers[0]} 的独立摘要")

        self.summarize.side_effect = summarize
        await asyncio.gather(
            self.service.message("hr", self.conversation_id, "继续"),
            self.service.message("hr2", other["id"], "继续"),
        )
        await self.service.message("hr", same_user["id"], "继续")
        for cid, marker in (
            (self.conversation_id, "alpha"),
            (other["id"], "beta"),
            (same_user["id"], "gamma"),
        ):
            with Session(self.engine) as session:
                checkpoint_id = session.get(AssistantConversation, cid).memory_checkpoint_id
            checkpoint = await self.checkpointer.aget(
                {
                    "configurable": {
                        "thread_id": f"recruitment:{cid}",
                        "checkpoint_id": checkpoint_id,
                    }
                }
            )
            self.assertIn(f"{marker} 的独立摘要", checkpoint["channel_values"]["messages"][0].text)
        before = self.summarize.await_count
        with self.assertRaises(HTTPException) as denied:
            await self.service.message("hr2", self.conversation_id, "读取别人的记忆")
        self.assertEqual(denied.exception.status_code, 404)
        self.assertEqual(self.summarize.await_count, before)

    async def test_permission_revocation_during_summary_prevents_save_and_agent_run(self) -> None:
        """摘要请求在途时撤销部门权限，不保存生成内容，也不交给主 Agent。"""
        self.seed(self.conversation_id, "alpha")

        async def revoke(_messages):
            with Session(self.engine) as session, session.begin():
                session.get(UserModel, "hr").managed_departments = []
            return AIMessage(content="不能写回的摘要")

        self.summarize.side_effect = revoke
        with self.assertRaises(HTTPException):
            await self.service.message("hr", self.conversation_id, "继续")
        self.agents.run.assert_not_awaited()
        with Session(self.engine) as session:
            self.assertIsNone(
                session.get(AssistantConversation, self.conversation_id).memory_checkpoint_id
            )

    async def test_changed_lease_cannot_be_overwritten_by_late_summary(self) -> None:
        """新任务接管后，旧摘要和旧回复都不能覆盖该会话。"""
        self.seed(self.conversation_id, "alpha")

        async def take_over(_messages):
            with Session(self.engine) as session, session.begin():
                session.get(AssistantConversation, self.conversation_id).run_token = "new-owner"
            return AIMessage(content="过期任务摘要")

        self.summarize.side_effect = take_over
        await self.service.message("hr", self.conversation_id, "继续")
        self.agents.run.assert_not_awaited()
        with Session(self.engine) as session:
            row = session.get(AssistantConversation, self.conversation_id)
            self.assertIsNone(row.memory_checkpoint_id)
            self.assertEqual(row.run_token, "new-owner")
            self.assertEqual(row.messages[-1]["role"], "user")

    async def test_candidate_reassignment_invalidates_summarized_conversation(self) -> None:
        """即使投递只出现在已摘要的消息中，转出部门后整段会话仍不可读。"""
        original = self.seed(self.conversation_id, "alpha")
        original[1]["accessed_candidate_ids"] = ["a"]
        with Session(self.engine) as session, session.begin():
            session.get(AssistantConversation, self.conversation_id).messages = original
        await self.service.message("hr", self.conversation_id, "继续")
        with Session(self.engine) as session, session.begin():
            session.get(CandidateModel, "a").position_id = "sales"
        self.summarize.reset_mock()
        with self.assertRaises(HTTPException) as denied:
            await self.service.message("hr", self.conversation_id, "再读摘要")
        self.assertEqual(denied.exception.status_code, 404)
        self.summarize.assert_not_awaited()

    async def test_summary_failure_preserves_history_and_stops_main_agent(self) -> None:
        """空摘要和截断摘要均不能触发静默裁剪或继续业务操作。"""
        original = self.seed(self.conversation_id, "alpha")
        self.summarize.return_value = AIMessage(
            content="未完成", response_metadata={"finish_reason": "length"}
        )
        result = await self.service.message("hr", self.conversation_id, "继续")
        self.assertIn("历史摘要未能生成", result["messages"][-1]["content"])
        self.agents.run.assert_not_awaited()
        with Session(self.engine) as session:
            row = session.get(AssistantConversation, self.conversation_id)
            self.assertEqual(row.messages[:6], original)
            self.assertIsNone(row.memory_checkpoint_id)
            self.assertIsNone(row.run_token)

    async def test_incremental_compression_uses_previous_summary_and_keeps_recent_messages(
        self,
    ) -> None:
        """再次超出预算时仅摘要新增前缀，原始消息和既有摘要不会原地修改。"""
        messages = history("alpha")
        previous = deepcopy(messages)
        _, first = await self.service._memory.prepare(self.conversation_id, messages, None)
        messages.extend(history("later"))
        self.summarize.reset_mock()
        context, second = await self.service._memory.prepare(self.conversation_id, messages, first)
        self.assertNotEqual(first, second)
        self.assertIn("已保留历史目标", self.summarize.await_args.args[0][-1].text)
        self.assertEqual(messages[:6], previous)
        self.assertEqual(context[-1]["content"], messages[-1]["content"])

    async def test_missing_checkpoint_rebuilds_and_unpublished_branch_is_ignored(self) -> None:
        """迟到分支不能被后续对话选中，检查点丢失时从原始记录恢复。"""
        first_message = [{"id": "a", "role": "user", "content": "首问"}]
        next_message = {"id": "b", "role": "user", "content": "续问"}
        memory = self.service._memory
        _, first = await memory.prepare(self.conversation_id, first_message, None)
        await memory.prepare(
            self.conversation_id,
            [*first_message, {**next_message, "id": "orphan", "content": "过期分支"}],
            first,
        )
        messages = [*first_message, next_message]
        resumed, second = await memory.prepare(self.conversation_id, messages, first)
        self.assertEqual([m["content"] for m in resumed], ["首问", "续问"])
        await self.checkpointer.adelete_thread(f"recruitment:{self.conversation_id}")
        rebuilt, _ = await memory.prepare(self.conversation_id, messages, second)
        self.assertEqual(rebuilt, resumed)

    async def test_cancellation_leaves_summary_unchanged_and_releases_lease(self) -> None:
        """摘要生成被取消时原样传播取消，保留原文并释放本轮租约。"""
        self.seed(self.conversation_id, "alpha")
        started = asyncio.Event()

        async def wait_for_cancel(_messages):
            started.set()
            await asyncio.Future()

        self.summarize.side_effect = wait_for_cancel
        task = asyncio.create_task(self.service.message("hr", self.conversation_id, "继续"))
        async with asyncio.timeout(5):
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with Session(self.engine) as session:
            row = session.get(AssistantConversation, self.conversation_id)
            self.assertIsNone(row.memory_checkpoint_id)
            self.assertIsNone(row.run_token)
