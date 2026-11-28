"""
@Time : 2026/11/19 09:00
@Author : yuxin
@description : 为 Web 招聘助手和邮件工作进程提供 LangGraph PostgreSQL 检查点存储。
@highlights : 每个进程复用有界异步连接池，以同一把数据库锁串行初始化框架表。
@problem : 进程启动需要可连接的 PostgreSQL 和检查点建表权限。
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from settings import settings


@asynccontextmanager
async def postgres_checkpointer(max_connections: int) -> AsyncIterator[AsyncPostgresSaver]:
    """在异步上下文中提供 PostgreSQL 检查点存储。

    Args:
        max_connections: 当前进程为检查点存储保留的最大数据库连接数。

    Yields:
        供当前事件循环共享的检查点存储，其连接池在上下文退出时关闭。

    Raises:
        PoolTimeout: 在连接池等待期限内未取得连接。
        psycopg.Error: 初始化检查点表或获取数据库锁失败。
    """
    # step1 : 创建当前进程复用的有界连接池，退出上下文时关闭全部连接。
    async with AsyncConnectionPool(
        settings.DATABASE_AGENT_URL,
        open=False,
        min_size=0,
        max_size=max_connections,
        timeout=10,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": 5,
        },
    ) as pool:
        async with pool.connection() as connection:
            # step2 : 通过 PostgreSQL advisory lock 保证多进程只初始化一次检查点表。
            await connection.execute("SET lock_timeout TO '10s'")
            try:
                await connection.execute(
                    "SELECT pg_advisory_lock(hashtextextended('hr:checkpoint:setup', 0))"
                )
                try:
                    await AsyncPostgresSaver(connection).setup()
                finally:
                    await connection.execute(
                        "SELECT pg_advisory_unlock(hashtextextended('hr:checkpoint:setup', 0))"
                    )
            finally:
                await connection.execute("RESET lock_timeout")
        # step3 : 初始化完成后把连接池包装成长期检查点服务，供当前事件循环复用。
        yield AsyncPostgresSaver(pool)
