"""
@Time : 2026/11/06 18:00
@Author : yuxin
@module : 管理员工资料、初始密码、负责人账号及 HR 授权的写入规则。
@description : 管理员工资料、初始密码、负责人账号及 HR 授权的写入规则。
@highlights : 白名单更新、唯一约束兜底、密码行锁校验和历史引用保护，不改变现有表结构。
@problem : 修改密码后所有已签发会话失效；已有业务记录的账号应停用而非删除。
"""

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from models.user.model import (
    DepartmentModel,
    UserModel,
    UserStatus,
    password_hasher,
)
from repositories import is_unique_conflict
from repositories.user.repository import DepartmentRepo, UserRepo
from schemas.user.user_schema import (
    AssignDepartmentSchema,
    EmployeeEntrySchema,
    GrantHrSchema,
    InitialPasswordSchema,
    ManagerAccountUpdateSchema,
    UserAdminUpdateSchema,
    UserPasswordUpdateSchema,
    UserProfileUpdateSchema,
    UserStatusUpdateSchema,
)


class UserAccountService:
    """负责员工资料、密码、角色、部门和账号状态的维护。"""

    @staticmethod
    async def update_profile(
        session: AsyncSession,
        user_id: str,
        data: UserProfileUpdateSchema | UserAdminUpdateSchema,
        *,
        actor_id: str | None = None,
    ) -> UserModel:
        """按白名单更新指定员工，返回新资料；不存在、无效部门或唯一冲突时抛出业务错误。"""
        changes = data.model_dump(exclude_unset=True)
        try:
            async with session.begin():
                if isinstance(data, UserAdminUpdateSchema):
                    # 按固定顺序锁定操作者和目标，调岗或撤权后不能用旧身份提交。
                    users = await UserRepo(session).lock_users(
                        [user_id, actor_id] if actor_id else [user_id]
                    )
                    actor, user = users.get(actor_id), users.get(user_id)
                    if not actor or not actor.can_manage_employee_profiles:
                        raise HTTPException(403, "无权维护员工资料")
                    if user and not actor.is_superuser and user.is_superuser:
                        raise HTTPException(403, "仅超级管理员可维护管理员账号")
                    if user and not actor.can_assign_department_heads:
                        role_changes = (
                            changes.get("is_hiring_manager", user.is_hiring_manager)
                            != user.is_hiring_manager
                        )
                        moves_head = (
                            user.is_hiring_manager
                            and changes.get("department_id", user.department_id)
                            != user.department_id
                        )
                        if role_changes or moves_head:
                            raise HTTPException(
                                403,
                                "任免部门负责人或调整其所属部门需要人事部负责人或超级管理员权限",
                            )
                else:
                    user = await UserRepo(session).get_by_id(user_id, for_update=True)
                if user is None:
                    raise HTTPException(404, "员工不存在")
                if "department_id" in changes:
                    departments = await DepartmentRepo(session).get_by_ids(
                        [changes.pop("department_id")]
                    )
                    # 同步赋值已加载的关联对象，响应立即显示新部门，避免会话内关系缓存过期。
                    user.department = departments[0]
                for name, value in changes.items():
                    setattr(user, name, value)
                # 关系赋值后的外键在 flush 时同步；校验本次更新后的部门对象。
                if user.is_hiring_manager and (
                    user.department is None or user.status != UserStatus.ACTIVE
                ):
                    raise HTTPException(400, "用人负责人必须是已分配所属部门的在职员工")
            return user
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except IntegrityError as exc:
            if is_unique_conflict(exc):
                raise HTTPException(409, "用户名或手机号已被其他账号使用") from exc
            raise

    @staticmethod
    async def change_password(
        session: AsyncSession, user_id: str, data: UserPasswordUpdateSchema
    ) -> None:
        """锁定账号后校验旧密码并写入新哈希；密码错误返回 400，停用账号返回 403。"""
        async with session.begin():
            user = await UserRepo(session).get_by_id(user_id, for_update=True)
            if user is None:
                raise HTTPException(404, "员工不存在")
            if not user.can_access_system:
                raise HTTPException(403, "该账号没有系统登录权限")
            # Argon2 属于耗时计算，交给 AnyIO 有界线程池；ORM 读写留在请求事件循环。
            if not await run_in_threadpool(user.check_password, data.old_password):
                raise HTTPException(400, "旧密码不正确")
            user._password = await run_in_threadpool(password_hasher.hash, data.new_password)

    @staticmethod
    async def delete_user(session: AsyncSession, user_id: str, actor_id: str) -> None:
        """删除未关联业务的普通账号。"""
        try:
            async with session.begin():
                user = await UserRepo(session).get_by_id(user_id, for_update=True)
                if user is None:
                    raise HTTPException(404, "员工不存在")
                if user.id == actor_id or user.is_superuser or user.is_hr or user.is_hiring_manager:
                    raise HTTPException(
                        409,
                        "本人或承担管理员、HR、用人负责人职责的账号不可删除，请先调整职责或停用",
                    )
                repo = UserRepo(session)
                if await repo.has_references(user_id):
                    raise HTTPException(409, "该员工存在业务或授权记录，不能删除；请使用停用或离职")
                await repo.delete(user_id)
        except IntegrityError as exc:
            if (
                getattr(exc.orig, "sqlstate", None) == "23503"
                or getattr(exc.orig, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_FOREIGNKEY"
            ):
                raise HTTPException(409, "该员工已产生业务关联，请刷新后通过停用管理账号") from exc
            raise

    @staticmethod
    async def create_employee_entry(session: AsyncSession, data: EmployeeEntrySchema) -> None:
        """创建员工账号并保存初始密码哈希，重复邮箱或用户名返回 409。"""
        encoded = await run_in_threadpool(password_hasher.hash, data.password)
        try:
            async with session.begin():
                await UserAccountService._departments(session, [data.department_id])
                await UserRepo(session).create_user(
                    {**data.model_dump(exclude={"password"}), "_password": encoded}
                )
        except IntegrityError as exc:
            if is_unique_conflict(exc):
                raise HTTPException(409, "邮箱或用户名已被其他员工使用") from exc
            raise

    @staticmethod
    async def activate_employee(
        session: AsyncSession, user_id: str, data: InitialPasswordSchema
    ) -> None:
        """为在职员工首次设置登录密码。"""
        encoded = await run_in_threadpool(password_hasher.hash, data.password)
        async with session.begin():
            user = await UserRepo(session).get_by_id(user_id, for_update=True)
            if user is None:
                raise HTTPException(404, "员工不存在")
            if user.status != UserStatus.ACTIVE or not user.needs_initial_password:
                raise HTTPException(409, "只能为在职且未设置密码的员工开通账号")
            user._password = encoded

    @staticmethod
    async def update_manager_account(
        session: AsyncSession, user_id: str, data: ManagerAccountUpdateSchema
    ) -> None:
        """更新负责人登录邮箱和可选密码；目标已卸任或邮箱冲突时拒绝写入。"""
        encoded = (
            await run_in_threadpool(password_hasher.hash, data.new_password)
            if data.new_password
            else None
        )
        try:
            async with session.begin():
                # 锁定后重新检查身份，避免卸任与账号重置并发时操作到普通员工。
                user = await UserRepo(session).get_by_id(user_id, for_update=True)
                if not user or not user.is_hiring_manager:
                    raise HTTPException(404, "负责人不存在或已卸任")
                if user.is_superuser:
                    raise HTTPException(403, "超级管理员请在个人设置中修改密码")
                user.email = str(data.email)
                if encoded:
                    user._password = encoded
        except IntegrityError as exc:
            if is_unique_conflict(exc):
                raise HTTPException(409, "登录邮箱已被其他员工使用") from exc
            raise

    @staticmethod
    async def update_status(session: AsyncSession, status_data: UserStatusUpdateSchema) -> None:
        """校验目标账号或部门后，在当前事务中保存变更；无效请求抛出业务错误。"""
        async with session.begin():
            user_repo = UserRepo(session)
            user: UserModel = await user_repo.get_by_id(status_data.user_id)
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="该员工不存在！"
                )
            if user.is_superuser:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="不能修改超级用户的状态！"
                )
            user.status = status_data.status

    @staticmethod
    async def grant_hr(session: AsyncSession, user_id: str, data: GrantHrSchema) -> None:
        """为在职普通员工授予 HR 身份和管辖部门，相同授权可安全重试。"""
        async with session.begin():
            user = await UserRepo(session).get_by_id(user_id, for_update=True)
            if user is None:
                raise HTTPException(404, "员工不存在")
            if user.status != UserStatus.ACTIVE or user.is_superuser:
                raise HTTPException(400, "请选择在职且非超级管理员的员工")
            if user.is_hr:
                if {d.id for d in user.managed_departments} != set(data.managed_department_ids):
                    raise HTTPException(409, "该员工已是 HR，请通过“指派部门”修改管辖范围")
            else:
                if user.needs_initial_password:
                    if not data.initial_password or not data.initial_password.strip():
                        raise HTTPException(400, "请为该员工设置初始登录密码")
                    user._password = await run_in_threadpool(
                        password_hasher.hash, data.initial_password
                    )
                user.managed_departments = await UserAccountService._departments(
                    session, data.managed_department_ids
                )
                user.is_hr = True

    @staticmethod
    async def revoke_hr(session: AsyncSession, user_id: str) -> None:
        """撤销指定员工的 HR 身份与管辖部门，可重复调用；员工不存在或为超级管理员时拒绝。"""
        async with session.begin():
            # 与授予 HR、指派部门锁定同一员工，避免并发操作留下失效的部门授权。
            user = await UserRepo(session).get_by_id(user_id, for_update=True)
            if user is None:
                raise HTTPException(404, "员工不存在")
            if user.is_superuser:
                raise HTTPException(400, "请选择非超级管理员的员工")
            user.is_hr = False
            user.managed_departments.clear()

    @staticmethod
    async def assign_department(session: AsyncSession, assign_data: AssignDepartmentSchema) -> None:
        """校验目标账号或部门后，在当前事务中保存变更；无效请求抛出业务错误。"""
        async with session.begin():
            user_repo = UserRepo(session)
            try:
                await user_repo.assign_department(assign_data.hr_id, assign_data.department_ids)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

    @staticmethod
    async def _departments(session: AsyncSession, ids: list[str]) -> list[DepartmentModel]:
        """批量校验所属部门和管辖部门，有无效部门时中止本次请求。"""
        try:
            return await DepartmentRepo(session).get_by_ids(ids)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
