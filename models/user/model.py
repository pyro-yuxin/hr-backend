"""
@Time : 2026/11/17 17:11
@Author : yuxin
@description : 定义员工账号、部门、HR 管辖关系及钉钉账号绑定。
@highlights : 密码以哈希保存，员工所属部门与 HR 可管理部门分别记录。
@problem : 钉钉授权令牌由缓存服务管理，本模块仅保存账号绑定信息。
"""

import enum

from pwdlib import PasswordHash
from sqlalchemy import Boolean, Column, ForeignKey, Index, String, Table, false
from sqlalchemy import Enum as SEnum
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from models import Base, BaseModel

password_hasher = PasswordHash.recommended()

# 档案占位值不是合法的密码哈希，只有设置初始密码后才可登录。
UNSET_PASSWORD = "!"


class UserStatus(enum.Enum):
    """表示员工账号的使用状态。"""

    ACTIVE = "ACTIVE"  # 在职，允许进一步校验登录凭据和业务权限
    BLOCKED = "BLOCKED"  # 账号已禁用，保留员工资料和业务关联
    RESIGNED = "RESIGNED"  # 员工已离职，不再允许登录或参与招聘操作


# 多对多关联中间表：HR管理的部门
hr_managed_departments = Table(
    "hr_managed_departments",
    Base.metadata,
    Column(
        "user_id", ForeignKey("users.id"), primary_key=True, comment="被授权管理部门的 HR 用户 ID"
    ),
    Column(
        "department_id",
        ForeignKey("departments.id"),
        primary_key=True,
        comment="该 HR 获准管理的部门 ID",
    ),
)


class UserModel(BaseModel):
    """表示系统员工账号及其权限信息。
    存储平台所有用户（员工、HR、管理员）的账号、信息、权限、部门关联
    """

    __tablename__ = "users"

    # 登录认证信息
    username: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        index=True,
        nullable=False,
        comment="系统内唯一的用户名；当前登录接口使用邮箱作为登录标识",
    )
    _password: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="密码哈希；占位值 ! 表示尚未设置初始密码，不保存明文"
    )
    email: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
        comment="员工唯一邮箱，用于登录、注册邀请和业务通知",
    )
    phone_number: Mapped[str | None] = mapped_column(
        String(20), unique=True, index=True, comment="员工联系电话，可为空，填写时须在系统内唯一"
    )

    # 个人信息
    realname: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="员工真实姓名，用于人员展示"
    )
    avatar: Mapped[str | None] = mapped_column(String(255), comment="员工头像的 URL 或路径，可为空")

    # 组织与权限
    department_id: Mapped[str | None] = mapped_column(
        ForeignKey("departments.id"), comment="员工当前所属部门 ID，不等同于 HR 可管理的部门范围"
    )
    status: Mapped[UserStatus] = mapped_column(
        SEnum(UserStatus),
        default=UserStatus.ACTIVE,
        nullable=False,
        comment="账号使用状态，允许值见 UserStatus，默认在职",
    )
    is_hr: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否具有 HR 角色，具体管辖部门由关联表授权"
    )
    is_hiring_manager: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否为所属部门的用人负责人，可提交招聘需求并指定面试官",
    )
    is_superuser: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否为超级管理员，可跨部门管理系统和招聘业务",
    )

    # -------------------------- ORM 关系 --------------------------
    department: Mapped["DepartmentModel | None"] = relationship(
        back_populates="members",
        foreign_keys=[department_id],
        lazy="joined",
        doc="多对一：员工当前所属部门，与部门的 members 属性互相访问。",
    )
    managed_departments: Mapped[list["DepartmentModel"]] = relationship(
        secondary=hr_managed_departments,
        back_populates="managing_hrs",
        doc="多对多：HR 获得授权的管理部门列表，可以与本人所属部门不同。",
    )
    dingding_user: Mapped["DingdingUserModel"] = relationship(
        back_populates="user",
        uselist=False,
        doc="员工绑定的单个钉钉账号，尚未绑定时不存在；授权令牌另存于缓存。",
    )

    # -------------------------- 密码方法 --------------------------
    @hybrid_property
    def can_access_system(self) -> bool:
        """判断员工是否可以登录招聘系统。"""
        return self.status == UserStatus.ACTIVE and not self.needs_initial_password

    @can_access_system.inplace.expression
    @classmethod
    def _system_access_expression(cls) -> ColumnElement[bool]:
        """人员选择器使用与登录一致的在职状态和密码条件。"""
        return (cls.status == UserStatus.ACTIVE) & (cls._password != UNSET_PASSWORD)

    @property
    def can_manage_employee_profiles(self) -> bool:
        """判断员工是否可以查看组织管理并维护员工资料。"""
        return self.can_access_system and (
            self.is_superuser or bool(self.department and self.department.is_personnel)
        )

    @property
    def can_assign_department_heads(self) -> bool:
        """判断员工是否可以变更部门负责人资格及归属。"""
        return self.can_manage_employee_profiles and (self.is_superuser or self.is_hiring_manager)

    def __init__(self, **kwargs):
        """
        构造方法
        若传入 password 明文，自动加密为 _password 哈希值
        """
        if "password" in kwargs:
            raw_password = kwargs.pop("password")
            kwargs["_password"] = password_hasher.hash(raw_password)
        super().__init__(**kwargs)

    @property
    def password(self):
        """返回密码哈希，供服务端校验及计算登录令牌的密码版本。"""
        return self._password

    @password.setter
    def password(self, password):
        """密码写入属性，自动加密明文密码"""
        self._password = password_hasher.hash(password)

    @property
    def needs_initial_password(self) -> bool:
        """判断员工是否只登记了档案而尚未设置登录密码。"""
        return self._password == UNSET_PASSWORD

    def check_password(self, password: str) -> bool:
        """
        校验密码是否正确
        :param password: 明文密码
        :return: 布尔值，是否匹配
        """
        return not self.needs_initial_password and password_hasher.verify(password, self._password)


class DingdingUserModel(BaseModel):
    """保存员工与钉钉账号的绑定资料，日程授权令牌由 Redis 缓存管理。"""

    __tablename__ = "dingding_user"

    nick: Mapped[str] = mapped_column(String(100), nullable=False, comment="绑定钉钉账号返回的昵称")
    union_id: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
        comment="钉钉用户 unionId，日程接口以此识别面试官，在本系统内唯一",
    )
    open_id: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
        comment="钉钉应用返回的 openId，在本系统内唯一",
    )
    mobile: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        index=True,
        nullable=False,
        comment="绑定钉钉账号返回的手机号，在本系统内唯一",
    )

    # 外键
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), nullable=False, comment="持有此钉钉账号绑定记录的员工 ID"
    )
    # ORM关系
    user: Mapped["UserModel"] = relationship(
        back_populates="dingding_user",
        doc="此钉钉绑定所属的系统员工，与用户的 dingding_user 属性互相访问。",
    )


class DepartmentModel(BaseModel):
    """保存组织部门，分别维护本部门员工与获得该部门招聘管理授权的 HR。"""

    __tablename__ = "departments"
    is_personnel: Mapped[bool] = mapped_column(
        default=False,
        server_default=false(),
        comment="是否为人事部门，系统最多一个；在职成员可按权限维护员工资料",
    )
    __table_args__ = (
        Index(
            "uq_departments_personnel",
            is_personnel,
            unique=True,
            postgresql_where=is_personnel.is_(True),
            sqlite_where=is_personnel.is_(True),
        ),
    )

    name: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
        comment="组织部门名称，在系统内唯一",
    )
    description: Mapped[str | None] = mapped_column(
        String(255), comment="部门职责或用途说明，可为空"
    )

    # ORM 关系
    members: Mapped[list["UserModel"]] = relationship(
        back_populates="department",
        doc="一对多：当前归属于该部门的员工列表。",
    )
    managing_hrs: Mapped[list["UserModel"]] = relationship(
        secondary=hr_managed_departments,
        back_populates="managed_departments",
        doc="多对多：获得该部门招聘管理授权的 HR，不要求 HR 本人属于该部门。",
    )
