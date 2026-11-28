"""
@Time : 2026/11/14 22:15
@Author : yuxin
@description : 提供招聘工作台的待办和统计接口。
@highlights : 按当前账号的候选人范围查询数据，复用分页和权限规则。
@problem : 无。
"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user
from models import AsyncSession
from models.user.model import UserModel
from repositories.candidate.repository import CandidateRepo
from services.dashboard.service import TodoKind, TodoPage, list_todos

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/todos", summary="获取当前账号的招聘待办", response_model=TodoPage)
async def todos(
    kind: TodoKind,
    page: int = Query(1, ge=1),
    size: int = Query(15, ge=1, le=100),
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_current_user),
) -> TodoPage:
    """按职位、投递或本人面试返回分页待办，当前身份取自已登录账号。"""
    async with session.begin():
        return await list_todos(session, current_user, kind, page, size)


@router.get("/candidate/7d", summary="获取最近7天系统中新增候选人的数量")
async def get_candidate_count_last_7_days(
    session: AsyncSession = Depends(get_session_instance),
    current_user: UserModel = Depends(get_current_user),
):
    async with session.begin():
        candidate_repo = CandidateRepo(session)
        # 数据库时间字段按无时区北京时间保存，不能依赖服务器本地时区。
        now = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        start_time = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        rows = await candidate_repo.get_candidate_count(
            start_time=start_time,
            end_time=now,
            current_user=current_user,
        )
        day_counts = {day: count for day, count in rows}
        result = []
        for x in range(7):
            day_x = (start_time + timedelta(days=x)).date()
            result.append(
                {
                    "day": day_x.isoformat(),
                    "count": day_counts.get(day_x, 0),
                }
            )
        return result
