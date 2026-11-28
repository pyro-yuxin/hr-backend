"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 定义仓储共享的会话依赖。
@highlights : 仓储借用业务事务的会话，返回数据库查询结果，不管理资源生命周期。
@problem : 调用方负责事务提交或回滚。
"""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase


class BaseRepo:
    """借用调用方的数据库会话，不负责提交事务或关闭连接。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def save[T: DeclarativeBase](self, entity: T) -> T:
        """将实体写入当前事务并返回含数据库生成字段的实体。

        Args:
            entity: 待保存的 ORM 实体。

        Returns:
            已刷新、尚未提交的实体。
        """
        self.session.add(entity)
        await self.session.flush()
        return entity


def is_unique_conflict(exc: IntegrityError) -> bool:
    """识别生产 PostgreSQL 与测试 SQLite 的唯一约束冲突。"""
    return (
        getattr(exc.orig, "sqlstate", None) == "23505"
        or getattr(exc.orig, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_UNIQUE"
    )
