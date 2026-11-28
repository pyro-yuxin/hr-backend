"""
@Time : 2026/11/06 17:00
@Author : yuxin
@module : 招聘助手 Agent 测试
@description : 离线验证招聘主图、专家注册及真实 MCP 工具桥。
@highlights : 仅替换模型 HTTP 返回和业务后端，保留 LangChain 图、运行上下文与 MCP 调用链。
@problem : 不连接真实模型、数据库、Redis、邮箱或钉钉。
"""

import asyncio
import json
import unittest
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.tools import BaseTool
from pydantic import ValidationError

from tests import load_test_settings

load_test_settings()

from agents.assistant.agent import AssistantAgents
from agents.assistant.runtime import AssistantRuntime
from agents.assistant.tools import AssistantToolRegistry
from agents.mcp.client import RecruitmentMCPClient, RecruitmentToolError
from agents.mcp.convert_to_tools import create_tool
from agents.mcp.server import RecruitmentBackend
from settings import settings

_MCP_TOOLS = {
    "find_positions",
    "search_candidates",
    "get_candidates",
    "get_interview_slots",
    "make_action_plan",
}
_SUPERVISOR_TOOLS = {
    "delegate_candidate_search",
    "delegate_evaluation",
    "delegate_interview_planning",
}


@asynccontextmanager
async def agent_runtime(backend: RecruitmentBackend) -> AsyncIterator[AssistantRuntime]:
    """提供使用真实进程内 MCP 客户端的单轮测试上下文。"""
    async with RecruitmentMCPClient.connect() as client:
        with client.bind_run("test-run", backend):
            yield AssistantRuntime(client, "test-run")


class ScopedBackend:
    """绑定固定操作者的内存业务替身；仅用于验证身份不会由 MCP 输入替换。"""

    def __init__(self, actor: str = "hr-a", allowed: tuple[str, ...] = ("application-a",)) -> None:
        self.actor = actor
        self.allowed = allowed
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        """记录业务调用，并按构造时绑定的范围返回合成记录或权限错误。"""
        self.calls.append((name, arguments))
        if name == "get_candidates":
            candidate_ids = arguments["candidate_ids"]
            if not isinstance(candidate_ids, list) or any(
                candidate_id not in self.allowed for candidate_id in candidate_ids
            ):
                return {"error": "投递不存在或不在授权范围内"}
            return {
                "candidates": [
                    {"id": candidate_id, "position_id": "position-a"}
                    for candidate_id in candidate_ids
                ]
            }
        if name == "make_action_plan":
            return {"plan": {"id": "plan-a", "status": "pending", "actions": arguments["actions"]}}
        if name == "find_positions":
            return {"positions": [{"id": "position-a", "title": "开发工程师"}]}
        return {"actor": self.actor, "data": []}


class ScriptedRecruitingTransport:
    """模拟工具调用模型，使四个真实图和 MCP 链路执行可重复的完整轮次。"""

    def __init__(self, extra_tool: str | None = None) -> None:
        self.extra_tool = extra_tool
        self.tool_sets: list[set[str]] = []
        self.tool_descriptions: dict[str, str] = {}
        self.tool_parameters: dict[str, dict[str, object]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """根据本次图开放的工具产生脚本响应；全部请求由 MockTransport 截获。"""
        payload = json.loads(request.content)
        names = {item["function"]["name"] for item in payload.get("tools", [])}
        self.tool_sets.append(names)
        self.tool_descriptions.update(
            {
                item["function"]["name"]: item["function"]["description"]
                for item in payload.get("tools", [])
            }
        )
        self.tool_parameters.update(
            {
                item["function"]["name"]: item["function"]["parameters"]
                for item in payload.get("tools", [])
            }
        )
        if any(message["role"] == "tool" for message in payload["messages"]):
            message = {
                "role": "assistant",
                "content": "方案已整理，等待 HR 在清单中确认，尚未执行写操作。",
            }
        else:
            if "delegate_candidate_search" in names:
                calls = [
                    (
                        "delegate_candidate_search",
                        {"task": "核对岗位 position-a 和投递 application-a"},
                    ),
                    ("delegate_evaluation", {"task": "分析投递 application-a 与其岗位的匹配点"}),
                    (
                        "delegate_interview_planning",
                        {"task": "为投递 application-a 准备面试邀请清单"},
                    ),
                ]
                if self.extra_tool:
                    calls.append((self.extra_tool, {"task": "核对投递 application-a 的补充资料"}))
            elif "find_positions" in names:
                calls = [("find_positions", {"query": "开发"})]
            elif "make_action_plan" in names:
                calls = [
                    (
                        "make_action_plan",
                        {
                            "actions": [
                                {
                                    "kind": "send_invitation",
                                    "candidate_id": "application-a",
                                    "scheduled_time": "2027-01-05T10:00:00+08:00",
                                }
                            ]
                        },
                    )
                ]
            else:
                calls = [("get_candidates", {"candidate_ids": ["application-a"]})]
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{index}_{name}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    }
                    for index, (name, arguments) in enumerate(calls)
                ],
            }
        return httpx.Response(
            200,
            json={
                "id": "offline-recruiting",
                "object": "chat.completion",
                "created": 0,
                "model": "offline",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )


class AssistantAgentTests(unittest.IsolatedAsyncioTestCase):
    """验证真实专业图调度、共享预算、MCP 白名单与可信后端身份绑定。"""

    async def test_public_text_survives_tool_rounds_with_one_reply_budget(self) -> None:
        """两轮工具调用前后的正文连续保留，节点更新不重复输出，所有路径共享字符预算。"""
        first = AIMessage(
            content="正在检索中",
            tool_calls=[{"name": "delegate_candidate_search", "args": {}, "id": "c1"}],
        )
        second = AIMessage(
            content="继续核实",
            tool_calls=[{"name": "delegate_evaluation", "args": {}, "id": "c2"}],
        )
        last = AIMessage(content="候选人结论已生成")
        tool_results = [
            ToolMessage(content="专家内部交接", tool_call_id="c1"),
            ToolMessage(content="专家内部交接", tool_call_id="c2"),
        ]

        async def stream(*args, **kwargs):
            for text in ("正在", "检索中"):
                yield "messages", (AIMessageChunk(content=text), {"langgraph_node": "model"})
            yield "updates", {"model": {"messages": [first]}}
            yield "messages", (AIMessageChunk(content="专家内部交接"), {"langgraph_node": "expert"})
            yield "updates", {"tools": {"messages": [tool_results[0]]}}
            # 第二次模型调用只给出推理块和完整节点结果，验证公开正文的补发。
            yield (
                "messages",
                (
                    AIMessageChunk(content=[{"type": "reasoning", "reasoning": "内部推理"}]),
                    {"langgraph_node": "model"},
                ),
            )
            yield "updates", {"model": {"messages": [second]}}
            yield "updates", {"tools": {"messages": [tool_results[1]]}}
            for text in ("候选人", "结论已生成"):
                yield "messages", (AIMessageChunk(content=text), {"langgraph_node": "model"})
            yield "updates", {"model": {"messages": [last]}}

        async def invoke(inputs, *args, **kwargs):
            return {
                "messages": [
                    *inputs["messages"],
                    first,
                    tool_results[0],
                    second,
                    tool_results[1],
                    last,
                ]
            }

        graph = SimpleNamespace(astream=stream, ainvoke=invoke)
        expected = "正在检索中\n\n继续核实\n\n候选人结论已生成"
        history = [{"role": "assistant", "content": "旧答复"}, {"role": "user", "content": "继续"}]
        async with httpx.AsyncClient(trust_env=False) as client:
            agents = AssistantAgents(client)
            for limit in (100, 12, 5):
                emitted = AsyncMock()
                with (
                    self.subTest(limit=limit),
                    patch.object(agents, "_get_graph", AsyncMock(return_value=graph)),
                    patch.object(settings, "ASSISTANT_REPLY_MAX_CHARS", limit),
                ):
                    streamed = await agents.run(
                        history, AssistantRuntime(AsyncMock(), "test-run"), on_text=emitted
                    )
                    complete = await agents.run(history, AssistantRuntime(AsyncMock(), "test-run"))
                    deltas = [call.args[0] for call in emitted.await_args_list]
                    self.assertNotIn("", deltas)
                    self.assertEqual("".join(deltas), expected[:limit])
                    self.assertEqual(streamed, expected[:limit])
                    self.assertEqual(complete, streamed)

    async def test_supervisor_and_three_real_graphs_use_mcp_without_executing_writes(self) -> None:
        """主图调用三个独立专家图，工具经真实 MCP 执行，清单只进入待确认状态。"""
        backend = ScopedBackend()
        scripted = ScriptedRecruitingTransport()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(scripted), trust_env=False
        ) as client:
            agents = AssistantAgents(client)
            async with agent_runtime(backend) as runtime:
                definitions = await runtime.mcp_client.list_tools()
                result = await agents.run(
                    [{"role": "user", "content": "比较投递并拟定面试计划"}], runtime
                )
            self.assertFalse(client.is_closed, "Agent 或 MCP 不得关闭借用的 HTTP 客户端")
            self.assertIsNone(agents._model.client, "不应为异步图额外创建同步 HTTP 客户端")
        self.assertIn("尚未执行", result)
        self.assertEqual(
            {frozenset(names) for names in scripted.tool_sets},
            {
                frozenset(_SUPERVISOR_TOOLS),
                frozenset({"find_positions", "search_candidates", "get_candidates"}),
                frozenset({"get_candidates"}),
                frozenset({"get_candidates", "get_interview_slots", "make_action_plan"}),
            },
        )
        self.assertCountEqual(
            [name for name, _ in backend.calls],
            [
                "find_positions",
                "get_candidates",
                "make_action_plan",
            ],
        )
        plan_arguments = next(
            arguments for name, arguments in backend.calls if name == "make_action_plan"
        )
        self.assertEqual(plan_arguments["actions"][0]["kind"], "send_invitation")
        self.assertNotIn("confirmed", plan_arguments)
        for definition in definitions:
            self.assertEqual(scripted.tool_descriptions[definition.name], definition.description)

    async def test_registry_adds_another_sub_agent_without_changing_dispatch(self) -> None:
        """注册第四个专家后，真实主图自动发布其工具、注入本轮上下文并读取进度文案。"""
        tool_name = "delegate_additional_review"
        description = "交给补充核对专家检查指定投递，返回待核实事项。"
        extra_agent = SimpleNamespace(run=AsyncMock(return_value="补充资料已核对。"))
        registries: list[AssistantToolRegistry] = []

        class ExtendedRegistry(AssistantToolRegistry):
            """模拟后续只在注册处增加一个符合 run 契约的子 Agent。"""

            def __init__(self, model: BaseChatModel, mcp_tools: Mapping[str, BaseTool]) -> None:
                super().__init__(model, mcp_tools)
                self.register(
                    name=tool_name,
                    agent=extra_agent,
                    description=description,
                    progress_label="核对补充资料",
                )
                registries.append(self)

        scripted = ScriptedRecruitingTransport(extra_tool=tool_name)
        with (
            patch("agents.assistant.agent.AssistantToolRegistry", ExtendedRegistry),
            patch.object(settings, "ASSISTANT_TASK_MAX_CHARS", 80),
        ):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(scripted), trust_env=False
            ) as client:
                agents = AssistantAgents(client)
                async with agent_runtime(ScopedBackend()) as runtime:
                    await agents.run([{"role": "user", "content": "核对候选人并拟定方案"}], runtime)
                    extra_agent.run.assert_awaited_once()
                    task, context = extra_agent.run.await_args.args
                    self.assertIn("application-a", task)
                    self.assertIs(context, runtime)
                self.assertFalse(client.is_closed)

        self.assertIn(_SUPERVISOR_TOOLS | {tool_name}, scripted.tool_sets)
        self.assertEqual(scripted.tool_descriptions[tool_name], description)
        self.assertEqual(agents._tool_progress_labels[tool_name], "核对补充资料")
        parameters = scripted.tool_parameters[tool_name]
        self.assertEqual(set(parameters["properties"]), {"task"})
        self.assertEqual(parameters["properties"]["task"]["minLength"], 1)
        self.assertEqual(parameters["properties"]["task"]["maxLength"], 80)
        registry = registries[0]
        task_schema = registry.tools[-1].tool_call_schema
        task_schema.model_validate({"task": "任" * 80})
        with self.assertRaises(ValidationError):
            task_schema.model_validate({"task": "任" * 81})
        with self.assertRaisesRegex(ValueError, "名称重复"):
            registry.register(
                name=tool_name,
                agent=extra_agent,
                description="重复注册",
                progress_label="重复进度",
            )
        self.assertEqual(len(registry.tools), 4)
        self.assertEqual(registry.progress_labels[tool_name], "核对补充资料")

    async def test_generated_tools_preserve_mcp_schemas(self) -> None:
        """直接使用 MCP 的完整参数结构，包括嵌套动作定义，且不向模型暴露运行上下文。"""
        async with RecruitmentMCPClient.connect() as mcp_client:
            definitions = await mcp_client.list_tools()
        for definition in definitions:
            with self.subTest(tool=definition.name):
                generated = create_tool(definition)
                self.assertEqual(generated.name, definition.name)
                self.assertEqual(generated.description, definition.description)
                self.assertEqual(generated.args_schema, definition.input_schema)
                self.assertNotIn("runtime", generated.args)
        plan = next(
            definition for definition in definitions if definition.name == "make_action_plan"
        )
        self.assertIn("ActionDraft", plan.input_schema["$defs"])

    async def test_concurrent_graph_initialization_keeps_each_round_scoped(self) -> None:
        """同一连接并发运行两个后端，第三轮继续复用图和目录。"""
        backend_a, backend_b = ScopedBackend(), ScopedBackend("hr-b")
        messages = [{"role": "user", "content": "查询投递并准备面试方案"}]
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(ScriptedRecruitingTransport()), trust_env=False
            ) as client,
            RecruitmentMCPClient.connect() as mcp,
        ):
            agents = AssistantAgents(client)
            with patch.object(mcp, "list_tools", wraps=mcp.list_tools) as listing:
                with mcp.bind_run("a", backend_a), mcp.bind_run("b", backend_b):
                    await asyncio.gather(
                        agents.run(messages, AssistantRuntime(mcp, "a")),
                        agents.run(messages, AssistantRuntime(mcp, "b")),
                    )
                self.assertEqual(len(backend_a.calls), 3)
                self.assertEqual(len(backend_b.calls), 3)
                with mcp.bind_run("next", backend_b):
                    await agents.run(messages, AssistantRuntime(mcp, "next"))
                listing.assert_awaited_once()
            self.assertEqual(len(backend_a.calls), 3)
            self.assertEqual(len(backend_b.calls), 6)

    async def test_real_graph_forwards_next_page_through_mcp(self) -> None:
        """检索图根据第一页工具结果携带原查询条件和游标继续，适配层正确注入当前上下文。"""

        async def search_page(name: str, arguments: dict[str, object]) -> dict[str, object]:
            self.assertEqual(name, "search_candidates")
            more = arguments["cursor"] is None
            return {
                "candidates": [{"id": "first" if more else "second"}],
                "total": 2,
                "returned": 1,
                "limit": 1,
                "has_more": more,
                "next_cursor": "next-page" if more else None,
                "truncated": True,
            }

        def respond(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            names = {entry["function"]["name"] for entry in payload["tools"]}
            results = [message for message in payload["messages"] if message["role"] == "tool"]
            call = None
            if "delegate_candidate_search" in names:
                if not results:
                    call = (
                        "delegate_candidate_search",
                        {"task": "分页读取 position-a 的两名候选人"},
                    )
            elif not results or json.loads(results[-1]["content"])["has_more"]:
                cursor = json.loads(results[-1]["content"])["next_cursor"] if results else None
                call = (
                    "search_candidates",
                    {"position_id": "position-a", "page_size": 1, "cursor": cursor},
                )
            message = {"role": "assistant", "content": "已读取两名候选人。"}
            if call:
                name, arguments = call
                message = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call-{len(results)}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                }
            return httpx.Response(
                200,
                json={
                    "id": "offline-pages",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "offline",
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls" if call else "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                },
            )

        backend = SimpleNamespace(call_tool=AsyncMock(side_effect=search_page))
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), trust_env=False
        ) as client:
            agents = AssistantAgents(client)
            async with agent_runtime(backend) as runtime:
                result = await agents.run([{"role": "user", "content": "查看两位候选人"}], runtime)
        self.assertIn("两名", result)
        self.assertEqual(backend.call_tool.await_count, 2)
        first, second = [entry.args[1] for entry in backend.call_tool.await_args_list]
        self.assertIsNone(first["cursor"])
        self.assertEqual(second["cursor"], "next-page")
        self.assertEqual(first["position_id"], second["position_id"])
        self.assertEqual(second["page_size"], 1)

    async def test_failed_catalog_discovery_can_be_retried(self) -> None:
        """读取目录失败时不缓存半成品图，下一轮可以重新读取并成功执行。"""
        scripted = ScriptedRecruitingTransport()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(scripted), trust_env=False
        ) as client:
            agents = AssistantAgents(client)
            async with agent_runtime(ScopedBackend()) as runtime:
                definitions = await runtime.mcp_client.list_tools()
                with patch.object(
                    runtime.mcp_client,
                    "list_tools",
                    new=AsyncMock(
                        side_effect=[
                            RecruitmentToolError("目录暂时不可用"),
                            definitions,
                        ]
                    ),
                ) as listing:
                    messages = [{"role": "user", "content": "查询候选人"}]
                    with self.assertRaises(RecruitmentToolError):
                        await agents.run(messages, runtime)
                    self.assertIsNone(agents._graph)
                    self.assertEqual(scripted.tool_sets, [])
                    result = await agents.run(messages, runtime)
                self.assertEqual(listing.await_count, 2)
                self.assertIn("尚未执行", result)

    async def test_shared_budget_bounds_delegation_and_nested_tools(self) -> None:
        """预算由主图和子图共同扣减，不能每进入一个专家就获得新的调用额度。"""
        backend = ScopedBackend()
        scripted = ScriptedRecruitingTransport()
        with patch.object(settings, "ASSISTANT_MAX_TOOL_CALLS", 2):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(scripted), trust_env=False
            ) as client:
                agents = AssistantAgents(client)
                async with agent_runtime(backend) as runtime:
                    await agents.run(
                        [{"role": "user", "content": "同时处理检索、分析和方案"}], runtime
                    )
        # 两次专家委托已经耗尽本轮预算，内部 MCP 调用和第三次委托都不能继续。
        self.assertEqual(backend.calls, [])
        self.assertNotIn(
            {"get_candidates", "get_interview_slots", "make_action_plan"}, scripted.tool_sets
        )

    async def test_mcp_only_exposes_business_tools_and_backend_controls_scope(self) -> None:
        """MCP 无原始命令和清单执行入口；同一投递能否读取由服务端绑定范围决定。"""
        backend_a = ScopedBackend()
        backend_b = ScopedBackend("hr-b", ("application-b",))
        async with RecruitmentMCPClient.connect() as mcp:
            with mcp.bind_run("a", backend_a), mcp.bind_run("b", backend_b):
                call_a = partial(mcp.call_tool, run_token="a")
                call_b = partial(mcp.call_tool, run_token="b")
                available = await mcp.list_tools()
                self.assertEqual({entry.name for entry in available}, _MCP_TOOLS)
                for entry in available:
                    properties = entry.input_schema.get("properties", {})
                    self.assertTrue(
                        {
                            "actor_id",
                            "run_token",
                            "ctx",
                            "user_id",
                            "department_ids",
                            "sql",
                            "redis_key",
                            "confirmed",
                        }.isdisjoint(properties)
                    )
                denied = await call_a("get_candidates", {"candidate_ids": ["application-b"]})
                allowed = await call_b("get_candidates", {"candidate_ids": ["application-b"]})
                self.assertIn("error", denied)
                self.assertEqual(allowed["candidates"][0]["id"], "application-b")
                for name in ("execute_plan", "execute_sql", "redis_set"):
                    with self.assertRaises(RecruitmentToolError):
                        await call_a(name, {})
                before = len(backend_a.calls)
                try:
                    await call_a(
                        "get_candidates",
                        {
                            "candidate_ids": ["application-b"],
                            "actor_id": "hr-b",
                        },
                    )
                except RecruitmentToolError:
                    pass
                # SDK 可拒绝额外参数或忽略它，但它绝不能进入后端改变绑定身份。
                for _, arguments in backend_a.calls[before:]:
                    self.assertNotIn("actor_id", arguments)
                self.assertEqual(backend_a.actor, "hr-a")

    async def test_stream_emits_supervisor_text_before_completion(self) -> None:
        """通过真实主图、三个专家和模拟供应商流验证首段先到，专家正文与工具参数不外发。"""
        scripted = ScriptedRecruitingTransport()
        received = asyncio.Event()
        deltas = []
        progress = AsyncMock()

        class ProviderStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for text in ("已整理", "面试方案。"):
                    data = {
                        "id": "answer",
                        "model": "offline",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": text},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(data)}\n\n".encode()
                    if text == "已整理":
                        await asyncio.wait_for(received.wait(), 3)
                yield b"data: [DONE]\n\n"

        def respond(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            message = scripted(request).json()["choices"][0]["message"]
            supervisor = any(
                t["function"]["name"] == "delegate_candidate_search" for t in payload["tools"]
            )
            if supervisor and not message.get("tool_calls"):
                self.assertTrue(payload.get("stream"))
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=ProviderStream()
                )
            if not payload.get("stream"):
                return scripted(request)
            if calls := message.get("tool_calls"):
                if supervisor:
                    message["content"] = "我先核实候选人。"
                for index, call in enumerate(calls):
                    call["index"] = index
            else:
                message["content"] = "专家内部交接"
            data = {
                "id": "tools",
                "model": "offline",
                "choices": [
                    {
                        "index": 0,
                        "delta": message,
                        "finish_reason": "tool_calls" if calls else "stop",
                    }
                ],
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n",
            )

        async def collect(text: str) -> None:
            deltas.append(text)
            if text.endswith("已整理"):
                received.set()

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), trust_env=False
        ) as client:
            agents = AssistantAgents(client)
            async with agent_runtime(ScopedBackend()) as runtime:
                result = await agents.run(
                    [{"role": "user", "content": "安排面试"}],
                    runtime,
                    on_text=collect,
                    on_progress=progress,
                )
        self.assertEqual(deltas, ["我先核实候选人。", "\n\n已整理", "面试方案。"])
        stages = [call.args[0] for call in progress.await_args_list]
        self.assertEqual(stages, ["检索岗位与候选人、分析岗位匹配度、准备面试方案", "整理查询结果"])
        self.assertEqual(result, "".join(deltas))
