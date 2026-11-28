"""
@Time : 2026/11/03 17:10
@Author : yuxin
@module : 为员工签发和校验登录访问令牌及刷新令牌。
@description : 为员工签发和校验登录访问令牌及刷新令牌。
@highlights : JWT 校验签发者、用户主体和独立用途字段，绑定当前密码版本使改密后旧会话失效。
@problem : 无
"""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

import jwt
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from models.user.model import UserStatus
from repositories.user.repository import UserRepo
from schemas.user.user_schema import UserLoginRespSchema, UserLoginSchema, UserSchema
from settings import settings


class TokenError(ValueError):
    """令牌签名、有效期、员工标识或类型没有通过校验。"""


class TokenTypeEnum(str, Enum):
    """定义写入 JWT token_type 字段的访问令牌和刷新令牌标记。"""

    ACCESS_TOKEN = "access"
    REFRESH_TOKEN = "refresh"


@dataclass(frozen=True)
class TokenUser:
    """保存已验签的员工 ID 和凭据版本，不包含密码或密码哈希。"""

    user_id: str
    credential_version: str


class AuthHandler:
    """按当前应用配置签发 JWT，并校验令牌对应的员工身份。"""

    @staticmethod
    def _encrypt_user_info(user_id: str, password_hash: str) -> str:
        """使用应用密钥生成不可逆凭据标记，避免把数据库密码哈希放入 JWT。"""
        return hmac.new(
            settings.JWT_SECRET_KEY.encode(),
            f"credentials:{user_id}:{password_hash}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def _encode_token(
        self, user_id: str, password_hash: str, kind: TokenTypeEnum, lifetime: timedelta
    ) -> str:
        """签发包含用户 ID、用途和密码版本标记的令牌。"""
        claims = {
            "iss": settings.JWT_ISSUER,
            "sub": user_id,
            "token_type": kind.value,
            "exp": datetime.now(UTC) + lifetime,
            "cv": self._encrypt_user_info(user_id, password_hash),
        }
        return jwt.encode(claims, settings.JWT_SECRET_KEY, algorithm="HS256")

    def encode_login_token(self, user_id: str, password_hash: str) -> dict[str, str]:
        """使用员工当前密码哈希签发访问令牌和刷新令牌。"""
        return {
            "access_token": self._encode_token(
                user_id,
                password_hash,
                TokenTypeEnum.ACCESS_TOKEN,
                settings.JWT_ACCESS_TOKEN_EXPIRES,
            ),
            "refresh_token": self._encode_token(
                user_id,
                password_hash,
                TokenTypeEnum.REFRESH_TOKEN,
                settings.JWT_REFRESH_TOKEN_EXPIRES,
            ),
        }

    def _decode_token(self, token: str, kind: TokenTypeEnum) -> TokenUser:
        """校验签名、签发者、有效期及用途，返回身份；失败抛出 TokenError。"""
        label = "Access" if kind is TokenTypeEnum.ACCESS_TOKEN else "Refresh"
        try:
            claims = jwt.decode(
                token,
                settings.JWT_SECRET_KEY,
                algorithms=["HS256"],
                issuer=settings.JWT_ISSUER,
                options={"require": ["iss", "sub", "token_type", "exp", "cv"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenError(f"{label} Token已过期！") from exc
        except jwt.InvalidTokenError as exc:
            raise TokenError(f"{label} Token不可用！") from exc
        if claims["token_type"] != kind.value:
            raise TokenError("Token类型错误！")
        if (
            not isinstance(claims["sub"], str)
            or not claims["sub"]
            or not isinstance(claims["cv"], str)
            or not claims["cv"]
        ):
            raise TokenError(f"{label} Token不可用！")
        return TokenUser(claims["sub"], claims["cv"])

    def decode_access_token(self, token: str) -> TokenUser:
        """返回已验签的访问身份；调用方还须核对当前凭据版本。"""
        return self._decode_token(token, TokenTypeEnum.ACCESS_TOKEN)

    def decode_refresh_token(self, token: str) -> TokenUser:
        """返回已验签的刷新身份；调用方还须核对当前凭据版本。"""
        return self._decode_token(token, TokenTypeEnum.REFRESH_TOKEN)

    def validate_credentials(self, identity: TokenUser, password_hash: str) -> None:
        """比较当前密码版本；密码变更导致会话失效时抛出 TokenError。"""
        expected = self._encrypt_user_info(identity.user_id, password_hash)
        if not hmac.compare_digest(identity.credential_version.encode(), expected.encode()):
            raise TokenError("密码已修改，请重新登录")

    async def authenticate(
        self, session: AsyncSession, login_data: UserLoginSchema
    ) -> UserLoginRespSchema:
        """核对账号、密码和在职状态后签发令牌；无效登录抛出业务错误。"""
        async with session.begin():
            user_repo = UserRepo(session)
            user = await user_repo.get_by_email(login_data.email)

            if not user:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用户不存在！")
            if user.needs_initial_password:
                raise HTTPException(403, "账号尚未设置登录密码，请联系超级管理员开通账号")
            if not await run_in_threadpool(user.check_password, login_data.password):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="密码错误！")
            if user.status != UserStatus.ACTIVE:
                raise HTTPException(status_code=403, detail="该账号已停用")

            token = self.encode_login_token(user.id, user.password)
            return UserLoginRespSchema(**token, user=UserSchema.model_validate(user))
