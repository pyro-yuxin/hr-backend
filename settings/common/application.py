"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义应用访问地址及跨域配置。
@highlights : 地址保持现有默认值，跨域来源支持 .env 中的 JSON 数组。
@problem : 参数由统一 Settings 加载，本模块不单独读取 .env。
"""

import json

from pydantic import BaseModel, Field, field_validator


class ApplicationSettings(BaseModel):
    """配置应用地址、跨域来源和相关校验规则。"""

    BACKEND_BASE_URL: str = Field(
        "http://localhost:5173/api",
        description="浏览器访问后端 API 的基址，包含反向代理前缀，用于生成钉钉授权回调地址",
    )
    FRONTEND_BASE_URL: str = Field(
        "",
        description="钉钉绑定完成后返回的前端基址；同源根路径部署可留空，子路径部署需包含路径前缀",
    )
    CORS_ORIGINS: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        description="允许跨域访问 API 的前端来源列表；在 .env 中填写 JSON 数组",
    )

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_origins(cls, value: str | list[str]) -> list[str]:
        """将 .env 中的 JSON 数组交给字段校验，格式错误时拒绝启动。"""
        return json.loads(value) if isinstance(value, str) else value
