"""
@Time : 2026/11/17 15:49
@Author : yuxin
@module : 统一装配和释放 Web 进程的共享连接和业务服务。
@description : 统一装配和释放 Web 进程的共享连接和业务服务。
@highlights : 通过异步退出栈管理资源依赖，启动失败时回收已创建的资源。
@problem : 每个 Web 进程在自己的事件循环内进入一次，邮件进程独立管理资源。
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import httpx
from loguru import logger

from agents.common.chat_models import create_agent_http_client
from agents.mcp.client import RecruitmentMCPClient
from models import engine
from repositories.common.checkpoints import postgres_checkpointer
from services.assistant.service import AssistantService
from services.common.cache import HRCache, redis_lifespan
from services.resume.service import ResumeService
from settings import settings
from utils.storage.oss_util import OssUtil


@dataclass(frozen=True)
class AppResources:
    """供 Web 请求借用的进程资源，仅在 application_resources 上下文内有效。"""

    http_client: httpx.AsyncClient  # 异步客户端
    recruiting_slots: asyncio.BoundedSemaphore  # Semaphore 增强版，防止超额释放
    cache: HRCache
    oss: OssUtil | None
    resumes: ResumeService
    assistant: AssistantService


@asynccontextmanager
async def application_resources() -> AsyncIterator[AppResources]:
    """在 Web 应用生命周期内提供共享连接和招聘业务服务。

    Yields:
        当前 Web 进程的应用资源，供请求处理器和后台任务在上下文内借用。
    """
    async with AsyncExitStack() as stack:
        # step1 : 先登记数据库和 Redis，确保后续初始化失败时已创建资源仍会回收。
        stack.push_async_callback(engine.dispose)
        redis = await stack.enter_async_context(redis_lifespan())
        http_client = await stack.enter_async_context(
            httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(settings.OCR_HTTP_TIMEOUT, connect=5),
                limits=httpx.Limits(max_connections=settings.OCR_HTTP_CONNECTIONS),
            )
        )
        assistant_client = await stack.enter_async_context(
            create_agent_http_client(
                timeout=settings.ASSISTANT_MODEL_TIMEOUT,
                connections=settings.ASSISTANT_HTTP_CONNECTIONS,
            )
        )
        storage = None
        if settings.oss_configured:
            # step2 : 按配置创建可复用的 OSS 连接池，未配置时保留明确的不可用状态。
            storage = await stack.enter_async_context(
                OssUtil.connection(
                    region=settings.OSS_REGION,
                    endpoint=settings.OSS_ENDPOINT,
                    bucket=settings.OSS_BUCKET_NAME,
                    access_key_id=settings.OSS_ACCESS_KEY_ID,
                    access_key_secret=settings.OSS_ACCESS_KEY_SECRET.get_secret_value(),
                    prefix=settings.OSS_OBJECT_PREFIX,
                    connect_timeout=settings.OSS_CONNECT_TIMEOUT,
                    read_timeout=settings.OSS_READ_TIMEOUT,
                    max_connections=settings.OSS_MAX_CONNECTIONS,
                    max_attempts=settings.OSS_MAX_ATTEMPTS,
                    operation_timeout=settings.OSS_OPERATION_TIMEOUT,
                )
            )
        else:
            logger.warning("OSS 尚未配置，上传、预览和解析接口暂不可用；请填写后端 .env 后重启")

        resumes = ResumeService(http_client, storage)
        # step3 : 创建上传服务；解析消息由独立 Outbox Worker 发布。
        cache = HRCache(redis)
        checkpointer = await stack.enter_async_context(
            postgres_checkpointer(settings.ASSISTANT_CHECKPOINT_CONNECTIONS)
        )
        mcp_client = await stack.enter_async_context(RecruitmentMCPClient.connect())
        assistant = AssistantService(
            assistant_client, redis, mcp_client=mcp_client, checkpointer=checkpointer
        )
        # step4 : Web 进程不运行评分 Worker，评分由独立 Kafka 进程负责。
        yield AppResources(
            cache=cache,
            oss=storage,
            resumes=resumes,
            http_client=http_client,
            assistant=assistant,
            recruiting_slots=asyncio.BoundedSemaphore(settings.RECRUITING_JOB_LIMIT),
        )
