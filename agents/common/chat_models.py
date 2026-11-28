"""
@Time : 2026/11/06 10:46
@Author : yuxin
@description : 创建多供应商聊天模型，并统一最终结构化输出入口。
@highlights : 百炼和 OpenAI 使用兼容客户端，Claude 使用 Anthropic 适配器，业务层只接收统一模型和 Pydantic 结构。
@problem : Claude 客户端由 langchain-anthropic 模型实例按其生命周期管理。
"""

import httpx
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from openai import AsyncOpenAI
from pydantic import BaseModel

from settings import settings
from settings.common.llm import LLMProvider


def create_agent_http_client(*, timeout: float, connections: int) -> httpx.AsyncClient:
    """创建进程内复用的 Agent HTTP 池；调用方负责上下文退出时关闭，不跨事件循环共享。

    timeout 限制读取、写入和等待连接的时间，连接超时最多五秒；容量由对应入口配置。
    传输层不自动重试，模型重试与业务重试由各自调用方限制。
    """
    return httpx.AsyncClient(
        trust_env=False,
        timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
        limits=httpx.Limits(max_connections=connections, max_keepalive_connections=connections),
    )


def create_chat_model(
    model_id: str,
    client: httpx.AsyncClient,
    *,
    timeout: float,
    max_tokens: int | None = None,
    provider: LLMProvider = "dashscope",
) -> BaseChatModel:
    """按供应商创建统一聊天模型，业务层只依赖 BaseChatModel。"""
    if provider == "anthropic":
        return _create_anthropic_model(model_id, timeout, max_tokens)

    if provider == "openai" or provider == "dashscope":
        return _create_openai_model(model_id, provider, client, timeout, max_tokens)

    raise ValueError("供应商缺失!")

def create_structured_model[T: BaseModel](
    model_id: str,
    client: httpx.AsyncClient,
    *,
    provider: LLMProvider,
    schema: type[T],
    timeout: float,
    max_tokens: int | None = None,
) -> Runnable[LanguageModelInput, T]:
    """创建只返回指定 Pydantic 结构的模型，隐藏各供应商的输出协议差异。"""
    model = create_chat_model(
        model_id,
        client,
        timeout=timeout,
        max_tokens=max_tokens,
        provider=provider,
    )
    # step1 : 选择供应商支持的结构化协议，调用方不传递厂商专属参数。
    if provider == "dashscope":
        return model.with_structured_output(
            schema,
            method="json_mode",
            extra_body={"enable_thinking": False},
        )
    method = "json_schema" if provider == "openai" else "function_calling"
    # step2 : LangChain 负责将原始响应解析为 Pydantic 实例并执行字段校验。
    return model.with_structured_output(schema, method=method)


def _provider_api_key(provider: LLMProvider) -> str:
    """返回指定供应商的凭据，未配置时在应用启动或任务创建阶段明确失败。"""
    api_key = {
        "dashscope": settings.DASHSCOPE_API_KEY,
        "openai": settings.OPENAI_API_KEY,
        "anthropic": settings.ANTHROPIC_API_KEY,
    }.get(provider)
    if not api_key:
        raise RuntimeError(f"{provider} 模型供应商未配置 API 密钥")
    return api_key

def _create_anthropic_model(model_id: str, timeout: float, max_tokens: int | None) -> BaseChatModel:
    """创建 Claude 模型；Anthropic SDK 客户端由该长生命周期模型实例管理。"""
    from langchain_anthropic import ChatAnthropic

    kwargs: dict[str, object] = {
        "model_name": model_id,
        "api_key": _provider_api_key("anthropic"),
        "base_url": settings.ANTHROPIC_BASE_URL,
        "timeout": timeout,
        "max_retries": 0,
    }
    if max_tokens is not None:
        kwargs["max_tokens_to_sample"] = max_tokens
    return ChatAnthropic(**kwargs)

def _create_openai_model(model_id: str, provider: LLMProvider,client: httpx.AsyncClient,timeout: float, max_tokens: int | None) -> BaseChatModel:
    api_key = _provider_api_key(provider)
    base_url = settings.DASHSCOPE_BASE_URL if provider == "dashscope" else settings.OPENAI_BASE_URL
    # step1 : 用当前应用持有的 HTTP 连接创建 OpenAI 兼容 SDK。
    sdk = AsyncOpenAI(
        api_key=api_key,
        organization="",
        project="",
        base_url=base_url,
        http_client=client,
        max_retries=0,
        timeout=timeout,
    )
    # step2 : 将百炼和 OpenAI 的兼容接口包装成同一个 LangChain 模型类型。
    model = ChatOpenAI(
        model=model_id,
        client=None,
        root_client=None,
        api_key=api_key,
        base_url=base_url,
        openai_proxy=None,
        root_async_client=sdk,
        async_client=sdk.chat.completions,
        http_async_client=client,
        http_socket_options=(),
        max_retries=0,
        timeout=timeout,
        max_tokens=max_tokens,
        use_responses_api=False,
    )
    # 仅使用异步入口，清除 LangChain 为同步入口自动创建的额外客户端。
    model.client = None
    model.root_client = None
    return model