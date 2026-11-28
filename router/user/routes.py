"""
@Time : 2026/11/14 22:15
@Author : yuxin
@module : 提供员工账号、个人资料及组织权限管理接口。
@description : 提供员工账号、个人资料及组织权限管理接口。
@highlights : 由认证依赖确定身份，业务服务落实账号与部门管理规则。
@problem : 无。
"""

from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_cache_instance, get_session_instance
from dependencies.user.auth import (
    get_auth_handler,
    get_current_user,
    get_organization_user,
    get_super_user,
    reserve_recruiting_slot,
)
from models.user.model import DepartmentModel, UserModel
from repositories.user.repository import DepartmentRepo, UserRepo
from router.dingtalk.routes import router as dingtalk_router
from schemas.common.response_schema import ResponseSchema
from schemas.user.user_schema import (
    AssignDepartmentSchema,
    DepartmentListRespSchema,
    EmployeeEntrySchema,
    GrantHrSchema,
    HrListRespSchema,
    InitialPasswordSchema,
    ManagerAccountUpdateSchema,
    UserAdminUpdateSchema,
    UserInviteSchema,
    UserListRespSchema,
    UserLoginRespSchema,
    UserLoginSchema,
    UserPasswordUpdateSchema,
    UserProfileUpdateSchema,
    UserRegisterSchema,
    UserSchema,
    UserStatusUpdateSchema,
)
from services.common.cache import HRCache
from services.user import registration
from services.user.accounts import UserAccountService
from services.user.auth import AuthHandler

router = APIRouter(prefix="/user", tags=["user"])


router.include_router(dingtalk_router)



@router.post("/login", summary="登录", response_model=UserLoginRespSchema)
async def login(
    login_data: UserLoginSchema,
    session: AsyncSession = Depends(get_session_instance),
    auth_handler: AuthHandler = Depends(get_auth_handler),
) -> UserLoginRespSchema:
    """校验登录资料并返回账号与访问令牌。"""
    return await auth_handler.authenticate(session, login_data)


@router.get("/me", summary="获取当前账号资料", response_model=UserSchema)
async def current_profile(user: UserModel = Depends(get_current_user)) -> UserModel:
    """返回当前账号最新资料，前端无需依赖登录时缓存的旧信息。"""
    return user


@router.patch("/me", summary="修改个人资料", response_model=UserSchema)
async def update_current_profile(
    data: UserProfileUpdateSchema,
    user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> UserModel:
    """更新当前账号可以编辑的用户名、真实姓名和手机号。"""
    return await UserAccountService.update_profile(session, user.id, data)


@router.post("/me/password", summary="修改密码并使已有会话失效", response_model=ResponseSchema)
async def change_password(
    data: UserPasswordUpdateSchema,
    user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResponseSchema:
    """校验当前密码后保存新密码，客户端成功后需重新登录。"""
    await UserAccountService.change_password(session, user.id, data)
    return ResponseSchema()


@router.patch("/{user_id}/profile", summary="维护员工资料及所属部门", response_model=UserSchema)
async def update_employee_profile(
    user_id: str,
    data: UserAdminUpdateSchema,
    actor: UserModel = Depends(get_organization_user),
    session: AsyncSession = Depends(get_session_instance),
) -> UserModel:
    """在写事务内复核人事权限，涉及负责人职责时额外校验任免权限。"""
    return await UserAccountService.update_profile(session, user_id, data, actor_id=actor.id)


@router.delete("/{user_id}", summary="删除无业务关联的普通账号", response_model=ResponseSchema)
async def delete_employee(
    user_id: str,
    user: UserModel = Depends(get_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResponseSchema:
    """超级管理员删除无关联普通账号，有历史记录的员工保留并使用停用流程。"""
    await UserAccountService.delete_user(session, user_id, user.id)
    return ResponseSchema()


# 给新员工发送邀请码，用于后面员工注册账号
@router.post(
    "/invite",
    summary="发送员工注册邀请",
    response_model=ResponseSchema,
    dependencies=[Depends(reserve_recruiting_slot)],
)
async def invite(
    invite_data: UserInviteSchema,
    session: AsyncSession = Depends(get_session_instance),
    cache: HRCache = Depends(get_cache_instance),
    _: UserModel = Depends(get_super_user),
) -> ResponseSchema:
    """签发邀请，等待邮件发送结果后返回。"""
    await registration.invite(invite_data, session, cache)
    return ResponseSchema()


# 注册
@router.post("/register", summary="注册")
async def register(
    register_data: UserRegisterSchema,
    session: AsyncSession = Depends(get_session_instance),
    cache: HRCache = Depends(get_cache_instance),
) -> ResponseSchema:
    """凭管理员签发的邀请码创建账号。"""
    await registration.register(register_data, session, cache)
    return ResponseSchema()


@router.post("/employees", summary="登记员工或新建负责人", response_model=ResponseSchema)
async def create_employee_entry(
    data: EmployeeEntrySchema,
    _: UserModel = Depends(get_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResponseSchema:
    """创建员工账号并保存初始密码哈希，重复邮箱或用户名返回 409。"""
    await UserAccountService.create_employee_entry(session, data)
    return ResponseSchema()


@router.post(
    "/employees/{user_id}/activate",
    summary="为历史员工档案设置初始密码",
    response_model=ResponseSchema,
)
async def activate_employee(
    user_id: str,
    data: InitialPasswordSchema,
    _: UserModel = Depends(get_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResponseSchema:
    """为在职员工首次设置登录密码。"""
    await UserAccountService.activate_employee(session, user_id, data)
    return ResponseSchema()


# 获取员工列表
@router.get("/list", summary="获取员工列表", response_model=UserListRespSchema)
async def user_list(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    department_id: str | None = None,
    keyword: str = Query("", max_length=100),
    _: UserModel = Depends(get_organization_user),
    session: AsyncSession = Depends(get_session_instance),
) -> dict[str, Sequence[UserModel] | int]:
    """按部门和关键词分页返回员工名册及匹配总数。"""
    async with session.begin():
        users, total = await UserRepo(session).get_user_page(page, size, department_id, keyword)
    return {"users": users, "total": total}


@router.get("/managers", summary="查询负责人账号", response_model=UserListRespSchema)
async def managers(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    keyword: str = Query("", max_length=100),
    _: UserModel = Depends(get_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> dict[str, Sequence[UserModel] | int]:
    """分页查询负责人列表并按关键词筛选。"""
    async with session.begin():
        users, total = await UserRepo(session).get_user_page(
            page, size, keyword=keyword, managers_only=True
        )
    return {"users": users, "total": total}


@router.patch(
    "/managers/{user_id}/account", summary="更新负责人登录账号", response_model=ResponseSchema
)
async def update_manager_account(
    user_id: str,
    data: ManagerAccountUpdateSchema,
    _: UserModel = Depends(get_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResponseSchema:
    """更新负责人登录邮箱和可选密码；目标已卸任或邮箱冲突时拒绝写入。"""
    await UserAccountService.update_manager_account(session, user_id, data)
    return ResponseSchema()


# 修改员工状态
@router.patch("/status/update", summary="修改员工状态", response_model=ResponseSchema)
async def update_status(
    status_data: UserStatusUpdateSchema,
    session: AsyncSession = Depends(get_session_instance),
    _: UserModel = Depends(get_super_user),
) -> ResponseSchema:
    """校验请求身份后调用账号服务保存变更。"""
    await UserAccountService.update_status(session, status_data)
    return ResponseSchema()


# 获取部门列表
@router.get(
    "/department/list", summary="获取当前账号可选部门", response_model=DepartmentListRespSchema
)
async def department_list(
    session: AsyncSession = Depends(get_session_instance),
    user: UserModel = Depends(get_current_user),
    employee_management: bool = False,
) -> dict[str, list[DepartmentModel]]:
    """返回员工管理可见的部门列表。"""
    if employee_management and not user.can_manage_employee_profiles:
        raise HTTPException(403, "无权查看员工管理部门选项")
    if not user.is_superuser and not employee_management:
        departments = (
            user.managed_departments
            if user.is_hr
            else ([user.department] if user.department else [])
        )
        if user.is_hiring_manager and user.department:
            departments = list(
                {
                    department.id: department for department in [*departments, user.department]
                }.values()
            )
        return {"departments": sorted(departments, key=lambda department: department.name)}
    async with session.begin():
        department_repo = DepartmentRepo(session)
        departments = await department_repo.get_department_list()
        return {"departments": sorted(departments, key=lambda department: department.name)}


@router.put("/hr/{user_id}/grant", summary="将现有员工设为 HR", response_model=ResponseSchema)
async def grant_hr(
    user_id: str,
    data: GrantHrSchema,
    session: AsyncSession = Depends(get_session_instance),
    _: UserModel = Depends(get_super_user),
) -> ResponseSchema:
    """为在职普通员工授予 HR 身份和管辖部门，相同授权可安全重试。"""
    await UserAccountService.grant_hr(session, user_id, data)
    return ResponseSchema()


@router.delete("/hr/{user_id}/grant", summary="撤销员工 HR 权限", response_model=ResponseSchema)
async def revoke_hr(
    user_id: str,
    session: AsyncSession = Depends(get_session_instance),
    _: UserModel = Depends(get_super_user),
) -> ResponseSchema:
    """撤销指定员工的 HR 身份与管辖部门，可重复调用；员工不存在或为超级管理员时拒绝。"""
    await UserAccountService.revoke_hr(session, user_id)
    return ResponseSchema()


@router.post("/assign/department", summary="给指定hr分配管理的部门", response_model=ResponseSchema)
async def assign_department(
    assign_data: AssignDepartmentSchema,
    session: AsyncSession = Depends(get_session_instance),
    _: UserModel = Depends(get_super_user),
) -> ResponseSchema:
    """校验请求身份后调用账号服务保存变更。"""
    await UserAccountService.assign_department(session, assign_data)
    return ResponseSchema()


@router.get("/hr/list", summary="获取hr列表", response_model=HrListRespSchema)
async def get_hr_list(
    session: AsyncSession = Depends(get_session_instance),
    _: UserModel = Depends(get_organization_user),
) -> dict[str, Sequence[UserModel]]:
    async with session.begin():
        user_repo = UserRepo(session)
        hrs = await user_repo.get_hr_list()
        return {"hrs": hrs}
