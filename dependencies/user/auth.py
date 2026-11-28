"""
@Time : 2026/11/03 16:58
@Author : yuxin
@module : 为 API 路由提供员工鉴权、招聘权限与任务准入检查。
@description : 为 API 路由提供员工鉴权、招聘权限与任务准入检查。
@highlights : 逐层校验身份和角色，在后台任务执行前预留进程内名额。
@problem : 无
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from models.user.model import UserModel, UserStatus
from repositories.user.repository import UserRepo
from services.user.auth import AuthHandler, TokenError, TokenUser

auth_handler = AuthHandler()
security = HTTPBearer()


async def get_auth_handler() -> AuthHandler:
    """返回用于本应用令牌签发与校验的认证处理器。"""
    return auth_handler


async def get_token_identity(
    credentials: HTTPAuthorizationCredentials = Security(security),
    handler: AuthHandler = Depends(get_auth_handler),
) -> TokenUser:
    """从 Bearer 访问令牌读取已验签身份；校验失败时返回 403。"""
    try:
        return handler.decode_access_token(credentials.credentials)
    except TokenError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


async def auth_refresh_dependency(
    credentials: HTTPAuthorizationCredentials = Security(security),
    handler: AuthHandler = Depends(get_auth_handler),
    session: AsyncSession = Depends(get_session_instance),
) -> str:
    """核对刷新令牌及当前密码版本，返回有效员工 ID；失败时返回 401。"""
    try:
        # step1 : 先验证 JWT 签名、签发者、有效期和用途。
        identity = handler.decode_refresh_token(credentials.credentials)
        async with session.begin():
            # step2 : 在数据库内重新核对账号状态和当前密码版本，改密后旧令牌立即失效。
            user = await UserRepo(session).get_by_id(identity.user_id)
            if not user or not user.can_access_system:
                raise TokenError("该账号已不可用")
            handler.validate_credentials(identity, user.password)
        return identity.user_id
    except TokenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc


async def get_current_user(
    identity: TokenUser = Depends(get_token_identity),
    session: AsyncSession = Depends(get_session_instance),
    handler: AuthHandler = Depends(get_auth_handler),
) -> UserModel:
    """按令牌中的员工 ID 读取用户，账号不存在或未激活时返回 404 或 403。"""
    async with session.begin():
        # step1 : 根据已验签的用户 ID读取最新账号，确认账号仍可访问系统。
        current_user = await UserRepo(session).get_by_id(identity.user_id)
        if not current_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在！")
        if current_user.status != UserStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="用户未激活，禁止访问！"
            )
        if not current_user.can_access_system:
            raise HTTPException(403, "账号尚未设置登录密码")
        try:
            # step2 : 比对令牌中的凭据版本，防止密码变更后继续使用旧访问令牌。
            handler.validate_credentials(identity, current_user.password)
        except TokenError as exc:
            raise HTTPException(401, str(exc)) from exc
        return current_user


async def get_super_user(current_user: UserModel = Depends(get_current_user)) -> UserModel:
    """返回当前管理员，普通账号访问时抛出 403。"""
    if current_user.is_superuser:
        return current_user
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="权限不足，禁止访问！")


async def get_organization_user(current_user: UserModel = Depends(get_current_user)) -> UserModel:
    """获取有权限读取组织资料的管理员或人事员工。"""
    if not current_user.can_manage_employee_profiles:
        raise HTTPException(403, "仅人事部成员或超级管理员可访问组织管理")
    return current_user


async def get_hr_or_super_user(current_user: UserModel = Depends(get_current_user)) -> UserModel:
    """返回可录入候选人的 HR 或管理员，其他员工访问时抛出 403。"""
    if not (current_user.is_hr or current_user.is_superuser):
        raise HTTPException(status_code=403, detail="此操作需要 HR 或管理员权限")
    return current_user


async def get_hiring_manager_or_super_user(
    current_user: UserModel = Depends(get_current_user),
) -> UserModel:
    """获取可以提交招聘需求的用人负责人或管理员。"""
    if not (current_user.is_hiring_manager or current_user.is_superuser):
        raise HTTPException(403, "提交招聘需求需要用人负责人权限")
    return current_user


@asynccontextmanager
async def recruiting_capacity(request: Request) -> AsyncIterator[None]:
    """借用当前进程的上传、解析等请求任务名额；没有空位时返回 503。"""
    slots = request.app.state.recruiting_slots
    # step1 : 先检查当前进程名额，再在请求生命周期内持有一个信号量许可。
    if slots.locked():
        raise HTTPException(503, "后台任务已满，请稍后重试", headers={"Retry-After": "5"})
    async with slots:
        yield


async def reserve_recruiting_slot(
    request: Request,
    _: UserModel = Depends(get_hr_or_super_user),
) -> AsyncIterator[None]:
    """为已授权的简历等请求任务预留名额，满载时抛出 503，不参与队列评分。"""
    async with recruiting_capacity(request):
        yield
