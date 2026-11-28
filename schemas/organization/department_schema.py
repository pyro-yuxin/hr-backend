"""
@Time : 2026/11/06 11:00
@Author : yuxin
@description : 部门管理的输入与分页响应。
@highlights : 统一名称长度与空白校验，拒绝未声明的管理字段。
@problem : 无。
"""

from pydantic import BaseModel, ConfigDict, Field

from schemas.user.user_schema import DepartmentSchema


class DepartmentWriteSchema(BaseModel):
    """新建或修改部门的可维护资料。"""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=255)


class DepartmentPageSchema(BaseModel):
    """返回部门列表及过滤后的总数。"""

    departments: list[DepartmentSchema]
    total: int
