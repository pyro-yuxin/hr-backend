"""
@Time : 2026/11/09 14:33
@Author : yuxin
@module : 将 MCP 工具目录转换为 LangChain 可调用的工具。
@description : 将 MCP 工具目录转换为 LangChain 可调用的工具。
@highlights : 直接复用 MCP 描述与 JSON Schema，执行时由框架注入本轮上下文和预算。
@problem : 仅适配本项目返回结构化字典的异步招聘工具；不持有用户身份或 MCP 会话。
"""

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool
from mcp import Tool

from agents.assistant.runtime import AssistantRuntime


def create_tool(definition: Tool) -> StructuredTool:
    """接收 MCP 工具定义并返回异步 LangChain 工具，名称、描述和参数均沿用协议定义。"""

    async def call_tool(
        runtime: ToolRuntime[AssistantRuntime], **arguments: object
    ) -> dict[str, object]:
        """使用框架注入的本轮上下文调用 MCP，预算及错误处理统一由运行上下文负责。"""
        return await runtime.context.call_tool(definition.name, arguments)

    return StructuredTool(
        name=definition.name,
        description=definition.description or "",
        args_schema=definition.input_schema,
        coroutine=call_tool,
    )
