"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 维护员工、部门及账号关联数据。
@highlights : 仓储借用业务事务的会话，返回数据库查询结果，不管理资源生命周期。
@problem : 调用方负责事务提交或回滚。
"""

from collections.abc import Sequence

from sqlalchemy import case, delete, exists, func, or_, select
from sqlalchemy.orm import selectinload

from models.assistant.model import AssistantConversation
from models.candidate.model import CandidateModel, ResumeModel
from models.interview.model import InterviewModel, InterviewProposal
from models.organization.position import PositionModel
from models.user.model import (
    DepartmentModel,
    DingdingUserModel,
    UserModel,
    hr_managed_departments,
)
from repositories import BaseRepo


class UserRepo(BaseRepo):
    """维护员工资料、部门权限和钉钉关联的持久化数据。"""

    async def create_user(self, user_data: dict[str, object]) -> UserModel:
        """将员工字段写入当前会话，返回新账号；提交由调用方负责。"""
        return await self.save(UserModel(**user_data))

    async def get_by_id(
        self, user_id: str, *, for_update: bool = False, for_share: bool = False
    ) -> UserModel | None:
        """查询员工及管辖部门，变更权限时可锁定员工行以串行化修改。"""
        stmt = (
            select(UserModel)
            .where(UserModel.id == user_id)
            .options(selectinload(UserModel.managed_departments))
        )
        if for_update or for_share:
            # 鉴权可能已加载过该账号；锁定后必须刷新字段，避免并发改密仍校验旧哈希。
            stmt = stmt.with_for_update(
                read=for_share and not for_update, of=UserModel
            ).execution_options(populate_existing=True)
        user = await self.session.scalar(stmt)
        return user

    async def lock_eligible_interviewer(self, department_id: str, interviewer_id: str) -> bool:
        """锁定本部门可登录且已绑定钉钉的面试官。

        Args:
            department_id: 职位所属部门 ID。
            interviewer_id: 员工 ID。

        Returns:
            找到符合条件的员工时为 True。
        """
        stmt = (
            select(UserModel.id)
            .where(
                UserModel.id == interviewer_id,
                UserModel.department_id == department_id,
                UserModel.can_access_system,
                UserModel.dingding_user.has(),
            )
            .with_for_update(read=True, of=UserModel)
        )
        return await self.session.scalar(stmt) is not None

    async def list_interviewers(
        self, department_id: str, query: str, page: int, size: int
    ) -> tuple[list[UserModel], int]:
        """按姓名分页查询指定部门可选的面试官。

        Args:
            department_id: 已授权的部门 ID。
            query: 姓名关键词。
            page: 从 1 开始的页码。
            size: 每页人数。

        Returns:
            按姓名排序的员工及匹配总数。
        """
        conditions = [
            UserModel.department_id == department_id,
            UserModel.can_access_system,
            UserModel.dingding_user.has(),
        ]
        if query:
            conditions.append(UserModel.realname.contains(query, autoescape=True))
        total = await self.session.scalar(select(func.count(UserModel.id)).where(*conditions))
        members = await self.session.scalars(
            select(UserModel)
            .where(*conditions)
            .order_by(UserModel.realname, UserModel.id)
            .limit(size)
            .offset((page - 1) * size)
        )
        return list(members), total or 0

    async def lock_users(self, user_ids: Sequence[str]) -> dict[str, UserModel]:
        """按 ID 顺序锁定员工并刷新事务中的身份信息。

        Args:
            user_ids: 参与同一次资料变更的员工 ID。

        Returns:
            以员工 ID 为键的现有账号。
        """
        rows = await self.session.scalars(
            select(UserModel)
            .where(UserModel.id.in_(user_ids))
            .order_by(UserModel.id)
            .with_for_update(of=UserModel)
            .execution_options(populate_existing=True)
        )
        return {row.id: row for row in rows}

    async def has_references(self, user_id: str) -> bool:
        """检查账号是否仍与招聘历史、授权或钉钉身份关联。

        Args:
            user_id: 员工 ID。

        Returns:
            存在任何关联时为 True。
        """
        return bool(
            await self.session.scalar(
                select(
                    or_(
                        exists().where(PositionModel.creator_id == user_id),
                        exists().where(PositionModel.interviewer_id == user_id),
                        exists().where(PositionModel.publisher_id == user_id),
                        exists().where(CandidateModel.creator_id == user_id),
                        exists().where(CandidateModel.screened_by_id == user_id),
                        exists().where(ResumeModel.uploader_id == user_id),
                        exists().where(InterviewModel.interviewer_id == user_id),
                        exists().where(InterviewProposal.interviewer_id == user_id),
                        exists().where(DingdingUserModel.user_id == user_id),
                        exists().where(hr_managed_departments.c.user_id == user_id),
                        exists().where(AssistantConversation.owner_id == user_id),
                    )
                )
            )
        )

    async def delete(self, user_id: str) -> None:
        """删除指定账号，由外键约束保护并发新增的关联。

        Args:
            user_id: 当前事务已核对的员工 ID。
        """
        await self.session.execute(delete(UserModel).where(UserModel.id == user_id))

    async def get_by_email(self, email: str) -> UserModel | None:
        """按邮箱返回员工；不存在时返回 None。"""
        user = await self.session.scalar(select(UserModel).where(UserModel.email == email))
        return user

    async def get_user_page(
        self,
        page: int,
        size: int,
        department_id: str | None = None,
        keyword: str = "",
        *,
        managers_only: bool = False,
    ) -> tuple[Sequence[UserModel], int]:
        """按部门和联系方式查询员工，按最高角色、姓名和 ID 排序后分页，并返回匹配总数。"""
        conditions = []
        if department_id:
            conditions.append(UserModel.department_id == department_id)
        if managers_only:
            conditions.append(UserModel.is_hiring_manager.is_(True))
        if term := keyword.strip():
            conditions.append(
                or_(
                    *(
                        column.icontains(term, autoescape=True)
                        for column in (
                            UserModel.realname,
                            UserModel.username,
                            UserModel.email,
                            UserModel.phone_number,
                        )
                    )
                )
            )
        priority = case(
            (UserModel.is_superuser, 0),
            (UserModel.is_hiring_manager, 1),
            (UserModel.is_hr, 2),
            else_=3,
        )
        total = await self.session.scalar(select(func.count(UserModel.id)).where(*conditions))
        statement = (
            select(UserModel)
            .where(*conditions)
            .order_by(priority, UserModel.realname, UserModel.id)
            .limit(size)
            .offset((page - 1) * size)
        )
        return (await self.session.scalars(statement)).all(), total or 0

    async def get_hr_list(self) -> Sequence[UserModel]:
        """返回已授予 HR 身份的员工及其管辖部门。"""
        stmt = (
            select(UserModel)
            .where(UserModel.is_hr.is_(True))
            .options(selectinload(UserModel.managed_departments))
        )
        hrs = await self.session.scalars(stmt)
        return hrs.all()

    async def set_dingding_user(
        self, user_id: str, dingding_user_data: dict[str, object]
    ) -> DingdingUserModel:
        """创建或更新指定员工的钉钉关联；员工不存在时抛出 ValueError。"""
        stmt = (
            select(UserModel)
            .where(UserModel.id == user_id)
            .options(selectinload(UserModel.dingding_user))
        )
        user: UserModel = await self.session.scalar(stmt)
        if not user:
            raise ValueError("设置钉钉的用户不存在")

        if user.dingding_user:
            for key, value in dingding_user_data.items():
                setattr(user.dingding_user, key, value)
            dingding_user = user.dingding_user
        else:
            dingding_user = DingdingUserModel(**dingding_user_data, user_id=user_id)
            self.session.add(dingding_user)
        return dingding_user

    async def get_dingding_user(self, user_id: str) -> DingdingUserModel | None:
        """返回指定员工的钉钉关联；未绑定时返回 None。"""
        stmt = select(DingdingUserModel).where(DingdingUserModel.user_id == user_id)
        dingding_user = await self.session.scalar(stmt)
        return dingding_user

    # 给hr分配管理部门
    async def assign_department(self, hr_id: str, department_ids: list[str]) -> None:
        """更新指定 HR 的管辖部门；账号或部门无效时抛出 ValueError。"""
        hr = await self.get_by_id(hr_id, for_update=True)
        if not hr or not hr.is_hr:
            raise ValueError("hr用户不存在！")
        hr.managed_departments = await DepartmentRepo(self.session).get_by_ids(department_ids)


class DepartmentRepo(BaseRepo):
    """读取和创建部门，并校验授权使用的部门标识。"""

    async def get_personnel(self) -> DepartmentModel | None:
        """读取被标记的人事部，更名后仍返回同一条记录。"""
        return await self.session.scalar(
            select(DepartmentModel).where(DepartmentModel.is_personnel.is_(True))
        )

    async def get_by_ids(self, department_ids: list[str]) -> list[DepartmentModel]:
        """批量读取所选部门，只要有无效 ID 就拒绝整次授权。"""
        stmt = (
            select(DepartmentModel)
            .where(DepartmentModel.id.in_(department_ids))
            .with_for_update(read=True, key_share=True)
        )
        departments = list((await self.session.scalars(stmt)).all())
        if len(departments) != len(set(department_ids)):
            raise ValueError("包含不存在的部门")
        return departments

    async def create_department(self, department_data: dict[str, object]) -> DepartmentModel:
        """将部门字段加入当前会话并返回新部门，提交由调用方负责。"""
        department = DepartmentModel(**department_data)
        self.session.add(department)
        return department

    async def get_by_id(
        self, department_id: str, *, for_update: bool = False, for_share: bool = False
    ) -> DepartmentModel | None:
        """查询部门，可在资料变更或新建职位时锁定部门。

        Args:
            department_id: 部门 ID。
            for_update: 是否独占锁定部门。
            for_share: 是否共享锁定部门。

        Returns:
            对应的部门，不存在时为 None。
        """
        stmt = select(DepartmentModel).where(DepartmentModel.id == department_id)
        if for_update or for_share:
            stmt = stmt.with_for_update(read=for_share and not for_update)
        return await self.session.scalar(stmt)

    async def get_by_name(self, name: str) -> DepartmentModel | None:
        """按名称返回部门；不存在时返回 None。"""
        department = await self.session.scalar(
            select(DepartmentModel).where(DepartmentModel.name == name)
        )
        return department

    async def get_department_list(self) -> Sequence[DepartmentModel]:
        """返回当前数据库中的部门列表，空库返回空列表。"""
        departments = await self.session.scalars(select(DepartmentModel))
        return departments.all()

    async def list_page(self, page: int, size: int) -> tuple[list[DepartmentModel], int]:
        """查询按名称和 ID 排序的部门目录。

        Args:
            page: 从 1 开始的页码。
            size: 每页数量。

        Returns:
            当前页部门及总数。
        """
        total = await self.session.scalar(select(func.count(DepartmentModel.id)))
        rows = await self.session.scalars(
            select(DepartmentModel)
            .order_by(DepartmentModel.name, DepartmentModel.id)
            .offset((page - 1) * size)
            .limit(size)
        )
        return list(rows), total or 0

    async def has_references(self, department_id: str) -> bool:
        """判断部门是否已关联员工、岗位或 HR 管辖范围。

        Args:
            department_id: 已锁定的部门 ID。

        Returns:
            存在任一关联时为 True。
        """
        return bool(
            await self.session.scalar(
                select(
                    or_(
                        exists().where(UserModel.department_id == department_id),
                        exists().where(PositionModel.department_id == department_id),
                        exists().where(hr_managed_departments.c.department_id == department_id),
                    )
                )
            )
        )

    async def delete(self, department_id: str) -> None:
        """删除无业务关联的指定部门。

        Args:
            department_id: 已核对关联的部门 ID。
        """
        await self.session.execute(
            delete(DepartmentModel).where(DepartmentModel.id == department_id)
        )
