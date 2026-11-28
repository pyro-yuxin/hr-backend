"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 签发员工注册邀请并凭邀请码创建账号。
@highlights : 先保存授权范围再发送邮件，注册在事务中复核部门并原子消费邀请。
@problem : 邮件提交结果不确定时保留邀请码供收件人使用，不自动重发。
"""

import secrets

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from models.user.model import password_hasher
from repositories import is_unique_conflict
from repositories.user.repository import DepartmentRepo, UserRepo
from schemas.common.cache_schema import InviteInfoSchema
from schemas.user.user_schema import UserInviteSchema, UserRegisterSchema
from services.common.cache import HRCache
from services.email.invitation import send_invitation


async def invite(invite_data: UserInviteSchema, session: AsyncSession, cache: HRCache) -> None:
    """保存邀请授权并等待 SMTP 提交结果；失败不会返回发送成功。"""
    email = invite_data.email
    async with session.begin():
        user_repo = UserRepo(session)
        user = await user_repo.get_by_email(str(email))
        if user:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该邮箱已被注册！")
        try:
            await DepartmentRepo(session).get_by_ids(
                [invite_data.department_id, *invite_data.managed_department_ids]
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    invite_code = secrets.token_hex(16)
    await cache.set_invite_info(
        InviteInfoSchema(**invite_data.model_dump(), invite_code=invite_code)
    )
    await send_invitation(
        email=str(email),
        invite_code=invite_code,
    )


async def register(
    register_data: UserRegisterSchema, session: AsyncSession, cache: HRCache
) -> None:
    """核对一次性邀请、部门和账号唯一性，事务提交后完成注册。"""
    email = register_data.email
    invite_info = await cache.get_invite_info(str(email))
    if not invite_info:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该邮箱没有有效邀请，请联系管理员重新邀请",
        )
    if invite_info.invite_code != register_data.invite_code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="邀请码错误！")

    # Argon2 在有界线程池执行，避免等待哈希时占用事件循环、数据库连接或部门锁。
    encoded_password = await run_in_threadpool(password_hasher.hash, register_data.password)
    async with session.begin():
        user_repo = UserRepo(session)
        user = await user_repo.get_by_email(str(email))
        if user:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该邮箱已被注册！")
        # 角色和范围只取自管理员签发的邀请，注册时复核部门并在同一事务内写入。
        managed_ids = set(invite_info.managed_department_ids)
        try:
            departments = await DepartmentRepo(session).get_by_ids(
                [invite_info.department_id, *managed_ids]
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            await user_repo.create_user(
                {
                    "email": email,
                    "username": register_data.username,
                    "realname": register_data.realname,
                    "_password": encoded_password,
                    "department_id": invite_info.department_id,
                    "is_hr": invite_info.is_hr,
                    "managed_departments": [
                        department for department in departments if department.id in managed_ids
                    ],
                }
            )
        except IntegrityError as exc:
            if is_unique_conflict(exc):
                raise HTTPException(409, "邮箱或用户名已被注册") from exc
            raise
        # 先排除部门和唯一约束错误，再消费邀请；抢占失败时回滚尚未提交的账号。
        if not await cache.consume_invite(invite_info):
            raise HTTPException(400, "邀请已过期、已使用或已重新签发，请使用最新邀请")
