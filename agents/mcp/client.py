"""
@Time : 2026/11/10 10:42
@Author : yuxin
@description : 管理当前应用到招聘 MCP 服务端的进程内客户端会话。
@highlights : Web 进程复用同一协议会话，工具调用通过回复令牌关联业务后端。
@problem : 仅在所属 Web 进程的事件循环内使用。
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from typing import Self

from loguru import logger
from mcp import Client, Tool

from agents.mcp.server import RUN_TOKEN_KEY, RecruitmentBackend, RecruitmentMCPServer
from settings import settings


class RecruitmentToolError(RuntimeError):
    """表示可以展示给模型或页面的招聘工具调用错误。"""


class RecruitmentMCPClient:
    """在 Web 进程内共享招聘工具连接，并隔离各轮回复的业务上下文。"""

    def __init__(self, client: Client, runs: dict[str, RecruitmentBackend]) -> None:
        """关联已打开的协议连接与服务端使用的回复表。

        Args:
            client: 由进程生命周期管理的 MCP SDK 客户端。
            runs: 以回复租约令牌为键的活跃业务后端。
        """
        self._client = client
        self._runs = runs

    @classmethod
    @asynccontextmanager
    async def connect(cls) -> AsyncIterator[Self]:
        """提供当前 Web 进程的招聘工具连接，生命周期结束时关闭。

        Yields:
            使用单轮提问时限作为读取超时的进程内客户端。
        """
        runs: dict[str, RecruitmentBackend] = {}
        # step1 : 创建本进程唯一的 MCP 服务端和客户端会话，后续请求只绑定业务上下文。
        server = RecruitmentMCPServer(runs)
        stack = AsyncExitStack()
        client = await stack.enter_async_context(
            Client(server.mcp_server, read_timeout_seconds=settings.ASSISTANT_TURN_TIMEOUT)
        )
        try:
            # step2 : 将共享协议连接交给应用生命周期，关闭时由退出栈统一回收。
            yield cls(client, runs)
        finally:
            # SDK 的任务组独立关闭，应用自身的异常保持原类型。
            await stack.aclose()

    @contextmanager
    def bind_run(self, run_token: str, backend: RecruitmentBackend) -> Iterator[None]:
        """在一轮回复期间将工具调用绑定到该轮业务后端。

        Args:
            run_token: 服务端为本轮回复生成的唯一租约令牌。
            backend: 已绑定成员和会话的业务后端。
        """
        self._runs[run_token] = backend
        try:
            # step1 : 注册本轮回复令牌，使 MCP 服务端能找到已授权的业务后端。
            yield
        finally:
            # step2 : 回复结束后立即移除令牌，防止旧请求继续访问业务数据。
            del self._runs[run_token]

    async def list_tools(self) -> list[Tool]:
        """读取固定工具目录，返回名称、说明与参数结构；会话或协议故障抛出 RecruitmentToolError。"""
        try:
            # step1 : 从固定 MCP 目录读取工具名称、描述和参数结构。
            result = await self._client.list_tools()
        except Exception as exc:
            logger.warning("读取招聘 MCP 工具目录失败（{}）", type(exc).__name__)
            raise RecruitmentToolError("招聘工具暂时不可用，请稍后重试") from None
        return result.tools

    async def call_tool(
        self, name: str, arguments: dict[str, object], *, run_token: str
    ) -> dict[str, object]:
        """调用当前回复获准使用的招聘工具。

        Args:
            name: 工具名称。
            arguments: 模型提供的业务参数。
            run_token: 应用注入的回复令牌，通过 MCP 请求元数据传递。

        Returns:
            工具返回的结构化业务结果。

        Raises:
            RecruitmentToolError: 协议调用失败或服务端拒绝本次调用。
        """
        try:
            # step1 : 将应用生成的租约令牌随请求传给 MCP 服务端，禁止模型自带身份。
            result = await self._client.call_tool(name, arguments, meta={RUN_TOKEN_KEY: run_token})
        except Exception as exc:
            logger.warning("招聘 MCP 工具 {} 调用失败（{}）", name, type(exc).__name__)
            raise RecruitmentToolError("招聘工具暂时不可用，请稍后重试") from None
        if result.is_error or not isinstance(result.structured_content, dict):
            raise RecruitmentToolError("招聘工具未能完成请求，请核对输入或稍后重试")
        return result.structured_content
