from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from router.assistant.routes import router as assistant_router
from router.candidate.routes import router as candidate_router
from router.dashboard.routes import router as dashboard_router
from router.organization.departments import router as department_router
from router.position.careers import router as careers_router
from router.position.routes import router as position_router
from router.resume.media import router as media_router
from router.user.routes import router as user_router
from services.common.lifespan import application_resources
from settings import settings

logger.remove()

logger.add(
    "log/app.log",
    rotation="10 MB",  # 每个文件最大 10MB
    retention="7 days",  # 保留最近 7 天的日志
    compression="zip",  # 压缩旧日志为 zip 文件
    level="INFO",  # 最低记录级别
    format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {name}:{function}:{line} - {message}",
    encoding="utf-8",
    enqueue=True,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """将统一管理的进程资源接入请求上下文，邮件轮询由独立进程运行。"""
    async with application_resources() as resources:
        app.state.cache = resources.cache
        app.state.oss = resources.oss
        app.state.resumes = resources.resumes
        app.state.http_client = resources.http_client
        app.state.recruiting_slots = resources.recruiting_slots
        app.state.assistant = resources.assistant
        yield


app = FastAPI(lifespan=lifespan)

# 允许跨域访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(user_router)
app.include_router(position_router)
app.include_router(candidate_router)
app.include_router(dashboard_router)
app.include_router(media_router)
app.include_router(careers_router)
app.include_router(assistant_router)
app.include_router(department_router)
