"""
@Time : 2026/11/17 11:00
@Author : yuxin
@module : 查询与保存简历、投递和评分数据。
@description : 查询与保存简历、投递和评分数据。
@highlights : 仓储借用业务事务的会话，返回数据库查询结果，不管理资源生命周期。
@problem : 调用方负责事务提交或回滚。
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import ColumnElement, Row, and_, case, func, or_, select, true, update
from sqlalchemy.orm import joinedload, selectinload

from models.candidate.model import (
    CandidateModel,
    CandidateScoreModel,
    CandidateStatusEnum,
    ResumeModel,
)
from models.interview.model import InterviewModel, InterviewSchedulingStatusEnum
from models.organization.position import PositionModel
from models.user.model import UserModel
from repositories import BaseRepo
from repositories.candidate.score_task import CandidateScoreTaskRepo
from settings import settings


def candidate_scope(user: UserModel) -> ColumnElement[bool]:
    """返回当前用户可见候选人的 SQL 条件，供分页、详情、附件和统计复用。"""
    if user.is_superuser:
        return true()
    # 手工安排的旧记录没有面试安排处理状态；明确失败的排期不授予面试官访问权。
    conditions = [
        CandidateModel.interviews.has(
            and_(
                InterviewModel.interviewer_id == user.id,
                InterviewModel.scheduling_status.is_distinct_from(
                    InterviewSchedulingStatusEnum.CALENDAR_FAILED
                ),
            )
        )
    ]
    if user.is_hr:
        department_ids = [department.id for department in user.managed_departments]
        conditions.append(
            CandidateModel.position.has(PositionModel.department_id.in_(department_ids))
        )
    if user.is_hiring_manager:
        conditions.append(
            CandidateModel.position.has(PositionModel.department_id == user.department_id)
        )
    return or_(*conditions)


class ResumeRepo(BaseRepo):
    """保存简历元数据并按当前员工权限查询附件。"""

    async def get_visible(
        self,
        user: UserModel,
        *,
        resume_id: str | None = None,
        file_path: str | None = None,
    ) -> ResumeModel | None:
        """按 ID 或文件名取简历。已投递的简历跟随候选人权限，草稿仅上传人和管理员可见。"""
        if (resume_id is None) == (file_path is None):
            raise ValueError("请提供一个简历标识")
        key = (
            ResumeModel.id == resume_id
            if resume_id is not None
            else ResumeModel.file_path == file_path
        )
        stmt = select(ResumeModel).where(key)
        if not user.is_superuser:
            stmt = stmt.where(
                or_(
                    and_(~ResumeModel.candidate.has(), ResumeModel.uploader_id == user.id),
                    ResumeModel.candidate.has(candidate_scope(user)),
                )
            )
        return await self.session.scalar(stmt)

    async def create_resume(self, file_path: str, uploader_id: str | None) -> ResumeModel:
        """保存附件存储路径和上传人，返回待提交的简历记录。"""
        return await self.save(ResumeModel(file_path=file_path, uploader_id=uploader_id))

    async def get_by_id(self, resume_id: str) -> ResumeModel | None:
        """按主键返回记录；不存在时返回 None。"""
        stmt = select(ResumeModel).where(ResumeModel.id == resume_id)
        resume = await self.session.scalar(stmt)
        return resume


class CandidateRepo(BaseRepo):
    """读写投递资料，统一候选人的查询范围和分页条件。"""

    async def create_candidate(self, candidate_dict: dict[str, object]) -> CandidateModel:
        """创建并刷新投递及待评分状态，返回实体；事务由调用方提交。"""
        candidate = CandidateModel(**candidate_dict)
        self.session.add(candidate)
        await self.session.flush([candidate])
        timeout = settings.CANDIDATE_TASK_TIMEOUT
        if candidate.creator_id is None:
            timeout += settings.RESUME_PARSE_TIMEOUT
        deadline = (datetime.now(UTC) + timedelta(seconds=timeout)).replace(tzinfo=None)
        await CandidateScoreTaskRepo(self.session).create(
            candidate.id, candidate.resume_id, deadline
        )
        return candidate

    async def lock_status(
        self, candidate_id: str, *, screened_only: bool = False
    ) -> CandidateStatusEnum | None:
        """锁定投递并读取当前招聘阶段。

        Args:
            candidate_id: 投递 ID。
            screened_only: 是否仅查询已经人工初筛的投递。

        Returns:
            匹配投递的阶段，无匹配时为 None。
        """
        stmt = select(CandidateModel.status).where(CandidateModel.id == candidate_id)
        if screened_only:
            stmt = stmt.where(CandidateModel.screened_by_id.is_not(None))
        return await self.session.scalar(stmt.with_for_update())

    async def advance_to_interview(self, candidate_id: str) -> bool:
        """将仍处于初筛通过阶段的投递更新为待面试。

        Args:
            candidate_id: 已成功创建面试日程的投递 ID。

        Returns:
            成功推进时为 True。
        """
        stmt = (
            update(CandidateModel)
            .where(
                CandidateModel.id == candidate_id,
                CandidateModel.status == CandidateStatusEnum.SCREENING_PASSED,
            )
            .values(status=CandidateStatusEnum.WAITING_FOR_INTERVIEW)
            .returning(CandidateModel.id)
        )
        return await self.session.scalar(stmt) is not None

    async def update_candidate_status(self, candidate_id: str, status: CandidateStatusEnum) -> None:
        """更新候选人状态"""
        stmt = update(CandidateModel).where(CandidateModel.id == candidate_id).values(status=status)
        await self.session.execute(stmt)

    async def get_submission_fingerprint(self, candidate_id: str) -> str | None:
        """读取投递初次提交时的表单指纹。

        Args:
            candidate_id: 投递 ID。

        Returns:
            已保存的指纹，没有记录或指纹时为 None。
        """
        return await self.session.scalar(
            select(CandidateModel.submission_fingerprint).where(CandidateModel.id == candidate_id)
        )

    async def has_submission(self, candidate_id: str, position_id: str) -> bool:
        """判断指定岗位是否已接收本次投递。

        Args:
            candidate_id: 投递 ID。
            position_id: 岗位 ID。

        Returns:
            投递与岗位匹配时为 True。
        """
        stmt = select(CandidateModel.id).where(
            CandidateModel.id == candidate_id, CandidateModel.position_id == position_id
        )
        return await self.session.scalar(stmt) is not None

    async def get_by_id(self, candidate_id: str) -> CandidateModel | None:
        """按主键返回记录；不存在时返回 None。"""
        stmt = (
            select(CandidateModel)
            .where(CandidateModel.id == candidate_id)
            .options(
                selectinload(CandidateModel.creator),
                selectinload(CandidateModel.position),
                selectinload(CandidateModel.resume).joinedload(ResumeModel.uploader),
            )
        )
        candidate = await self.session.scalar(stmt)
        return candidate

    async def get_visible_by_id(
        self,
        user: UserModel,
        candidate_id: str,
        *,
        for_update: bool = False,
    ) -> CandidateModel | None:
        """在当前用户的权限内查候选人；写状态时在事务内锁定候选人行。"""
        stmt = select(CandidateModel).where(
            CandidateModel.id == candidate_id, candidate_scope(user)
        )
        if for_update:
            stmt = stmt.with_for_update(of=CandidateModel).execution_options(populate_existing=True)
        return await self.session.scalar(stmt)

    async def get_visible_for_action(
        self, user: UserModel, candidate_id: str
    ) -> CandidateModel | None:
        """按授权范围读取候选人并预加载生成操作快照所需的关联数据。

        权限条件和完整数据加载放在同一条查询中，避免先查询可见性、再按主键
        查询完整记录造成重复数据库访问，也避免第二次查询绕过候选人授权条件。
        """
        stmt = (
            select(CandidateModel)
            .where(CandidateModel.id == candidate_id, candidate_scope(user))
            .options(
                selectinload(CandidateModel.creator),
                selectinload(CandidateModel.position),
                selectinload(CandidateModel.resume).joinedload(ResumeModel.uploader),
            )
        )
        return await self.session.scalar(stmt)

    async def get_visible_interviewer_id(self, user: UserModel, candidate_id: str) -> str | None:
        """查授权范围内投递的实际或默认面试官，供排期在锁定投递之前锁定其日程。"""
        assigned = case(
            (
                InterviewModel.scheduling_status == InterviewSchedulingStatusEnum.CALENDAR_FAILED,
                None,
            ),
            else_=InterviewModel.interviewer_id,
        )
        # 旧预约继续归属实际面试官；新排期只能使用仍然可以登录的默认面试官。
        eligible_default = case(
            (
                PositionModel.interviewer.has(UserModel.can_access_system),
                PositionModel.interviewer_id,
            )
        )
        stmt = (
            select(func.coalesce(assigned, eligible_default))
            .select_from(CandidateModel)
            .join(PositionModel, PositionModel.id == CandidateModel.position_id)
            .outerjoin(InterviewModel, InterviewModel.candidate_id == CandidateModel.id)
            .where(CandidateModel.id == candidate_id, candidate_scope(user))
        )
        return await self.session.scalar(stmt)

    async def get_visible_by_ids(
        self, actor: UserModel, candidate_ids: Sequence[str]
    ) -> list[CandidateModel]:
        """批量查询当前用户有权查看的投递。

        Args:
            actor: 当前用户。
            candidate_ids: 待查询的投递 ID。

        Returns:
            匹配的投递记录。
        """
        stmt = select(CandidateModel).where(
            CandidateModel.id.in_(candidate_ids), candidate_scope(actor)
        )
        return list(await self.session.scalars(stmt))

    async def search_after(
        self,
        actor: UserModel,
        *,
        position_id: str | None,
        status: CandidateStatusEnum | None,
        keyword: str,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[list[CandidateModel], int]:
        """按岗位、阶段和履历关键词查询一页可见投递。

        Args:
            actor: 当前用户。
            position_id: 可选岗位 ID。
            status: 可选投递阶段。
            keyword: 姓名、技能或工作经历关键词，小写匹配。
            after: 上页末行的创建时间和投递 ID。
            limit: 本次最多读取的行数。

        Returns:
            游标后的匹配记录及完整筛选条件下的总数。
        """
        conditions = [candidate_scope(actor)]
        if position_id:
            conditions.append(CandidateModel.position_id == position_id)
        if status:
            conditions.append(CandidateModel.status == status)
        if keyword:
            conditions.append(
                or_(
                    *(
                        func.lower(column).contains(keyword, autoescape=True)
                        for column in (
                            CandidateModel.name,
                            CandidateModel.skills,
                            CandidateModel.work_experience,
                        )
                    )
                )
            )
        page_conditions = list(conditions)
        if after is not None:
            created_at, candidate_id = after
            # 使用创建时间和 ID 组成唯一排序；新投递或上一页末行被删除不会导致偏移重复。
            page_conditions.append(
                or_(
                    CandidateModel.created_at < created_at,
                    and_(
                        CandidateModel.created_at == created_at,
                        CandidateModel.id > candidate_id,
                    ),
                )
            )
        total = await self.session.scalar(select(func.count(CandidateModel.id)).where(*conditions))
        rows = list(
            await self.session.scalars(
                select(CandidateModel)
                .where(*page_conditions)
                .order_by(CandidateModel.created_at.desc(), CandidateModel.id)
                .limit(limit)
            )
        )
        return rows, total or 0

    async def get_candidate_list(
        self,
        current_user: UserModel,
        page: int = 1,
        size: int = 10,
        position_id: str | None = None,
        status: CandidateStatusEnum | None = None,
        candidate_id: str | None = None,
        *,
        keyword: str = "",
    ) -> tuple[Sequence[CandidateModel], int]:
        """返回满足权限和筛选条件的当前页及总数。"""
        conditions = [candidate_scope(current_user)]
        term = keyword.strip()
        if term:
            conditions.append(
                or_(
                    CandidateModel.name.icontains(term, autoescape=True),
                    CandidateModel.email.icontains(term, autoescape=True),
                    CandidateModel.phone_number.contains(term, autoescape=True),
                    CandidateModel.position.has(
                        PositionModel.title.icontains(term, autoescape=True)
                    ),
                )
            )
        if candidate_id:
            conditions.append(CandidateModel.id == candidate_id)
        if position_id:
            conditions.append(CandidateModel.position_id == position_id)
        if status:
            conditions.append(CandidateModel.status == status)
        total = await self.session.scalar(select(func.count(CandidateModel.id)).where(*conditions))
        stmt = (
            select(CandidateModel)
            .where(*conditions)
            .options(joinedload(CandidateModel.resume).joinedload(ResumeModel.uploader))
            .order_by(CandidateModel.created_at.desc(), CandidateModel.id)
            .offset((page - 1) * size)
            .limit(size)
        )
        return (await self.session.scalars(stmt)).all(), total or 0

    async def get_candidate_count(
        self,
        start_time: datetime,
        end_time: datetime,
        current_user: UserModel | None = None,
    ) -> Sequence[Row[tuple[date | str, int]]]:
        """按日期汇总指定时段的可见投递数量，返回日期与数量记录。"""
        # 按日期分组，避免按精确到秒的创建时间逐条统计。
        stmt = (
            select(func.date(CandidateModel.created_at), func.count(CandidateModel.id))
            .where(
                and_(CandidateModel.created_at >= start_time, CandidateModel.created_at <= end_time)
            )
            .group_by(
                func.date(CandidateModel.created_at),
            )
            .order_by(func.date(CandidateModel.created_at))
        )
        if current_user is not None:
            stmt = stmt.where(candidate_scope(current_user))
        return (await self.session.execute(stmt)).all()


class CandidateScoreRepo(BaseRepo):
    """提供候选人评分记录的数据库操作。"""

    async def create_candidate_score(
        self, candidate_id: str, candidate_score_dict: dict[str, object]
    ) -> CandidateScoreModel:
        """保存指定投递的评分字段并返回记录，提交由调用方负责。"""
        candidate_score = CandidateScoreModel(**candidate_score_dict, candidate_id=candidate_id)
        self.session.add(candidate_score)
        return candidate_score

    async def save_current_score(
        self, candidate_id: str, candidate_score_dict: dict[str, object]
    ) -> CandidateScoreModel:
        """更新或创建候选人的当前评分结果。"""
        score = await self.session.scalar(
            select(CandidateScoreModel)
            .where(CandidateScoreModel.candidate_id == candidate_id)
            .with_for_update()
        )
        if score is None:
            return await self.create_candidate_score(candidate_id, candidate_score_dict)
        for field, value in candidate_score_dict.items():
            setattr(score, field, value)
        return score

    async def get_by_candidate_id(self, candidate_id: str) -> CandidateScoreModel | None:
        """返回指定投递关联的记录；不存在时返回 None。"""
        stmt = select(CandidateScoreModel).where(
            CandidateScoreModel.candidate_id == candidate_id
        )
        return await self.session.scalar(stmt)
