"""
@Time : 2026/11/11 14:00
@Author : yuxin
@description : 按当前员工职责查询招聘待办与个人面试预约。
@highlights : 校验待办类别权限，按北京时间返回仓储分页查询的结果。
@problem : 面试时间按数据库约定的北京时间读取。
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from models.user.model import UserModel
from repositories.dashboard.repository import DashboardRepo, TodoKind

_BEIJING = timezone(timedelta(hours=8))


class TodoItem(BaseModel):
    """展示待办对象、所属岗位部门及处理阶段，时间为面试预约或最近更新时间。"""

    id: str
    title: str
    position: str
    department: str
    task: str
    time: datetime


class TodoPage(BaseModel):
    """表示当前身份和分类下的一页待办及总数。"""

    items: list[TodoItem]
    total: int


async def list_todos(
    session: AsyncSession, user: UserModel, kind: TodoKind, page: int, size: int
) -> TodoPage:
    """按分类和当前账号分页，返回权限范围内的精简记录；HR 分类由服务端鉴权。"""
    if kind in ("positions", "candidates") and not (user.is_superuser or user.is_hr):
        raise HTTPException(403, "仅 HR 和管理员可以查看招聘待办")
    rows, total = await DashboardRepo(session).list_todos(
        user, kind, page, size, datetime.now(_BEIJING).replace(tzinfo=None)
    )
    return TodoPage(
        total=total,
        items=[TodoItem(**{**row, "time": row["time"].replace(tzinfo=_BEIJING)}) for row in rows],
    )
