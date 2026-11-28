"""
@Time : 2026/11/19 17:35
@Author : yuxin
@description : 按员工职责查询招聘待办和面试预约。
@highlights : 复用职位、投递及真实面试状态进行分页投影。
@problem : 调用方负责事务提交或回滚。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from sqlalchemy import RowMapping, Select, and_, case, func, literal, or_, select

from models.candidate.model import CandidateModel as Candidate
from models.candidate.model import CandidateStatusEnum as Stage
from models.interview.model import OPEN_CANCELLATION_STATES, InterviewResultEnum
from models.interview.model import InterviewModel as Interview
from models.interview.model import InterviewSchedulingStatusEnum as SchedulingStatus
from models.organization.position import PositionModel as Position
from models.organization.position import PositionPublicationStatusEnum
from models.user.model import DepartmentModel, UserModel
from repositories import BaseRepo

TodoKind = Literal["positions", "candidates", "interviews"]
_FOLLOW_UP = (
    Stage.APPLICATION,
    Stage.SCREENING_FAILED,
    Stage.SCREENING_PASSED,
    Stage.INTERVIEW_PASSED,
    Stage.INTERVIEW_REJECTED,
    Stage.REFUSED_INTERVIEW,
)
_NOTIFYING = (
    SchedulingStatus.NOTIFY_PENDING,
    SchedulingStatus.NOTIFYING,
    SchedulingStatus.NOTIFY_UNCERTAIN,
)


def _candidate_query() -> Select:
    """选择当前仍需 HR 跟进的投递；正常预约由实际面试官处理。"""
    task = case(
        (Candidate.status == Stage.APPLICATION, "待初筛"),
        (
            and_(
                Candidate.status.in_((Stage.SCREENING_PASSED, Stage.SCREENING_FAILED)),
                Candidate.screened_by_id.is_(None),
            ),
            "待复核初筛",
        ),
        (Interview.scheduling_status == SchedulingStatus.CREATING_CALENDAR, "待核对日程"),
        (Interview.scheduling_status.in_(_NOTIFYING), "待核对面试通知"),
        (Interview.scheduling_status.in_(OPEN_CANCELLATION_STATES), "待取消钉钉日程"),
        (Candidate.status == Stage.WAITING_FOR_INTERVIEW, "待核对面试时间"),
        (Interview.scheduling_status == SchedulingStatus.CALENDAR_FAILED, "待重新排期"),
        (Candidate.status == Stage.SCREENING_PASSED, "待跟进面试邀约"),
        (Candidate.status == Stage.INTERVIEW_PASSED, "待定录用结果"),
        (Candidate.status == Stage.SCREENING_FAILED, "待处理初筛结果"),
        else_="待确认结案",
    )
    return (
        select(
            Candidate.id,
            Candidate.name.label("title"),
            Position.title.label("position"),
            DepartmentModel.name.label("department"),
            task.label("task"),
            Candidate.updated_at.label("time"),
        )
        .select_from(Candidate)
        .join(Position, Position.id == Candidate.position_id)
        .join(DepartmentModel, DepartmentModel.id == Position.department_id)
        .outerjoin(Interview, Interview.candidate_id == Candidate.id)
        .where(
            or_(
                Candidate.status.in_(_FOLLOW_UP),
                Interview.scheduling_status.in_(OPEN_CANCELLATION_STATES),
                and_(
                    Candidate.status == Stage.WAITING_FOR_INTERVIEW,
                    or_(
                        Interview.scheduled_time.is_(None),
                        Interview.scheduling_status.in_(_NOTIFYING),
                    ),
                ),
            )
        )
    )


class DashboardRepo(BaseRepo):
    """按员工的管辖部门或实际面试安排查询待办。"""

    async def list_todos(
        self, user: UserModel, kind: TodoKind, page: int, size: int, now: datetime
    ) -> tuple[Sequence[RowMapping], int]:
        """读取指定类别下一页待办及其总数。

        Args:
            user: 已通过该类别权限校验的员工。
            kind: 待办类别。
            page: 从 1 开始的页码。
            size: 每页数量。
            now: 用于区分即将面试和待反馈的本地时间。

        Returns:
            当前页待办投影及符合条件的总数。
        """
        if kind == "positions":
            query = (
                select(
                    Position.id,
                    Position.title.label("title"),
                    Position.title.label("position"),
                    DepartmentModel.name.label("department"),
                    literal("待发布").label("task"),
                    Position.updated_at.label("time"),
                )
                .join(DepartmentModel, DepartmentModel.id == Position.department_id)
                .where(Position.publication_status == PositionPublicationStatusEnum.DRAFT)
            )
        elif kind == "candidates":
            query = _candidate_query()
        else:
            task = case((Interview.scheduled_time > now, "即将面试"), else_="待反馈")
            query = (
                select(
                    Candidate.id,
                    Candidate.name.label("title"),
                    Position.title.label("position"),
                    DepartmentModel.name.label("department"),
                    task.label("task"),
                    Interview.scheduled_time.label("time"),
                )
                .select_from(Interview)
                .join(Candidate, Candidate.id == Interview.candidate_id)
                .join(Position, Position.id == Candidate.position_id)
                .join(DepartmentModel, DepartmentModel.id == Position.department_id)
                .where(
                    Interview.interviewer_id == user.id,
                    Interview.scheduled_time.is_not(None),
                    Candidate.status == Stage.WAITING_FOR_INTERVIEW,
                    or_(
                        Interview.result.is_(None), Interview.result == InterviewResultEnum.PENDING
                    ),
                    or_(
                        Interview.scheduling_status.is_(None),
                        Interview.scheduling_status.in_((SchedulingStatus.NOTIFIED, *_NOTIFYING)),
                    ),
                )
            )
        if kind in ("candidates", "positions") and not user.is_superuser:
            query = query.where(
                Position.department_id.in_([dep.id for dep in user.managed_departments])
            )
        total = await self.session.scalar(select(func.count()).select_from(query.subquery()))
        page_query = query.order_by("time", "id").offset((page - 1) * size).limit(size)
        rows = await self.session.execute(page_query)
        return rows.mappings().all(), total or 0
