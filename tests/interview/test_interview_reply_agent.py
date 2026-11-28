"""
@Time : 2026/11/14 21:55
@Author : yuxin
@description : 验证邮件协商 Agent 的可信上下文、会话恢复和并发隔离。
@highlights : 模型使用 HTTP 替身，检查点使用内存，所有写操作均为 Mock。
@problem : 不验证 PostgreSQL 锁或真实外部服务。
"""

import asyncio
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from langgraph.checkpoint.memory import InMemorySaver

from tests import load_test_settings

load_test_settings()

from agents.common.chat_models import create_chat_model
from schemas.candidate.candidate_schema import CandidateSchema, ReplyProposal
from schemas.organization.position_schema import PositionSchema
from schemas.user.user_schema import UserSchema
from services.common.cache import HRCache
from workers.interview.agents.reply_agent import InterviewReplyAgent
from workers.interview.agents.reply_runtime import InterviewReplyRuntime
from workers.interview.agents.reply_tools import (
    confirm_interview_time,
    get_interviewer_available_slot,
    refuse_interview,
    send_interview_email,
)
from workers.interview.services.interview_service import BEIJING, InterviewService


class InterviewReplyAgentTests(unittest.IsolatedAsyncioTestCase):
    """执行授权只取本次上下文，模型消息与检查点均不能替换执行对象。"""

    def setUp(self) -> None:
        self.interviews = AsyncMock(spec=InterviewService)
        self.before_effect = AsyncMock()
        self.candidate = CandidateSchema.model_construct(
            id="a", position=PositionSchema.model_construct(title="开发")
        )
        self.interviewer = UserSchema.model_construct(id="interviewer-a")
        self.proposal = ReplyProposal(
            id="proposal-a", scheduled_time=datetime(2027, 1, 5, 10, tzinfo=BEIJING)
        )
        self.context = InterviewReplyRuntime(
            interviews=self.interviews,
            before_effect=self.before_effect,
            candidate=self.candidate,
            interviewer=self.interviewer,
            proposal=self.proposal,
            from_verified_reply=True,
        )

    async def test_all_business_tools_reject_unverified_context_before_side_effects(self) -> None:
        """即使旧图状态声称已验证，也不能获得读日历、发信或状态更新权限。"""
        runtime = SimpleNamespace(
            context=InterviewReplyRuntime(interviews=self.interviews),
            state={
                "from_verified_reply": True,
                "candidate": self.candidate,
                "interviewer": self.interviewer,
                "reply_proposal": self.proposal,
            },
        )
        for tool, args in (
            (get_interviewer_available_slot, ()),
            (send_interview_email, (self.proposal.scheduled_time.isoformat(),)),
            (confirm_interview_time, (self.proposal.scheduled_time.isoformat(),)),
            (refuse_interview, ()),
        ):
            with self.subTest(tool=tool.name), self.assertRaises(PermissionError):
                await tool.coroutine(*args, runtime)
        self.assertEqual(self.interviews.mock_calls, [])

    async def test_tools_ignore_execution_objects_in_checkpoint_state(self) -> None:
        """伪造的投递、面试官与邀约不能覆盖本次入口已经验证的对象。"""
        runtime = SimpleNamespace(
            context=self.context,
            state={
                "candidate": SimpleNamespace(id="forged"),
                "interviewer": SimpleNamespace(id="forged"),
                "position": SimpleNamespace(title="forged"),
                "from_verified_reply": False,
                "reply_proposal": None,
            },
        )
        self.interviews.available_times.return_value = []
        start = self.proposal.scheduled_time.isoformat()
        await get_interviewer_available_slot.coroutine(runtime)
        await send_interview_email.coroutine(start, runtime)
        await confirm_interview_time.coroutine(start, runtime)
        await refuse_interview.coroutine(runtime)
        self.interviews.available_times.assert_awaited_once_with("interviewer-a")
        self.interviews.send_proposal.assert_awaited_once_with(self.candidate, "开发", start)
        self.interviews.confirm_application.assert_awaited_once_with(
            self.candidate,
            "interviewer-a",
            "开发",
            start,
            proposal_id="proposal-a",
        )
        self.interviews.mark_interview_refused.assert_awaited_once_with("a")
        self.assertEqual(self.before_effect.await_count, 3)

    async def test_lost_queue_claim_prevents_external_operations(self) -> None:
        """队列令牌失效时，不执行发信或更新日程。"""
        self.before_effect.side_effect = RuntimeError("执行者已失效")
        runtime = SimpleNamespace(context=self.context, state={})
        with self.assertRaises(RuntimeError):
            await send_interview_email.coroutine(self.proposal.scheduled_time.isoformat(), runtime)
        self.interviews.send_proposal.assert_not_awaited()

    async def test_concurrent_invocations_inject_separate_contexts(self) -> None:
        """共享图的并发调用持有不同的投递和回信标记，不修改基础运行上下文。"""
        agent = InterviewReplyAgent(AsyncMock(spec=HRCache))
        agent._runtime = InterviewReplyRuntime(interviews=self.interviews)
        agent._graph = SimpleNamespace(ainvoke=AsyncMock(return_value={}))
        other = CandidateSchema.model_construct(id="b", position=self.candidate.position)
        other_guard = AsyncMock()
        await asyncio.gather(
            agent.handle_verified_reply(
                self.candidate, self.interviewer, "A", before_effect=self.before_effect
            ),
            agent.handle_verified_reply(other, self.interviewer, "B", before_effect=other_guard),
        )
        contexts = {
            call.kwargs["context"].candidate.id: call.kwargs["context"]
            for call in agent._graph.ainvoke.await_args_list
        }
        self.assertIs(contexts["a"].before_effect, self.before_effect)
        self.assertIs(contexts["b"].before_effect, other_guard)
        self.assertIsNone(agent._runtime.candidate)
        self.assertEqual(
            {
                call.args[1]["configurable"]["thread_id"]
                for call in agent._graph.ainvoke.await_args_list
            },
            {"a", "b"},
        )
        agent._runtime = None
        with self.assertRaises(RuntimeError):
            await agent.handle_verified_reply(self.candidate, self.interviewer, "未启动")

    async def test_rebuilt_graph_restores_only_the_same_application_history(self) -> None:
        """重建邮件图仍按投递 ID 恢复历史，另一投递看不到上一投递正文。"""
        inputs = []

        def respond(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            inputs.append(payload)
            return httpx.Response(
                200,
                json={
                    "id": "offline",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "offline",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "已读取"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        saver = InMemorySaver()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), trust_env=False
        ) as client:
            model = create_chat_model("offline", client, timeout=5)
            agent = InterviewReplyAgent(AsyncMock(spec=HRCache))
            agent._runtime = InterviewReplyRuntime(interviews=self.interviews)
            agent._graph = agent._build_agent(model, model, saver)
            await agent.handle_verified_reply(
                self.candidate, self.interviewer, "第一封合成邮件", message_id="mail-reply-1"
            )
            agent._graph = agent._build_agent(model, model, saver)
            await agent.handle_verified_reply(
                self.candidate, self.interviewer, "第二封合成邮件", message_id="mail-reply-2"
            )
            other = CandidateSchema.model_construct(id="b", position=self.candidate.position)
            await agent.handle_verified_reply(
                other, self.interviewer, "另一投递", message_id="mail-reply-3"
            )
        self.assertIn("第一封合成邮件", str(inputs[1]["messages"]))
        self.assertIn("第二封合成邮件", str(inputs[1]["messages"]))
        self.assertNotIn("第一封合成邮件", str(inputs[2]["messages"]))
        self.assertNotIn("第二封合成邮件", str(inputs[2]["messages"]))
        names = {tool["function"]["name"] for tool in inputs[0]["tools"]}
        self.assertEqual(
            names,
            {
                "get_interviewer_available_slot",
                "send_interview_email",
                "confirm_interview_time",
                "refuse_interview",
                "get_current_time",
            },
        )
