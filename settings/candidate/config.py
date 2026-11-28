"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义投递评分建议和邮件协商的模型、超时及任务配置。
@highlights : 评分 Worker 使用独立 HTTP 客户端和 Kafka 消费进程，模型及任务时限集中管理。
@problem : 旧评分并发配置仅为兼容历史配置，不再控制 Web 进程。
"""

from pydantic import BaseModel, Field

from settings.common.llm import LLMProvider


class CandidateSettings(BaseModel):
    """配置招聘后台任务和单份投递自动工作流。"""

    # Web 请求与评分 Worker 使用不同的并发边界。
    RECRUITING_JOB_LIMIT: int = Field(
        4,
        ge=1,
        description="每个 API 进程的简历上传和解析接口并发上限",
    )
    CANDIDATE_TASK_TIMEOUT: float = Field(
        180, gt=0, description="单份候选人评分任务的模型处理时限，单位：秒"
    )
    CANDIDATE_MODEL: str = Field(
        "deepseek-v4-pro", description="面试邮件协商的主要文本模型，同时作为评分建议的备用模型"
    )
    CANDIDATE_MODEL_PROVIDER: LLMProvider = Field(
        "dashscope", description="面试邮件协商和评分备用模型供应商"
    )
    CANDIDATE_SCORE_MODEL: str = Field(
        "qwen3.6-plus", description="候选人岗位匹配评分的主要文本模型，同时作为投递流程备用模型"
    )
    CANDIDATE_SCORE_MODEL_PROVIDER: LLMProvider = Field(
        "dashscope", description="候选人评分主模型供应商"
    )
    CANDIDATE_SCORE_THRESHOLD: int = Field(
        5,
        ge=1,
        le=10,
        description="AI 评分建议阈值，单位：分；总分严格大于该值时建议通过，最终初筛由 HR 确认，不自动发送邀请",
    )
    CANDIDATE_MODEL_TIMEOUT: float = Field(
        45, gt=0, description="投递流程和评分模型单次请求的超时，单位：秒"
    )
    PUBLIC_APPLICATIONS_PER_HOUR: int = Field(
        30, ge=1, description="单个来源地址每小时允许的公开投递请求数"
    )
