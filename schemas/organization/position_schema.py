"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 定义职位管理接口数据。
@highlights : 校验岗位字段并组织职位查询结果。
@problem : 无。
"""

from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from models.organization.position import (
    EducationEnum,
    PositionPublicationStatusEnum,
    RecruitmentStatusEnum,
)
from schemas.user.user_schema import DepartmentSchema, UserSchema


class PositionBaseSchema(BaseModel):
    title: str = Field(..., description="职位标题")
    description: str | None = Field(None, description="职位详细描述")
    requirements: str | None = Field(None, description="职位要求")
    min_salary: int | None = Field(None, description="最低薪资")
    max_salary: int | None = Field(None, description="最高薪资")
    deadline: datetime | None = Field(None, description="招聘截止日期")
    recruitment_count: int = Field(1, description="招聘人数")
    education: EducationEnum = Field(..., description="学历要求")
    work_year: int = Field(0, description="工作年限要求")


class PositionSchema(PositionBaseSchema):
    id: str = Field(..., description="职位ID")
    creator: UserSchema = Field(..., description="职位创建人")
    department: DepartmentSchema = Field(..., description="职位所属部门")
    created_at: datetime = Field(..., description="职位创建时间")
    is_open: bool = Field(..., description="是否开放")
    publication_status: PositionPublicationStatusEnum = Field(..., description="岗位需求待发布或已发布")
    interviewer: UserSchema | None = Field(None, description="明确指定的默认面试官")
    publisher: UserSchema | None = Field(None, description="首次发布岗位的 HR 或管理员")

    model_config = ConfigDict(from_attributes=True)


class PositionWriteSchema(PositionBaseSchema):
    """新增和编辑时校验招聘条件，不改变已有职位的读取格式。"""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    description: str | None = Field(None, max_length=10000)
    requirements: str = Field(min_length=1, max_length=10000)
    min_salary: int = Field(ge=0)
    max_salary: int = Field(ge=0)
    recruitment_count: int = Field(1, ge=1, le=10000)
    work_year: int = Field(0, ge=0, le=50)

    @model_validator(mode="after")
    def validate_salary(self) -> Self:
        """薪资区间不能倒置，避免保存无效招聘条件。"""
        if self.min_salary > self.max_salary:
            raise ValueError("最高薪资不能低于最低薪资")
        return self


class PositionCreateSchema(PositionWriteSchema):
    """用人负责人提交待发布需求；管理员可为指定部门代录。"""

    department_id: str | None = Field(None, description="所属部门；省略时使用当前员工所属部门")
    interviewer_id: str = Field(
        min_length=1, max_length=100, description="用人负责人指定的在职面试官 ID"
    )


class PositionUpdateSchema(PositionWriteSchema):
    """职位可编辑的招聘条件；所属部门与发布人不接受修改。"""

    is_open: bool | None = Field(None, description="显式设置招聘状态；省略时保留当前状态")


class PositionStatusSchema(BaseModel):
    """表示招聘状态切换请求。"""

    model_config = ConfigDict(extra="forbid")
    is_open: bool = Field(strict=True, description="是否开放招聘")


class PositionStaffingSchema(BaseModel):
    """调整后续预约的默认面试官，保留已有面试分配。"""

    model_config = ConfigDict(extra="forbid")
    interviewer_id: str = Field(min_length=1, max_length=100, description="负责后续面试的在职员工")


class RecruitmentMemberSchema(BaseModel):
    """表示岗位人员选择器需要的最小员工信息。"""

    model_config = ConfigDict(from_attributes=True)
    id: str
    username: str
    realname: str
    is_hiring_manager: bool


class PositionRespSchema(BaseModel):
    position: PositionSchema | None = Field(None, description="职位")


class PositionListItemSchema(PositionSchema):
    """列表附带当前员工对本职位的维护、编辑和人员安排权限。"""

    can_manage: bool
    recruitment_status: RecruitmentStatusEnum
    can_edit: bool
    can_assign: bool


class PositionListRespSchema(BaseModel):
    positions: list[PositionListItemSchema]
    total: int
