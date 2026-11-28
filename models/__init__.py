"""
@Time : 2026/11/17 17:11
@Author : yuxin
@description : 提供数据库引擎、会话工厂和业务模型的公共字段。
@highlights : 统一主键、时间字段及约束命名，集中注册各业务表。
@problem : 数据库连接池由运行入口在退出时释放，会话由各请求或任务关闭。
"""

from datetime import datetime, timedelta, timezone

from shortuuid import uuid
from sqlalchemy import Connection, DateTime, MetaData, String, Table, event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

# DeclarativeBase：所有数据库模型（表）的基类
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from repositories.assistant.visibility import visibility_ddl
from settings import settings

# 创建异步数据库引擎
engine = create_async_engine(
    settings.DATABASE_URL,
    # 将输出所有执行SQL的日志（默认是关闭的）
    echo=False,
    # 连接池大小（默认是5个）
    pool_size=10,
    # 允许连接池最大的连接数（默认是10个）
    max_overflow=20,
    # 获得连接超时时间（默认是30s）
    pool_timeout=10,
    # 连接回收时间（默认是-1，代表永不回收）
    pool_recycle=3600,
    # 连接前是否预检查（默认为False）
    pool_pre_ping=True,
)

# 创建异步会话工厂
AsyncSessionFactory = sessionmaker(
    # Engine或者其子类对象（这里是AsyncEngine）
    bind=engine,
    # Session类的代替（默认是Session类），异步会话
    class_=AsyncSession,
    # 是否在查找之前执行flush（刷新）操作（默认是True）
    autoflush=True,
    # 是否在执行commit操作后Session就过期（默认是True）
    expire_on_commit=False,
)


# 创建 Declarative Base
# 定义命名约定的Base类
class Base(DeclarativeBase):
    """定义所有 ORM 模型共用的声明基类。"""

    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class BaseModel(Base):
    """提供主键和创建、更新时间的抽象模型，不单独创建数据库表。"""

    __abstract__ = True  # 这是抽象类，不会创建表

    @staticmethod
    def _beijing_now() -> datetime:
        """返回数据库约定的无时区北京时间，避免依赖服务器本地时区。"""
        return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)

    id: Mapped[str] = mapped_column(
        String(100),
        primary_key=True,
        default=lambda: uuid(),
        comment="记录主键，未显式指定时生成短 UUID",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_beijing_now,
        comment="记录创建时间，未显式指定时取应用进程当前时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_beijing_now,
        onupdate=_beijing_now,
        comment="记录最近修改时间，ORM 更新时自动刷新",
    )


# 基类定义后加载所有表，确保迁移和独立入口注册完整元数据。
from models.assistant import model as assistant_model  # noqa: E402, F401
from models.candidate import model as candidate_model  # noqa: E402, F401
from models.candidate import score_task as candidate_score_task_model  # noqa: E402, F401
from models.email import reply as reply_model  # noqa: E402, F401
from models.interview import model as interview_model  # noqa: E402, F401
from models.organization import position as position_model  # noqa: E402, F401
from models.resume import parse as resume_parse_model  # noqa: E402, F401
from models.user import model as user_model  # noqa: E402, F401


@event.listens_for(Base.metadata, "after_create")
def _create_visibility_triggers(
    metadata: MetaData, connection: Connection, *, tables: list[Table], **kwargs: object
) -> None:
    """在新建业务表的数据库中安装与 Alembic 相同的会话失效规则。"""
    if any(table.name == "assistant_conversations" for table in tables):
        for statement in visibility_ddl(connection.dialect.name):
            connection.exec_driver_sql(statement)
