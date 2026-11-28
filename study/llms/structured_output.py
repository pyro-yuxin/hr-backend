"""
@Time : 2026/11/05 21:22
@Author : yuxin
@description : 多供应商大模型最终结构化输出客户端。
@highlights : 缓存聊天模型、结构化 Runnable 和 HTTP 连接，统一 OpenAI、百炼与 Claude 的调用方式。
@problem : 只处理最终结构化输出，不包含流式输出、工具编排和业务重试。
"""

import asyncio
import os
from dataclasses import dataclass
from typing import Literal

import httpx
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

LLMProvider = Literal["openai", "dashscope", "anthropic"]


@dataclass(frozen=True, slots=True)
class StructuredModelConfig:
    """描述一个供应商模型的连接和调用参数。"""

    provider: LLMProvider
    model: str
    api_key: str
    base_url: str
    system_prompt: str | None = None
    timeout: float = 60
    max_tokens: int | None = None
    connections: int = 20

    def __post_init__(self) -> None:
        """在创建客户端前校验最基本的连接参数。"""
        if self.provider not in ("openai", "dashscope", "anthropic"):
            raise ValueError(f"不支持的模型供应商: {self.provider}")
        if not self.model.strip():
            raise ValueError("model 不能为空")
        if not self.api_key.strip():
            raise ValueError("api_key 不能为空")
        if not self.base_url.strip():
            raise ValueError("base_url 不能为空")
        if self.system_prompt is not None and not self.system_prompt.strip():
            raise ValueError("system_prompt 不能为空")
        if self.timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens 必须大于 0")
        if self.connections <= 0:
            raise ValueError("connections 必须大于 0")

    @property
    def resolved_base_url(self) -> str:
        """返回调用方配置的供应商地址。"""
        return self.base_url


class StructuredOutputSchema(BaseModel):
    """大模型信息结构化输出模型。"""

    model_name: str | None = Field(default=None, description="模型名称，例如 GPT-6、DeepSeek-V4")
    provider: str | None = Field(default=None, description="模型提供商，例如 OpenAI、DeepSeek")
    model_version: str | None = Field(default=None, description="模型版本")
    description: str | None = Field(default=None, description="模型功能和特点描述")
    capabilities: list[str] | None = Field(
        default=None, description="模型支持的能力，例如文本生成、代码生成、推理"
    )
    context_window: int | None = Field(default=None, description="模型上下文窗口大小，单位为 Token")
    supports_streaming: bool | None = Field(default=None, description="是否支持流式输出")
    supports_tool_calling: bool | None = Field(default=None, description="是否支持工具调用")


class StructuredLLMClient:
    """复用一个供应商模型和连接池，向调用方提供统一结构化输出。"""

    def __init__(self, config: StructuredModelConfig) -> None:
        self._config = config
        self._http_client = None
        if config.provider != "anthropic":
            self._http_client = httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(config.timeout, connect=min(5.0, config.timeout)),
                limits=httpx.Limits(
                    max_connections=config.connections,
                    max_keepalive_connections=config.connections,
                ),
            )
        self._model: BaseChatModel | None = None
        self._structured_models: dict[type[BaseModel], Runnable] = {}
        self._closed = False

    async def __aenter__(self) -> "StructuredLLMClient":
        """进入异步上下文，返回可复用的客户端。"""
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        """退出异步上下文并释放模型相关连接。"""
        await self.aclose()

    def structured_model[T: BaseModel](
        self,
        schema: type[T],
    ) -> Runnable[LanguageModelInput, T]:
        """返回指定 Schema 的结构化 Runnable，同一 Schema 只创建一次。"""
        self._ensure_open()
        cached = self._structured_models.get(schema)
        if cached is not None:
            return cached

        # step1 : 延迟创建基础模型，整个客户端生命周期内只创建一次。
        model = self._chat_model()
        # step2 : 为 Schema 创建结构化 Runnable，并缓存后复用。
        if self._config.provider == "dashscope":
            structured = model.with_structured_output(
                schema,
                method="json_mode",
                extra_body={"enable_thinking": False},
            )
        else:
            method = "json_schema" if self._config.provider == "openai" else "function_calling"
            structured = model.with_structured_output(schema, method=method)
        self._structured_models[schema] = structured
        return structured

    async def ainvoke[T: BaseModel](
        self,
        schema: type[T],
        user_message: str,
    ) -> T:
        """拼接系统提示词和用户消息，调用结构化模型并返回 Pydantic 实例。"""
        # step1 : 组合系统提示词
        system_prompt = self._config.system_prompt
        if self._config.provider == "dashscope" and "json" not in (system_prompt or "").lower():
            system_prompt = f"{system_prompt or ''}\n请按 json 格式输出。".strip()
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_message})
        # step2 : 只把统一消息传给缓存的结构化 Runnable。
        result = await self.structured_model(schema).ainvoke(messages)
        return result

    async def aclose(self) -> None:
        """幂等释放共享 HTTP 连接和 Claude 内部异步客户端。"""
        if self._closed:
            return
        self._closed = True
        if self._model is not None and self._config.provider == "anthropic":
            # ChatAnthropic 当前通过缓存属性持有 AsyncAnthropic，避免再次访问属性创建新连接。
            async_client = self._model.__dict__.get("_async_client")
            if async_client is not None:
                await async_client.close()
        if self._http_client is not None:
            await self._http_client.aclose()

    def _ensure_open(self) -> None:
        """拒绝在客户端关闭后继续创建或调用模型。"""
        if self._closed:
            raise RuntimeError("StructuredLLMClient 已关闭")

    def _chat_model(self) -> BaseChatModel:
        """创建并缓存基础聊天模型。"""
        if self._model is not None:
            return self._model

        config = self._config
        if config.provider == "anthropic":
            kwargs: dict[str, object] = {
                "model_name": config.model,
                "api_key": config.api_key,
                "base_url": config.resolved_base_url,
                "timeout": config.timeout,
                "max_retries": 0,
            }
            if config.max_tokens is not None:
                kwargs["max_tokens_to_sample"] = config.max_tokens
            self._model = ChatAnthropic(**kwargs)
            return self._model

        # step1 : OpenAI 和百炼共用一个应用持有的异步 HTTP 连接池。
        if self._http_client is None:
            raise RuntimeError("兼容接口模型缺少 HTTP 客户端")
        sdk = AsyncOpenAI(
            api_key=config.api_key,
            organization="",
            project="",
            base_url=config.resolved_base_url,
            http_client=self._http_client,
            max_retries=0,
            timeout=config.timeout,
        )
        # step2 : 将兼容接口包装为 LangChain 聊天模型，并复用同一个 SDK。
        self._model = ChatOpenAI(
            model=config.model,
            client=None,
            root_client=None,
            api_key=config.api_key,
            base_url=config.resolved_base_url,
            openai_proxy=None,
            root_async_client=sdk,
            async_client=sdk.chat.completions,
            http_async_client=self._http_client,
            http_socket_options=(),
            max_retries=0,
            timeout=config.timeout,
            max_tokens=config.max_tokens,
            use_responses_api=False,
        )
        self._model.client = None
        self._model.root_client = None
        return self._model


async def main():
    config = StructuredModelConfig(
        provider="dashscope",
        model="deepseek-v4.1-flash-1017",
        api_key=os.environ["DASHSCOPE_API_KEY"],
        base_url=os.environ["DASHSCOPE_BASE_URL"],
        system_prompt=(
            "对于用户的提问要严格按照 schema 定义的结构输出 json。"
            "字段名必须使用 model_name、provider、model_version、description、capabilities、"
            "context_window、supports_streaming、supports_tool_calling。"
            "对于不确定的字段置为 None，不要随意编造结果。"
        ),
    )
    async with StructuredLLMClient(config=config) as client:
        result = await client.ainvoke(StructuredOutputSchema, user_message="介绍一下你自己")
        print(result.model_dump())


if __name__ == "__main__":
    asyncio.run(main())

__all__ = ["LLMProvider", "StructuredLLMClient", "StructuredModelConfig"]
