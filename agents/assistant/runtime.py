"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 保存一轮招聘对话的工具上下文和资源预算。
@description : 保存一轮招聘对话的工具上下文和资源预算。
@highlights : 每轮独立限制总工具调用和子 Agent 并发，不把客户端或权限上下文写入聊天记忆。
@problem : 仅在所属应用事件循环内使用。
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agents.mcp.client import RecruitmentMCPClient, RecruitmentToolError
from settings import settings


@dataclass
class AssistantRuntime:
    """保存本轮回复的工具路由和执行预算，供主 Agent 和专家共用。"""

    mcp_client: RecruitmentMCPClient
    run_token: str = field(repr=False)
    remaining_calls: int = field(default_factory=lambda: settings.ASSISTANT_MAX_TOOL_CALLS)
    agent_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(settings.ASSISTANT_AGENT_CONCURRENCY),
    )
    current_time: str = field(
        default_factory=lambda: datetime.now(
            timezone(timedelta(hours=8)),
        ).isoformat(timespec="seconds")
    )

    def hold_call(self) -> bool:
        """为一次专家委派或业务工具调用预留额度。

        Returns:
            预留成功返回 True；本轮额度已用完时返回 False。
        """
        # 串行执行检查与扣减，中间没有 await，不会发生协程切换。
        if self.remaining_calls <= 0:
            return False
        self.remaining_calls -= 1
        return True

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        """在本轮共享预算内调用招聘业务工具。

        Args:
            name: MCP 工具名称。
            arguments: 传给工具的业务参数。

        Returns:
            工具结果。预算耗尽或工具报告业务错误时，结果包含 error 字段。
        """
        if not self.hold_call():
            return {"error": "本轮工具调用已达上限，请缩小范围或分步处理。"}
        try:
            return await self.mcp_client.call_tool(name, arguments, run_token=self.run_token)
        except RecruitmentToolError as exc:
            return {"error": str(exc)}
