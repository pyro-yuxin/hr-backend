"""
@Time : 2026/11/14 22:15
@Author : yuxin
@description : 定义招聘岗位、发布状态与岗位关系的持久化模型。
@highlights : 保存岗位归属及面试官配置，供招聘查询和权限校验使用。
@problem : 无。
"""

import enum
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, case
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from models import BaseModel
from models.user.model import DepartmentModel, UserModel


class EducationEnum(str, enum.Enum):
    """表示岗位最低学历要求。"""

    COLLEGE = "大专"
    BACHELOR = "本科"
    MASTER = "硕士"
    DOCTOR = "博士"
    UNKNOWN = "未知"


class PositionPublicationStatusEnum(str, enum.Enum):
    """表示招聘需求的发布阶段。"""

    DRAFT = "draft"  # 用人负责人已提交，等待 HR 确认发布
    PUBLISHED = "published"  # HR 已发布，可开放或关闭招聘


class RecruitmentStatusEnum(str, enum.Enum):
    """由发布阶段、开放开关和截止日计算的招聘状态，不单独持久化。"""

    DRAFT = "draft"  # 需求尚未由 HR 确认发布
    CLOSED = "closed"  # 已发布，但主动关闭了投递入口
    EXPIRED = "expired"  # 已发布且开关开启，但已超过截止日期
    OPEN = "open"  # 已发布、开关开启且未过截止日，可以接受投递


def _today_start() -> datetime:
    """返回北京时间当天零点，以数据库使用的无时区格式比较截止日期。"""
    return datetime.now(timezone(timedelta(hours=8))).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )


class PositionModel(BaseModel):
    """保存用人负责人提交的岗位需求、指定面试官及 HR 发布信息，关联多份投递。"""

    __tablename__ = "positions"

    # 定义混合属性,同一个属性既可以在 Python 实例中使用，也可以在 SQL 查询中使用
    @hybrid_property
    def recruitment_status(self) -> RecruitmentStatusEnum:
        """按发布状态、开放开关及截止日期返回职位当前的招聘状态。"""
        if self.publication_status == PositionPublicationStatusEnum.DRAFT:
            return RecruitmentStatusEnum.DRAFT
        if not self.is_open:
            return RecruitmentStatusEnum.CLOSED
        if self.deadline is not None and self.deadline < _today_start():
            return RecruitmentStatusEnum.EXPIRED
        return RecruitmentStatusEnum.OPEN

    # .inplace.expression 为已经定义的 hybrid_property 添加 SQL 表达式版本，而不是重新创建一个属性
    @recruitment_status.inplace.expression
    @classmethod
    def _recruitment_status_expression(cls) -> ColumnElement[str]:
        """生成与列表标签相同的 SQL 条件，供分页搜索和公开投递共用。"""
        return case(
            (
                cls.publication_status == PositionPublicationStatusEnum.DRAFT,
                RecruitmentStatusEnum.DRAFT.value,
            ),
            (cls.is_open.is_(False), RecruitmentStatusEnum.CLOSED.value),
            (cls.deadline < _today_start(), RecruitmentStatusEnum.EXPIRED.value),
            else_=RecruitmentStatusEnum.OPEN.value,
        )

    # 岗位基础信息
    title: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="招聘岗位名称，供岗位列表和邀请邮件展示"
    )
    description: Mapped[str | None] = mapped_column(Text, comment="职位描述（岗位职责、工作内容）")
    requirements: Mapped[str | None] = mapped_column(Text, comment="任职要求（技能、经验、资质等）")
    # 薪资与招聘配置
    min_salary: Mapped[int | None] = mapped_column(Integer, comment="岗位最低月薪，单位：元/月")
    max_salary: Mapped[int | None] = mapped_column(Integer, comment="岗位最高月薪，单位：元/月")
    deadline: Mapped[datetime | None] = mapped_column(
        DateTime, comment="招聘截止日期，按北京时间比较，截止日当天仍接受投递，空值表示不设截止日"
    )
    recruitment_count: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False, comment="该岗位计划招聘的人数，默认 1 人"
    )
    # 硬性要求
    education: Mapped[EducationEnum] = mapped_column(
        SQLAlchemyEnum(EducationEnum),
        default=EducationEnum.UNKNOWN,
        nullable=False,
        comment="最低学历要求，允许值见 EducationEnum；未知表示未设置明确要求",
    )
    work_year: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
        comment="最低工作年限，单位：年；0 表示不要求既有工作年限",
    )
    # 状态
    is_open: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
        comment="投递入口的开放开关；实际开放还要求岗位已发布且未过截止日",
    )

    # 外键
    department_id: Mapped[str] = mapped_column(
        ForeignKey("departments.id"), nullable=False, comment="提出招聘需求、实际用人的部门 ID"
    )
    creator_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        comment="提交岗位需求的员工 ID，管理员代录时记录管理员",
    )
    interviewer_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"),
        comment="用人负责人指定的默认面试官 ID；具体面试记录另外保存实际面试官",
    )
    publisher_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"),
        comment="首次确认发布岗位的 HR 或管理员",
    )
    publication_status: Mapped[PositionPublicationStatusEnum] = mapped_column(
        SQLAlchemyEnum(
            PositionPublicationStatusEnum,
            native_enum=False,
            length=16,
            validate_strings=True,
            values_callable=lambda statuses: [status.value for status in statuses],
        ),
        default=PositionPublicationStatusEnum.DRAFT,
        comment="发布阶段：draft 待 HR 发布，published 已发布",
    )

    # ORM 关系
    department: Mapped["DepartmentModel"] = relationship(
        lazy="joined",
        doc="多对一：提出招聘需求的部门，一个部门可以有多个岗位。",
    )
    creator: Mapped["UserModel"] = relationship(
        foreign_keys=[creator_id],
        lazy="joined",
        doc="多对一：提交需求或代录岗位的员工，仅记录创建来源。",
    )
    interviewer: Mapped["UserModel | None"] = relationship(
        foreign_keys=[interviewer_id],
        lazy="joined",
        doc="多对一：岗位当前指定的默认面试官，尚未指定时不存在。",
    )
    publisher: Mapped["UserModel | None"] = relationship(
        foreign_keys=[publisher_id],
        lazy="joined",
        doc="多对一：首次确认发布岗位的 HR 或管理员，尚未发布时不存在。",
    )
    candidates: Mapped[list["CandidateModel"]] = relationship(
        back_populates="position",
        doc="一对多：申请此岗位的投递记录列表，每条记录对应一次岗位申请。",
    )


if TYPE_CHECKING:
    from models.candidate.model import CandidateModel
