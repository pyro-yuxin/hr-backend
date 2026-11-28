"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义登录令牌的签发者、签名密钥与有效期。
@highlights : 访问令牌默认七天，刷新令牌默认三十天，支持 .env 覆盖。
@problem : 签名密钥必须在部署配置中显式填写。
"""

from datetime import timedelta

from pydantic import BaseModel, Field


class AuthSettings(BaseModel):
    """JWT 认证使用的签发者、签名密钥和令牌有效期。"""

    JWT_SECRET_KEY: str = Field(description="JWT 登录令牌签名密钥，所有 API 实例必须保持一致")
    JWT_ISSUER: str = Field(
        "hr-system",
        min_length=1,
        description="JWT 签发系统标识，写入并校验 iss 字段；所有 API 实例须一致，修改后旧令牌失效",
    )
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = Field(
        timedelta(days=7),
        description="访问令牌有效期；.env 使用 ISO 8601 时长，例如 P7D 表示七天",
    )
    JWT_REFRESH_TOKEN_EXPIRES: timedelta = Field(
        timedelta(days=30),
        description="刷新令牌有效期；.env 使用 ISO 8601 时长，例如 P30D 表示三十天",
    )
