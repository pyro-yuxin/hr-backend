"""
@Time : 2026/11/10 17:00
@Author : yuxin
@description : 按用人负责人和 HR 的职责维护招聘需求、人员安排及发布状态。
@highlights : 负责人提交需求并指定面试官，HR 独立发布；短事务批量校验员工和部门权限。
@problem : 默认面试官须为岗位所属部门可登录的在职员工。
"""

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.organization.position import PositionModel, PositionPublicationStatusEnum
from models.user.model import UserModel, UserStatus
from repositories.organization.position import PositionRepo
from repositories.user.repository import DepartmentRepo, UserRepo
from schemas.organization.position_schema import (
    PositionCreateSchema,
    PositionStaffingSchema,
    PositionUpdateSchema,
)


class PositionService:
    """负责招聘岗位的创建、编辑、发布、人员安排和开放状态维护。"""

    @staticmethod
    def can_manage(user: UserModel, department_id: str) -> bool:
        """判断员工是否可以发布和维护指定部门的职位。"""
        return user.is_superuser or (
            user.is_hr and any(d.id == department_id for d in user.managed_departments)
        )

    @staticmethod
    def can_submit(user: UserModel, department_id: str) -> bool:
        """用人负责人可提交本部门需求，管理员可代录。"""
        return user.is_superuser or (user.is_hiring_manager and user.department_id == department_id)

    @classmethod
    def can_assign(cls, user: UserModel, position: PositionModel) -> bool:
        """判断员工是否可以为本部门职位安排面试官。"""
        return cls.can_submit(user, position.department_id)

    @classmethod
    def can_edit(cls, user: UserModel, position: PositionModel) -> bool:
        """判断员工是否可以编辑指定职位。"""
        return cls.can_manage(user, position.department_id) or (
            cls.can_submit(user, position.department_id)
            and position.publication_status == PositionPublicationStatusEnum.DRAFT
        )

    @staticmethod
    async def _current_actor(session: AsyncSession, user_id: str) -> UserModel:
        """在写事务内重新读取并共享锁定操作者，避免调部门或撤权期间按旧身份保存。"""
        user = await UserRepo(session).get_by_id(user_id, for_share=True)
        if user is None or user.status != UserStatus.ACTIVE:
            raise HTTPException(403, "账号已停用或不存在")
        return user

    @staticmethod
    async def _validate_interviewer(
        session: AsyncSession, department_id: str, interviewer_id: str | None
    ) -> None:
        """校验并锁定指定面试官，返回可用于排期的员工信息。"""
        if not interviewer_id:
            raise HTTPException(400, "请先为职位指定面试官")
        if not await UserRepo(session).lock_eligible_interviewer(department_id, interviewer_id):
            raise HTTPException(
                400,
                "请选择本部门已开通账号、已绑定钉钉的在职员工；员工可在「个人设置 → 安全」绑定钉钉",
            )

    @staticmethod
    async def _locked_position(session: AsyncSession, position_id: str) -> PositionModel:
        """锁定职位，未知 ID 抛出 404，调用方继续校验对应操作权限。"""
        position = await PositionRepo(session).get_by_id(position_id, for_update=True)
        if not position:
            raise HTTPException(404, "职位不存在")
        return position

    @classmethod
    async def create(
        cls, session: AsyncSession, user: UserModel, data: PositionCreateSchema
    ) -> PositionModel:
        """提交关闭投递的待发布需求；HR 资格本身不授予提交需求的权限。"""
        async with session.begin():
            # step1 : 重新锁定当前操作者和部门，确认提交权限仍然有效。
            user = await cls._current_actor(session, user.id)
            department_id = data.department_id or user.department_id
            if not department_id or not cls.can_submit(user, department_id):
                raise HTTPException(403, "仅用人部门负责人可提交本部门招聘需求")
            department = await DepartmentRepo(session).get_by_id(department_id, for_share=True)
            if not department:
                raise HTTPException(404, "部门不存在")
            # step2 : 共享锁定面试官，确保岗位保存时人员状态没有被并发修改。
            await cls._validate_interviewer(session, department_id, data.interviewer_id)
            # step3 : 保存关闭投递的待发布岗位，交由 HR 后续确认发布。
            position = PositionModel(
                **data.model_dump(exclude={"department_id"}),
                department_id=department_id,
                creator_id=user.id,
                is_open=False,
                publication_status=PositionPublicationStatusEnum.DRAFT,
            )
            repo = PositionRepo(session)
            await repo.save(position)
            return await repo.get_by_id(position.id)

    @classmethod
    async def update(
        cls,
        session: AsyncSession,
        user: UserModel,
        position_id: str,
        data: PositionUpdateSchema,
    ) -> PositionModel:
        """维护授权招聘条件，需求编辑不能绕过 HR 发布，也不替换人员安排。"""
        async with session.begin():
            # step1 : 锁定岗位并重新核对操作者的维护权限。
            position = await cls._locked_position(session, position_id)
            user = await cls._current_actor(session, user.id)
            if not cls.can_edit(user, position):
                raise HTTPException(404, "职位不存在或无权维护")
            if (
                data.is_open
                and position.publication_status != PositionPublicationStatusEnum.PUBLISHED
            ):
                raise HTTPException(409, "需求尚未发布，请由 HR 确认发布")
            if data.is_open:
                # step2 : 只有已发布岗位才能开放投递，开放前复核面试官有效性。
                await cls._validate_interviewer(
                    session, position.department_id, position.interviewer_id
                )
            # step3 : 在同一事务内更新招聘资料和开放状态，保留锁内读到的最新数据。
            if data.is_open is not None:
                position.is_open = data.is_open
            for name, value in data.model_dump(exclude={"is_open"}).items():
                setattr(position, name, value)
            return position

    @classmethod
    async def publish(
        cls, session: AsyncSession, user: UserModel, position_id: str
    ) -> PositionModel:
        """发布已核对人员的招聘需求。"""
        async with session.begin():
            # step1 : 锁定岗位并确认操作者属于该岗位所属部门的 HR 管辖范围。
            position = await cls._locked_position(session, position_id)
            user = await cls._current_actor(session, user.id)
            if not cls.can_manage(user, position.department_id):
                raise HTTPException(403, "仅管辖该部门的 HR 或管理员可发布职位")
            if position.publication_status == PositionPublicationStatusEnum.PUBLISHED:
                return position
            # step2 : 发布前强制校验面试官，防止公开岗位没有可用面试负责人。
            await cls._validate_interviewer(
                session, position.department_id, position.interviewer_id
            )
            # step3 : 写入发布人并打开投递入口，重复发布不会覆盖首次发布人。
            position.publication_status = PositionPublicationStatusEnum.PUBLISHED
            position.publisher_id = position.publisher_id or user.id
            position.is_open = True
            return await PositionRepo(session).refresh_position(position.id)

    @classmethod
    async def assign_staffing(
        cls,
        session: AsyncSession,
        user: UserModel,
        position_id: str,
        data: PositionStaffingSchema,
    ) -> PositionModel:
        """按当前部门授权调整默认面试官，已安排的面试使用原实际分配。"""
        async with session.begin():
            # step1 : 锁定岗位并确认当前用户具备人员安排权限。
            position = await cls._locked_position(session, position_id)
            user = await cls._current_actor(session, user.id)
            if not cls.can_assign(user, position):
                raise HTTPException(403, "仅该部门当前负责人或管理员可指定面试官")
            # step2 : 校验新面试官属于岗位部门且仍可登录，再保存默认安排。
            await cls._validate_interviewer(session, position.department_id, data.interviewer_id)
            position.interviewer_id = data.interviewer_id
            return await PositionRepo(session).refresh_position(position.id)

    @classmethod
    async def update_status(
        cls,
        session: AsyncSession,
        user: UserModel,
        position_id: str,
        is_open: bool,
    ) -> PositionModel:
        """切换已发布职位的开放或关闭状态。"""
        async with session.begin():
            # step1 : 锁定岗位并确认 HR 管辖权限。
            position = await cls._locked_position(session, position_id)
            user = await cls._current_actor(session, user.id)
            if not cls.can_manage(user, position.department_id):
                raise HTTPException(404, "职位不存在或无权管理")
            if is_open:
                # step2 : 重新开放前必须确认岗位已发布且面试官仍然有效。
                if position.publication_status != PositionPublicationStatusEnum.PUBLISHED:
                    raise HTTPException(409, "请先由 HR 发布该招聘需求")
                await cls._validate_interviewer(
                    session, position.department_id, position.interviewer_id
                )
            # step3 : 只更新投递入口开关，不改动岗位发布历史。
            position.is_open = is_open
            return position

    @classmethod
    async def delete(cls, session: AsyncSession, user: UserModel, position_id: str) -> None:
        """删除无投递且当前员工有维护权限的职位。"""
        try:
            async with session.begin():
                # step1 : 锁定岗位并确认操作者可以删除该岗位。
                position = await cls._locked_position(session, position_id)
                user = await cls._current_actor(session, user.id)
                if not cls.can_edit(user, position):
                    raise HTTPException(404, "职位不存在或无权管理")
                repo = PositionRepo(session)
                if await repo.has_applications(position.id):
                    raise HTTPException(409, "该职位已有候选人投递，请关闭招聘以保留历史")
                # step2 : 没有关联投递时删除岗位，数据库完整性错误统一转为业务冲突。
                await repo.delete_position(position_id)
        except IntegrityError as exc:
            raise HTTPException(409, "职位已有关联记录，请刷新后关闭招聘") from exc
