"""
@Time : 2026/11/17 11:38
@Author : yuxin
@module : 定义候选人、简历及投递数据模型。
@description : 定义候选人、简历及投递数据模型。
@highlights : 维护招聘状态、评分记录和业务关联。
@problem : 无。
"""

import enum
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models import BaseModel
from models.interview.model import InterviewModel
from models.user.model import UserModel


class CandidateStatusEnum(str, enum.Enum):
    """表示岗位投递在招聘流程中的阶段。"""

    APPLICATION = "已投递"  # 已录入投递，等待 HR 确认初筛
    SCREENING_FAILED = "初筛未通过"  # HR 已确认初筛不通过
    SCREENING_PASSED = "初筛通过"  # HR 已确认通过，可邀请或安排面试
    WAITING_FOR_INTERVIEW = "待面试"  # 已安排面试，等待面试官反馈
    REFUSED_INTERVIEW = "拒绝面试"  # 候选人明确拒绝面试
    INTERVIEW_PASSED = "面试通过"  # 面试官已登记通过结果
    INTERVIEW_REJECTED = "面试未通过"  # 面试官已登记不通过结果
    HIRED = "已入职"  # 已完成入职登记
    REJECTED = "已拒绝"  # 已登记拒绝录用结果


class GenderEnum(str, enum.Enum):
    """简历登记的性别，未提供或无法确定时使用 UNKNOWN。"""

    MALE = "男"
    FEMALE = "女"
    UNKNOWN = "未知"


class CandidateModel(BaseModel):
    """保存候选人针对某个岗位的一份投递记录，招聘阶段与 AI 评分进度分别管理。"""

    __tablename__ = "candidates"

    # 基础信息
    name: Mapped[str] = mapped_column(String(50), nullable=False, comment="本次投递的候选人姓名")
    gender: Mapped[GenderEnum] = mapped_column(
        SQLAlchemyEnum(GenderEnum),
        default=GenderEnum.UNKNOWN,
        nullable=False,
        comment="候选人性别，允许值见 GenderEnum，未提供时为未知",
    )
    birthday: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="候选人出生日期文本，可不提供"
    )
    email: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="候选人联系邮箱，发送面试邀请前须有有效值"
    )
    phone_number: Mapped[str | None] = mapped_column(
        String(20), index=True, comment="候选人联系电话，可不提供"
    )

    # 简历核心内容
    highest_education: Mapped[str | None] = mapped_column(
        String(100), comment="候选人填写或简历明确记载的最高学历"
    )
    work_experience: Mapped[str | None] = mapped_column(
        Text, comment="候选人的任职单位、工作时间、职责及成果"
    )
    project_experience: Mapped[str | None] = mapped_column(
        Text, comment="候选人参与的项目、承担职责及项目成果"
    )
    education_experience: Mapped[str | None] = mapped_column(
        Text, comment="候选人的学校、专业、学历及就读时间"
    )
    self_evaluation: Mapped[str | None] = mapped_column(
        Text, comment="候选人在简历或录入表单中提供的自我评价"
    )
    other_information: Mapped[str | None] = mapped_column(
        Text, comment="简历或表单中未归入经历、技能等字段的补充信息"
    )
    skills: Mapped[str | None] = mapped_column(Text, comment="候选人掌握的技能、工具及专业特长")

    # 流程状态
    status: Mapped[CandidateStatusEnum] = mapped_column(
        SQLAlchemyEnum(CandidateStatusEnum, values_callable=lambda obj: [e.value for e in obj]),
        default=CandidateStatusEnum.APPLICATION,
        nullable=False,
        comment="本次投递的招聘阶段，允许值见 CandidateStatusEnum；独立于 AI 评分状态",
    )
    screened_by_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"),
        comment="实际确认简历初筛结果的 HR；历史 AI 自动结果不推断确认人",
    )
    screened_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="HR 确认简历初筛结果的北京时间"
    )
    submission_fingerprint: Mapped[str | None] = mapped_column(
        String(64),
        comment="内部录入的初始表单摘要，用于识别提交编号重用；历史及自投记录为空",
    )
    # 外键关联ID
    position_id: Mapped[str] = mapped_column(
        ForeignKey("positions.id"), comment="本次投递申请的岗位 ID"
    )
    resume_id: Mapped[str] = mapped_column(
        ForeignKey("resumes.id"), comment="本次投递使用的简历原件记录 ID"
    )
    creator_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), comment="内部录入员工，候选人自行投递时为空"
    )

    # ORM 关系映射
    position: Mapped["PositionModel"] = relationship(
        back_populates="candidates",
        lazy="joined",
        doc="多对一：本次投递申请的岗位，多个投递可以申请同一岗位。",
    )
    resume: Mapped["ResumeModel"] = relationship(
        back_populates="candidate",
        uselist=False,
        lazy="joined",
        doc="本次投递使用的简历原件记录，随投递联表加载。",
    )
    creator: Mapped["UserModel | None"] = relationship(
        foreign_keys=[creator_id],
        lazy="joined",
        doc="多对一：内部录入员工；候选人自行投递时不存在。",
    )
    ai_score: Mapped["CandidateScoreModel"] = relationship(
        back_populates="candidate",
        uselist=False,
        doc="本次投递的 AI 评分建议，尚未评分时不存在，不代表正式初筛结论。",
    )
    interviews: Mapped["InterviewModel"] = relationship(
        "InterviewModel",
        back_populates="candidate",
        uselist=False,
        lazy="joined",
        doc="本次投递的单条面试记录；属性名为复数，实际返回一个对象，未排期时不存在。",
    )


class CandidateScoreModel(BaseModel):
    """保存一份投递的 AI 匹配度建议，评分接口约束为 1–10 分，最终初筛由 HR 确认。"""

    __tablename__ = "candidate_ai_scores"

    # 评分范围由 AgentCandidateScoreSchema 校验，各维度与综合分均为 1–10 分。
    work_experience_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="工作经历与岗位要求的匹配评分，1–10 分"
    )
    technical_skills_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="专业技能与岗位要求的匹配评分，1–10 分"
    )
    soft_skills_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="沟通、协作等软技能的模型评估分，1–10 分"
    )
    educational_background_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="学历、专业等教育背景的岗位匹配评分，1–10 分"
    )
    project_experience_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="项目经验与岗位要求的匹配评分，1–10 分"
    )

    # -------------------------- AI综合结果 --------------------------
    overall_score: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="模型生成的综合匹配评分，1–10 分，用于给出初筛建议"
    )
    summary: Mapped[str] = mapped_column(
        Text, nullable=False, comment="AI 对候选人简历及岗位匹配情况的文字总结"
    )
    strengths: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, comment="模型总结的候选人优势，按字符串列表保存"
    )
    weaknesses: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, comment="模型总结的不足或待核实点，按字符串列表保存"
    )

    # -------------------------- 外键关联 --------------------------
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("candidates.id"),
        unique=True,
        index=True,
        comment="这份 AI 评分建议对应的投递 ID；每个候选人只保留当前评分"
    )

    # -------------------------- ORM关系 --------------------------
    candidate: Mapped["CandidateModel"] = relationship(
        back_populates="ai_score",
        doc="这份评分建议对应的岗位投递，与投递的 ai_score 属性互相访问。",
    )


class ResumeModel(BaseModel):
    """保存简历原件的 OSS 文件名及上传来源，实际文件内容不存入数据库。"""

    __tablename__ = "resumes"

    # 简历文件信息
    file_path: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="简历原件的 OSS 对象文件名，不含桶名及统一对象前缀"
    )

    # 外键关联
    uploader_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), comment="上传员工，候选人自行投递时为空"
    )

    # ORM 关系映射
    uploader: Mapped["UserModel | None"] = relationship(
        doc="多对一：上传该简历的内部员工；候选人自行上传时不存在。"
    )

    candidate: Mapped["CandidateModel"] = relationship(
        back_populates="resume",
        doc="该简历关联的投递对象，尚未录入投递时不存在。",
    )


if TYPE_CHECKING:
    from models.organization.position import PositionModel
