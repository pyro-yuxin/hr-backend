"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 招聘岗位相关数据库操作实现。
@highlights : 仓储借用业务事务的会话，返回数据库查询结果，不管理资源生命周期。
@problem : 调用方负责事务提交或回滚。
"""

from sqlalchemy import RowMapping, delete, exists, func, select

from models.candidate.model import CandidateModel
from models.organization.position import (
    PositionModel,
    PositionPublicationStatusEnum,
    RecruitmentStatusEnum,
)
from models.user.model import DepartmentModel, UserModel
from repositories import BaseRepo


class PositionRepo(BaseRepo):
    """ 提供招聘岗位的数据库操作。 """

    async def get_position_list(
        self,
        user: UserModel,
        page: int = 1,
        size: int = 10,
        position_id: str | None = None,
        *,
        keyword: str = "",
        department_id: str | None = None,
        recruitment_status: RecruitmentStatusEnum | None = None,
    ) -> tuple[list[PositionModel], int]:
        """按用户可见部门返回指定页职位及同一过滤条件下的总数。"""
        filters = []
        if keyword.strip():
            filters.append(PositionModel.title.icontains(keyword.strip(), autoescape=True))
        if department_id:
            filters.append(PositionModel.department_id == department_id)
        if recruitment_status:
            filters.append(PositionModel.recruitment_status == recruitment_status)
        if position_id:
            filters.append(PositionModel.id == position_id)
        if user.is_hr and not user.is_superuser:
            department_ids = [d.id for d in user.managed_departments]
            if user.is_hiring_manager and user.department_id:
                department_ids.append(user.department_id)
            filters.append(PositionModel.department_id.in_(department_ids))
        elif not user.is_superuser and not user.is_hr:
            filters.append(PositionModel.department_id == user.department_id)
            if not user.is_hiring_manager:
                filters.append(
                    PositionModel.publication_status == PositionPublicationStatusEnum.PUBLISHED
                )
        total = await self.session.scalar(select(func.count(PositionModel.id)).where(*filters))
        stmt = (
            select(PositionModel)
            .where(*filters)
            .order_by(PositionModel.created_at.desc(), PositionModel.id)
            .limit(size)
            .offset((page - 1) * size)
        )
        return list(await self.session.scalars(stmt)), total or 0

    async def is_position_open(self, position_id: str, *, for_share: bool = False) -> bool:
        """判断岗位是否仍在接受公开投递。

        Args:
            position_id: 岗位 ID。
            for_share: 保存投递前是否共享锁定职位，防止并发关闭。

        Returns:
            岗位开放且未过截止日期时为 True。
        """
        stmt = select(PositionModel.id).where(
            PositionModel.id == position_id,
            PositionModel.recruitment_status == RecruitmentStatusEnum.OPEN,
        )
        if for_share:
            stmt = stmt.with_for_update(read=True, of=PositionModel)
        return await self.session.scalar(stmt) is not None

    async def get_public_position(self, position_id: str) -> RowMapping | None:
        """获取开放的岗位招聘信息。

        Args:
            position_id: 岗位 ID。

        Returns:
            公开字段映射，岗位未开放或不存在时为 None。
        """
        p = PositionModel
        stmt = (
            select(
                p.title,
                DepartmentModel.name.label("department"),
                p.description,
                p.requirements,
                p.min_salary,
                p.max_salary,
                p.education,
                p.work_year,
                p.deadline,
                p.recruitment_count,
            )
            .join(DepartmentModel, DepartmentModel.id == p.department_id)
            .where(p.id == position_id, p.recruitment_status == RecruitmentStatusEnum.OPEN)
        )
        return (await self.session.execute(stmt)).mappings().first()

    async def refresh_position(self, position_id: str) -> PositionModel:
        """读取修改后的职位和人员关联，覆盖当前会话中缓存的旧关联。

        Args:
            position_id: 当前事务已保存的职位 ID。

        Returns:
            包含最新关联信息的职位。
        """
        await self.session.flush()
        return await self.session.scalar(
            select(PositionModel)
            .where(PositionModel.id == position_id)
            .execution_options(populate_existing=True)
        )

    async def has_applications(self, position_id: str) -> bool:
        """判断职位是否已有关联投递。

        Args:
            position_id: 职位 ID。

        Returns:
            已存在投递时为 True。
        """
        return bool(
            await self.session.scalar(
                select(exists().where(CandidateModel.position_id == position_id))
            )
        )

    async def delete_position(self, position_id: str) -> None:
        """删除当前事务已确认可以移除的职位。

        Args:
            position_id: 职位 ID。
        """
        await self.session.execute(delete(PositionModel).where(PositionModel.id == position_id))

    async def get_by_id(
        self, position_id: str, *, for_share: bool = False, for_update: bool = False
    ) -> PositionModel | None:
        """按 ID 读取职位，并按当前操作选择使用共享锁还是排他锁。

        Args:
            position_id: 职位 ID。
            for_share: 录入投递时共享锁定职位。
            for_update: 维护职位时独占锁定职位。

        Returns:
            匹配的职位，不存在时为 None。
        """
        stmt = select(PositionModel).where(PositionModel.id == position_id)
        if for_update or for_share:
            stmt = stmt.with_for_update(read=for_share and not for_update, of=PositionModel)
        return await self.session.scalar(stmt)

    async def search_managed(self, actor: UserModel, query: str, limit: int) -> list[PositionModel]:
        """按岗位名称查询管理员或 HR 管辖部门的岗位。

        Args:
            actor: 已通过招聘助手身份校验的用户。
            query: 岗位名称关键词。
            limit: 最大返回数量。

        Returns:
            按岗位 ID 排序的匹配记录。
        """
        conditions = (
            []
            if actor.is_superuser
            else [PositionModel.department_id.in_([d.id for d in actor.managed_departments])]
        )
        if query:
            conditions.append(
                func.lower(PositionModel.title).contains(query.lower(), autoescape=True)
            )

        positions = await self.session.scalars(
            select(PositionModel).where(*conditions).order_by(PositionModel.id).limit(limit)
        )
        return list(positions)
