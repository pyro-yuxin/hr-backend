"""
@Time : 2026/11/10 10:42
@Author : yuxin
@module : 封装当前应用内部使用的招聘 MCP 服务端，统一注册业务工具。
@description : 封装当前应用内部使用的招聘 MCP 服务端，统一注册业务工具。
@highlights : 工具在启动时注册，通过请求元数据找到本轮回复的业务后端。
@problem : 仅供同一 Web 进程的应用客户端调用,无法被别的服务所使用。
"""

from collections.abc import Mapping
from typing import Annotated, Final, Protocol

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from models.candidate.model import CandidateStatusEnum
from schemas.assistant.assistant_schema import ActionDraft
from settings import settings

RUN_TOKEN_KEY: Final = "hr-system/run-token"


class RecruitmentBackend(Protocol):
    """为 MCP 工具提供业务数据和操作能力。"""

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        """执行指定业务工具并返回结构化结果；业务实现负责权限及参数校验。"""
        ...


class RecruitmentMCPServer:
    """为同一 Web 进程的活跃回复提供招聘工具。"""

    def __init__(self, runs: Mapping[str, RecruitmentBackend]) -> None:
        """创建使用当前招聘配置的 MCP 工具目录。

        Args:
            runs: 客户端维护的活跃回复表，供工具按请求令牌查找业务后端。
        """
        self._runs = runs
        self.mcp_server = MCPServer("recruitment", log_level="WARNING")
        self._register_tools()

    def _backend(self, ctx: Context) -> RecruitmentBackend:
        """返回请求元数据绑定的业务后端，缺少有效令牌时抛出 ToolError。"""
        # 从 MCP 请求元数据中读取本轮回复令牌，并找到对应的业务会话。
        token = (ctx.request_context.meta or {}).get(RUN_TOKEN_KEY, "")
        backend = self._runs.get(token)
        if backend is None:
            raise ToolError("招聘工具调用缺少有效的回复令牌")
        return backend

    def _register_tools(self) -> None:
        """注册招聘工具。SDK 注入的请求上下文对模型不可见。"""

        @self.mcp_server.tool()
        async def find_positions(ctx: Context, query: str = "") -> dict[str, object]:
            """按岗位关键词查询当前 HR 可见的岗位，并返回岗位 ID。"""
            return await self._backend(ctx).call_tool("find_positions", {"query": query})

        @self.mcp_server.tool()
        async def search_candidates(
            ctx: Context,
            position_id: str | None = None,
            status: Annotated[
                CandidateStatusEnum | None,
                Field(description="候选人的招聘流程状态，仅接受列出的枚举值；不传表示不限状态"),
            ] = None,
            keyword: str = "",
            cursor: Annotated[str | None, Field(min_length=1, max_length=1024)] = None,
            page_size: Annotated[
                int | None, Field(ge=1, le=settings.ASSISTANT_CANDIDATE_PAGE_SIZE)
            ] = None,
        ) -> dict[str, object]:
            """分页查询授权范围内的候选人记录。

            按岗位、状态、技能或姓名筛选，并按投递时间倒序返回，不按匹配度排序。
            首次查询不传 cursor；has_more 为 true 时，使用原筛选条件和 next_cursor 继续查询。
            total 是全部匹配数量，不代表当前页已经包含全部记录；只查看名单时无需再查详情。
            """
            return await self._backend(ctx).call_tool(
                "search_candidates",
                {
                    "position_id": position_id,
                    "status": status.value if status is not None else None,
                    "keyword": keyword,
                    "cursor": cursor,
                    "page_size": page_size,
                },
            )

        @self.mcp_server.tool()
        async def get_candidates(
            ctx: Context,
            candidate_ids: Annotated[
                list[str],
                Field(
                    min_length=1,
                    max_length=settings.ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE,
                ),
            ],
        ) -> dict[str, object]:
            """批量读取授权范围内的候选人详情。

            返回真实投递 ID 对应的履历、岗位要求和最新面试进度，包括邀约、预约及回信处理状态。
            查询回信或面试安排结果时必须调用本工具；回信处理完成不代表预约成功。
            超过数组最大数量时分批调用；只查看名单时无需调用本工具。
            """
            return await self._backend(ctx).call_tool(
                "get_candidates", {"candidate_ids": candidate_ids}
            )

        @self.mcp_server.tool()
        async def get_interview_slots(ctx: Context, candidate_id: str) -> dict[str, object]:
            """查询此投递实际或默认面试官的可约时段，安排面试前使用；只返回忙闲结果，不接受任意员工身份。"""
            return await self._backend(ctx).call_tool(
                "get_interview_slots", {"candidate_id": candidate_id}
            )

        @self.mcp_server.tool()
        async def make_action_plan(
            ctx: Context, actions: list[ActionDraft]
        ) -> dict[str, object]:
            """保存待 HR 点击确认的操作清单，支持 HR 确认初筛并邀请、人工安排面试；不发邮件、不创建日程、不变更投递状态。"""
            return await self._backend(ctx).call_tool(
                "make_action_plan",
                {
                    "actions": [
                        action.model_dump(mode="json", exclude_none=True) for action in actions
                    ],
                },
            )
