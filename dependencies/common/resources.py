"""
@Time : 2026/11/03 16:58
@Author : yuxin
@description : 为 API 请求提供数据库会话与业务缓存。
@highlights : 会话按请求归还，缓存服务由应用生命周期创建并复用。
@problem : 无
"""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from models import AsyncSessionFactory
from services.common.cache import HRCache


def get_session_factory() -> sessionmaker[AsyncSession]:
    """返回由应用管理的会话工厂，供需要独立短事务的业务编排借用。"""
    return AsyncSessionFactory


async def get_session_instance() -> AsyncIterator[AsyncSession]:
    """为当前请求提供一个会话，请求结束或抛出异常时关闭会话。"""
    async with AsyncSessionFactory() as session:
        yield session


async def get_cache_instance(request: Request) -> HRCache:
    """返回当前 API 实例在启动时创建的缓存服务。"""
    return request.app.state.cache
