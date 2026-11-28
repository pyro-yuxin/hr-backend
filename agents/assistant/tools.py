"""
@Time : 2026/11/18 11:21
@Author : yuxin
@module : 注册招聘主 Agent 调用专业子 Agent 的委派工具。
@description : 注册招聘主 Agent 调用专业子 Agent 的委派工具。
@highlights : 统一工具参数、调用预算、并发控制及进度文案，新增专家在此注册。
@problem : 专家和上下文均借用应用资源，本模块不创建或关闭 MCP 及 HTTP 客户端。
"""

from collections.abc import Mapping
from typing import Annotated, Protocol

from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool
from pydantic import Field

from agents.assistant.runtime import AssistantRuntime
from agents.sub_agents.candidate_search.agent import CandidateSearchAgent
from agents.sub_agents.evaluation.agent import EvaluationAgent
from agents.sub_agents.interview.agent import InterviewAgent
from settings import settings


class SubAgent(Protocol):
    """定义子 Agent 的任务执行接口。"""

    async def run(self, task: str, runtime: AssistantRuntime) -> str:
        """使用本轮运行上下文处理任务并返回交接文本，异常由上层统一处理。"""
        ...


class AssistantToolRegistry:
    """统一注册子 Agent 的委派工具与进度文案，只持有可复用的专家对象。"""

    def __init__(self, model: BaseChatModel, mcp_tools: Mapping[str, BaseTool]) -> None:
        """借用共享模型及 MCP 工具构建现有专家；新增子 Agent 在本处注册。"""
        self._tools: dict[str, BaseTool] = {}
        self._progress_labels: dict[str, str] = {}

        # 将三个子agent注册为工具
        self.register(
            name="delegate_candidate_search",
            agent=CandidateSearchAgent(model, mcp_tools),
            description="候选人检索专家：交给检索专家查找授权岗位、候选人及其最新状态，返回真实投递 ID 和检索范围。",
            progress_label="检索岗位与候选人",
        )
        self.register(
            name="delegate_evaluation",
            agent=EvaluationAgent(model, mcp_tools),
            description="简历评估专家：交给评估专家比较已查明的投递及其岗位匹配度，任务须包含真实投递 ID。",
            progress_label="分析岗位匹配度",
        )
        self.register(
            name="delegate_interview_planning",
            agent=InterviewAgent(model, mcp_tools),
            description="面试专家：交给面试专家查询可约时间并生成待 HR 确认的操作清单，必须包含明确投递和要求。",
            progress_label="准备面试方案",
        )

    def register(
        self,
        *,
        name: str,
        agent: SubAgent,
        description: str,
        progress_label: str,
    ) -> None:
        """注册专家、模型说明及进度文案；名称重复或必填文本为空时抛出 ValueError。"""
        if name in self._tools:
            raise ValueError(f"委派工具名称重复：{name}")
        if not name.strip() or not description.strip() or not progress_label.strip():
            raise ValueError("委派工具名称、调用说明和进度文案不能为空")

        @tool(name, description=description)
        async def delegate(
            task: Annotated[str, Field(min_length=1, max_length=settings.ASSISTANT_TASK_MAX_CHARS)],
            runtime: ToolRuntime[AssistantRuntime],
        ) -> str:
            """使用框架注入的本轮上下文调用已注册的专家，返回任务交接文本。"""
            # 每次调用才取得本轮预算和名额，注册时不捕获 MCP 客户端或用户会话。
            context = runtime.context
            if not context.hold_call():
                return "本轮工具调用已达上限，请缩小范围或分步处理。"
            async with context.agent_slots:
                return await agent.run(task, context)

        self._tools[name] = delegate
        self._progress_labels[name] = progress_label

    @property
    def tools(self) -> list[BaseTool]:
        """按注册顺序返回工具列表，修改返回列表不会改变注册记录。"""
        return list(self._tools.values())

    @property
    def progress_labels(self) -> dict[str, str]:
        """返回工具名到页面进度文案的映射副本，供主图的流式输出使用。"""
        return self._progress_labels.copy()
