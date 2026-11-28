"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义模型供应商凭据、地址及 API 进程共享 HTTP 客户端参数。
@highlights : 各业务模型复用供应商配置；共享 HTTP 池供 OCR 与钉钉服务借用。
@problem : HTTP 客户端仍由应用生命周期管理，具体模型及超时在对应业务模块配置。
"""

from typing import Literal

from pydantic import BaseModel, Field

LLMProvider = Literal["dashscope", "openai", "anthropic"]


class LLMSettings(BaseModel):
    """配置模型供应商凭据、模型路由和共享 HTTP 客户端。"""

    DASHSCOPE_API_KEY: str = Field(
        description="阿里云百炼 API 密钥，供简历 OCR、投递自动流程及招聘助手共用"
    )
    DASHSCOPE_BASE_URL: str = Field(
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        description="阿里云百炼 OpenAI 兼容接口地址",
    )
    OPENAI_API_KEY: str | None = Field(None, description="OpenAI API 密钥，使用 OpenAI 模型时必填")
    OPENAI_BASE_URL: str = Field("https://api.openai.com/v1", description="OpenAI 兼容接口地址")

    ANTHROPIC_API_KEY: str | None = Field(
        None, description="Anthropic API 密钥，使用 Claude 模型时必填"
    )
    ANTHROPIC_BASE_URL: str = Field(
        "https://api.anthropic.com", description="Anthropic API 接口地址"
    )

    OCR_HTTP_CONNECTIONS: int = Field(
        8, ge=1, description="每个 API 进程供 OCR 与钉钉服务复用的 HTTP 最大连接数"
    )
    OCR_HTTP_TIMEOUT: float = Field(
        30, gt=0, description="共享 HTTP 客户端的默认超时，单位：秒；具体业务可设置独立超时"
    )
