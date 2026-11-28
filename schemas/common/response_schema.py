"""
@Time : 2026/11/17 12:00
@Author : yuxin
@description : 定义统一的 API 成功与失败响应。
@highlights : 按业务模块组织实现，调用方直接引用具体模块。
@problem : 无。
"""

from typing import Literal

from pydantic import BaseModel, Field


class ResponseSchema(BaseModel):
    """
    表示接口返回的通用响应结构。
    """

    result: Literal["success", "fail"] = Field("success", description="响应消息")
