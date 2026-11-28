"""
@Time : 2026/11/19 20:25
@Author : yuxin
@description : 为 PostgreSQL 集成测试提供隔离的业务表和数据库连接。
@highlights : 每次创建随机 schema，约束所有测试连接的搜索路径，最终核对清理结果。
@problem : 需要在配置的数据库内创建临时 schema 的权限。
"""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from models import Base
from settings import settings


def schema_engine(schema: str) -> AsyncEngine:
    """提供只访问本次测试表的连接池，所有连接均有语句超时。"""
    return create_async_engine(
        os.environ.get("HR_TEST_DATABASE_URL") or settings.DATABASE_URL,
        pool_size=10,
        max_overflow=0,
        pool_timeout=10,
        connect_args={
            "connect_timeout": 5,
            "options": f"-csearch_path={schema} -cstatement_timeout=20000",
        },
    )


def sessions_for(bind: AsyncConnection | AsyncEngine) -> sessionmaker[AsyncSession]:
    """创建测试会话工厂，绑定单连接时可追踪同一后端进程的锁。"""
    return sessionmaker(bind, class_=AsyncSession, expire_on_commit=False)


@asynccontextmanager
async def isolated_postgres() -> AsyncIterator[tuple[str, AsyncEngine]]:
    """提供仅含本次业务表的 schema 和连接池，退出时释放连接并删除该 schema。"""
    schema = "hr_lock_test_" + uuid4().hex
    async with AsyncExitStack() as resources:
        admin_db = schema_engine("public")
        resources.push_async_callback(admin_db.dispose)
        async with admin_db.begin() as admin:
            version = await admin.scalar(text("SHOW server_version"))
            await admin.execute(CreateSchema(schema))
        db = schema_engine(schema)
        try:
            async with db.begin() as conn:
                assert await conn.scalar(text("SELECT current_schema()")) == schema
                await conn.run_sync(Base.metadata.create_all)
            logger.info("开始 PostgreSQL {} 集成验证", version)
            yield schema, db
        finally:
            await db.dispose()
            async with admin_db.begin() as admin:
                await admin.execute(DropSchema(schema, cascade=True))
                assert (
                    await admin.scalar(text("SELECT to_regnamespace(:name)"), {"name": schema})
                    is None
                )
            logger.info("本次临时 schema 已清理")
