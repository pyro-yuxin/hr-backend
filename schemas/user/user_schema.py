"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 定义账号及员工管理接口数据。
@highlights : 校验身份资料、账号操作和部门信息。
@problem : 无。
"""

import re
import unicodedata
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from models.user.model import UserStatus


def _validate_account_name(value: str | None) -> str:
    """校验已清理两侧空白的用户名或姓名，拒绝空值和控制字符。"""
    if not value or any(unicodedata.category(char).startswith("C") for char in value):
        raise ValueError("用户名和真实姓名不能为空或包含控制字符")
    return value


class DepartmentSchema(BaseModel):
    id: str = Field(..., description="部门ID")
    name: str = Field(..., description="部门名称")
    description: str | None = Field(..., description="部门描述")

    model_config = ConfigDict(from_attributes=True)


class UserSchema(BaseModel):
    needs_initial_password: bool = False
    can_manage_employee_profiles: bool = False
    can_assign_department_heads: bool = False
    id: str = Field(..., description="用户ID")
    username: str = Field(..., description="用户名")
    email: EmailStr = Field(..., description="邮箱")
    phone_number: str | None = Field(..., description="手机号")
    realname: str = Field(..., description="真实姓名")
    avatar: str | None = Field(..., description="头像")
    department: DepartmentSchema | None = Field(..., description="所属部门")
    status: UserStatus = Field(..., description="员工状态")
    is_superuser: bool = Field(..., description="是否超级用户")
    is_hr: bool = Field(..., description="是否HR")
    is_hiring_manager: bool = Field(False, description="是否为所属部门的用人负责人")
    created_at: datetime = Field(..., description="创建时间")

    model_config = ConfigDict(from_attributes=True)


class HrSchema(UserSchema):
    managed_departments: list[DepartmentSchema]


class UserLoginSchema(BaseModel):
    email: str = Field(..., description="用户邮箱")
    password: str = Field(..., min_length=1, max_length=64, description="用户密码")


class UserLoginRespSchema(BaseModel):
    access_token: str = Field(..., description="access_token")
    refresh_token: str = Field(..., description="refresh_token")
    user: UserSchema = Field(..., description="用户信息")


class UserInviteSchema(BaseModel):
    email: EmailStr = Field(..., description="邮箱")
    department_id: str = Field(..., description="部门ID")
    is_hr: bool = False
    managed_department_ids: list[str] = Field(default_factory=list, description="HR 管辖的部门")

    @model_validator(mode="after")
    def validate_hr_scope(self) -> Self:
        """校验 HR 邀请的管辖部门和部门管理权限。"""
        if self.is_hr != bool(self.managed_department_ids):
            raise ValueError("邀请 HR 时必须选择管辖部门，普通员工无需选择")
        return self


class GrantHrSchema(BaseModel):
    """超级管理员为在职员工授予 HR 身份及初始管辖范围。"""

    managed_department_ids: list[str] = Field(min_length=1)
    initial_password: str | None = Field(None, min_length=8, max_length=64)


class UserRegisterSchema(BaseModel):
    email: EmailStr = Field(..., description="邮箱")
    invite_code: str = Field(..., min_length=6, max_length=32, description="邮件中的邀请码")
    username: str = Field(..., min_length=1, max_length=50, description="用户名")
    realname: str = Field(..., min_length=1, max_length=50, description="真实姓名")
    password: str = Field(..., min_length=8, max_length=64, description="密码")

    @field_validator("username", "realname")
    @classmethod
    def validate_registration_text(cls, value: str) -> str:
        """注册与资料修改使用同一文本校验规则，仅清理姓名和用户名两侧空白。"""
        return _validate_account_name(value.strip())

    @field_validator("password")
    @classmethod
    def validate_registration_password(cls, value: str) -> str:
        """注册密码与修改密码一样禁止全部为空白，但保留合法密码的原始内容。"""
        if not value.strip():
            raise ValueError("密码不能全部为空白")
        return value


class ManagerAccountUpdateSchema(BaseModel):
    """表示管理员更新负责人账号的字段。"""

    model_config = ConfigDict(extra="forbid")
    email: EmailStr = Field(max_length=100)
    new_password: str | None = Field(default=None, min_length=8, max_length=64)

    @field_validator("new_password")
    @classmethod
    def validate_password(cls, value: str | None) -> str | None:
        """保留有效密码的原始字符，拒绝纯空白密码。"""
        if value is not None and not value.strip():
            raise ValueError("新密码不能全部为空白")
        return value


class InitialPasswordSchema(BaseModel):
    """表示创建或开通账号时设置的初始密码。"""

    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=8, max_length=64)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        """保留合法密码原文，拒绝纯空白。"""
        if not value.strip():
            raise ValueError("密码不能全部为空白")
        return value


class EmployeeEntrySchema(InitialPasswordSchema):
    """表示管理员登记员工身份、部门和账号的字段。"""

    username: str = Field(min_length=1, max_length=50)
    realname: str = Field(min_length=1, max_length=50)
    email: EmailStr = Field(max_length=100)
    department_id: str = Field(min_length=1)
    is_hiring_manager: bool = False

    @field_validator("username", "realname")
    @classmethod
    def validate_names(cls, value: str) -> str:
        """清理并校验登记姓名与用户名。"""
        return _validate_account_name(value.strip())


class UserListRespSchema(BaseModel):
    users: list[UserSchema]
    total: int


class HrListRespSchema(BaseModel):
    hrs: list[HrSchema]


class UserStatusUpdateSchema(BaseModel):
    user_id: str = Field(..., description="员工的ID")
    status: UserStatus = Field(..., description="员工的新状态！")


class DepartmentListRespSchema(BaseModel):
    departments: list[DepartmentSchema]


class DingDingUserSchema(BaseModel):
    id: str = Field(..., description="钉钉账号在自己服务器上的id")
    nick: str = Field(..., description="在钉钉上的nickname")
    union_id: str = Field(..., description="在钉钉上的union_id")
    open_id: str = Field(..., description="在钉钉上的open_id")
    mobile: str = Field(..., description="在钉钉上的手机号")
    user_id: str = Field(..., description="在钉钉上的用户表的外键")

    model_config = ConfigDict(from_attributes=True)


class DingDingUserRespSchema(BaseModel):
    dingding_user: DingDingUserSchema | None


class AssignDepartmentSchema(BaseModel):
    hr_id: str
    department_ids: list[str]


class UserProfileUpdateSchema(BaseModel):
    """只接受本人可编辑的资料，未提交的字段保持原值。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    username: str | None = Field(default=None, min_length=1, max_length=50)
    realname: str | None = Field(default=None, min_length=1, max_length=50)
    phone_number: str | None = Field(default=None, max_length=20)

    @field_validator("username", "realname")
    @classmethod
    def validate_required_text(cls, value: str | None) -> str:
        """校验资料中的姓名和用户名不能为空且不能包含控制字符。"""
        return _validate_account_name(value)

    @field_validator("phone_number")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        """手机号允许清空；填写时只接受可选国际区号前缀和数字。"""
        if not value:
            return None
        if not re.fullmatch(r"\+?[0-9]{6,20}", value):
            raise ValueError("手机号应为 6–20 位数字，可包含开头的 +")
        return value

    @model_validator(mode="after")
    def require_changes(self) -> Self:
        """拒绝没有任何可更新字段的请求。"""
        if not self.model_fields_set:
            raise ValueError("请至少提交一项需要修改的资料")
        return self


class UserAdminUpdateSchema(UserProfileUpdateSchema):
    """表示管理员维护员工资料的字段。"""

    department_id: str | None = Field(default=None, min_length=1, max_length=100)
    is_hiring_manager: bool = Field(False, description="授予或撤销员工在所属部门的用人负责人资格")

    @field_validator("department_id")
    @classmethod
    def validate_department(cls, value: str | None) -> str:
        """调整部门时必须选定一个有效部门，禁止清空。"""
        if value is None:
            raise ValueError("请选择员工所属部门")
        return value


class UserPasswordUpdateSchema(BaseModel):
    """密码变更只接受旧密码和新密码，密码原样校验，不去除空白。"""

    model_config = ConfigDict(extra="forbid")

    old_password: str = Field(min_length=1, max_length=64)
    new_password: str = Field(min_length=8, max_length=64)

    @model_validator(mode="after")
    def require_new_password(self) -> Self:
        """拒绝继续使用原密码或完全由空白组成的新密码。"""
        if self.old_password == self.new_password:
            raise ValueError("新密码不能与旧密码相同")
        if not self.new_password.strip():
            raise ValueError("新密码不能全部为空白")
        return self
