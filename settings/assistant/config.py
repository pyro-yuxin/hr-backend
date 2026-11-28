"""
@Time : 2026/11/10 14:45
@Author : yuxin
@module : 招聘助手配置
@description : 定义招聘对话助手的模型、并发、分页及操作清单约束。
@highlights : 工具预算、详情批次与会话摘要独立配置，启动时校验预算关系。
@problem : 并发与连接容量按 API 进程计算，修改后需要重启相应进程。
"""

from typing import Self

from pydantic import BaseModel, Field, model_validator

from settings.common.llm import LLMProvider


class AssistantSettings(BaseModel):
    """配置招聘助手的模型、资源预算和操作清单时限。"""

    ASSISTANT_MODEL: str = Field(
        "qwen3.8-plus", description="招聘主 Agent 与专业子 Agent 共用的文本模型名称，需支持工具调用"
    )
    ASSISTANT_MODEL_PROVIDER: LLMProvider = Field("dashscope", description="招聘助手模型供应商")
    ASSISTANT_MODEL_TIMEOUT: float = Field(
        45, gt=0, description="招聘助手模型单次请求的超时，单位：秒"
    )
    ASSISTANT_MAX_TOKENS: int = Field(
        30000, ge=256, le=36000, description="招聘助手模型单次响应的最大输出 Token 数"
    )
    ASSISTANT_RECURSION_LIMIT: int = Field(
        16, ge=4, le=32, description="每个招聘 Agent 图单次运行允许的最大执行步数"
    )
    ASSISTANT_REPLY_MAX_CHARS: int = Field(
        50000,
        ge=1,
        le=100000,
        description="助手整条回复的最大字符数，包含工具前后的公开正文与段落分隔，统一限制推送、返回和保存；不提前终止模型生成",
    )
    ASSISTANT_TASK_MAX_CHARS: int = Field(
        10000, ge=1, le=100000, description="主 Agent 委派给单个专家的任务文本字符数上限"
    )
    ASSISTANT_CANDIDATE_FIELD_MAX_CHARS: int = Field(
        3000, ge=1, le=20000, description="候选人详情中每个履历字段返回给助手的字符数上限"
    )
    ASSISTANT_POSITION_REQUIREMENTS_MAX_CHARS: int = Field(
        6000, ge=1, le=50000, description="单个岗位要求返回给助手的字符数上限"
    )
    ASSISTANT_POSITION_SEARCH_LIMIT: int = Field(
        20, ge=1, le=100, description="单次岗位检索最多返回的岗位数量，不限制数据库岗位总数"
    )
    ASSISTANT_CONVERSATION_LIST_LIMIT: int = Field(
        50, ge=1, le=200, description="会话列表最多读取的最近会话数量"
    )
    ASSISTANT_PLAN_LIST_LIMIT: int = Field(
        60, ge=1, le=200, description="会话详情最多返回的操作清单数量，沿用创建时间升序"
    )
    ASSISTANT_TURN_TIMEOUT: float = Field(
        240,
        gt=0,
        allow_inf_nan=False,
        description="一轮招聘提问的总时限，含摘要与工具调用，单位：秒",
    )
    ASSISTANT_PLAN_BASE_SECONDS: float = Field(
        15, gt=0, allow_inf_nan=False, description="每张清单的固定执行预算，单位：秒"
    )
    ASSISTANT_PLAN_SECONDS_PER_ACTION: float = Field(
        50,
        gt=0,
        allow_inf_nan=False,
        description="每项动作的预计耗时，也是领取动作所需的剩余预算，单位：秒",
    )
    ASSISTANT_PLAN_MAX_TIMEOUT: float = Field(
        260, gt=0, allow_inf_nan=False, description="整张清单的执行时限上限，单位：秒"
    )
    ASSISTANT_MAX_CONCURRENT: int = Field(
        8, ge=1, le=16, description="每个 API 进程同时处理招聘助手任务的最大数量"
    )
    ASSISTANT_AGENT_CONCURRENCY: int = Field(
        3, ge=1, le=8, description="同一轮招聘对话内允许并行运行的专业子 Agent 数量上限"
    )
    ASSISTANT_MAX_TOOL_CALLS: int = Field(
        24, ge=1, le=100, description="每轮专家委托与业务工具调用共享的总次数上限"
    )
    ASSISTANT_CANDIDATE_PAGE_SIZE: int = Field(
        10,
        ge=1,
        le=30,
        description="每页候选人的默认数量及上限；通过游标继续查询，不限制匹配候选人的总人数",
    )
    ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE: int = Field(
        10,
        ge=1,
        le=30,
        description="单次读取候选人履历详情的批次上限；比较更多候选人时分批调用",
    )
    ASSISTANT_MAX_CANDIDATE_CARDS: int = Field(
        100,
        ge=1,
        le=300,
        description="每条助手回复最多保存的候选人卡片数，与查询页数和详情批次独立",
    )
    ASSISTANT_MAX_ACTIONS: int = Field(
        5, ge=1, le=20, description="每份待 HR 确认的操作清单最多包含的动作数量"
    )
    ASSISTANT_SUMMARY_TRIGGER_TOKENS: int = Field(
        32000, ge=1024, description="模型历史达到此估算 token 数时生成摘要"
    )
    ASSISTANT_SUMMARY_KEEP_TOKENS: int = Field(
        12000, ge=512, description="摘要后保留的最近完整消息的估算 token 预算"
    )
    ASSISTANT_SUMMARY_MAX_TOKENS: int = Field(
        2000, ge=256, le=8000, description="摘要模型单次输出 token 上限"
    )
    ASSISTANT_CHECKPOINT_CONNECTIONS: int = Field(
        2, ge=1, le=16, description="每个 Web 进程的招聘助手 PostgreSQL 检查点连接数上限"
    )
    ASSISTANT_PLAN_TTL: int = Field(
        1800, ge=60, le=86400, description="待执行操作清单的有效期，单位：秒"
    )
    ASSISTANT_CACHE_TTL: int = Field(
        30,
        ge=1,
        le=300,
        description="同一轮、同一操作者下的面试官忙闲缓存有效期，单位：秒；执行前重新检查冲突",
    )
    ASSISTANT_HTTP_CONNECTIONS: int = Field(
        8, ge=1, le=64, description="每个 API 进程供招聘助手模型复用的 HTTP 最大连接数"
    )

    def plan_timeout(self, action_count: int) -> float:
        """按已确认快照中的动作数量 action_count 计算整张清单可用的秒数。"""
        return min(
            self.ASSISTANT_PLAN_MAX_TIMEOUT,
            self.ASSISTANT_PLAN_BASE_SECONDS
            + action_count * self.ASSISTANT_PLAN_SECONDS_PER_ACTION,
        )

    @model_validator(mode="after")
    def validate_plan_timeout(self) -> Self:
        """返回当前配置。清单时限不足以领取一项动作并留出准备时间时抛出 ValueError。"""
        if self.ASSISTANT_PLAN_MAX_TIMEOUT <= self.ASSISTANT_PLAN_SECONDS_PER_ACTION:
            raise ValueError("清单执行时限上限必须大于单项动作预算")
        return self

    @model_validator(mode="after")
    def validate_memory_budgets(self) -> Self:
        """校验近期消息和摘要的 token 预算是否低于压缩触发阈值。

        Returns:
            通过预算校验的当前配置。

        Raises:
            ValueError: 近期消息预算与摘要输出上限之和达到或超过触发阈值。
        """
        if (
            self.ASSISTANT_SUMMARY_KEEP_TOKENS + self.ASSISTANT_SUMMARY_MAX_TOKENS
            >= self.ASSISTANT_SUMMARY_TRIGGER_TOKENS
        ):
            raise ValueError("近期消息与摘要的 token 预算之和必须小于摘要触发阈值")
        return self
