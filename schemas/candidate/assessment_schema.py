"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 定义简历提取和候选人评分的数据结构。
@highlights : 约束模型输出字段与评分结果。
@problem : 无。
"""

from pydantic import BaseModel, ConfigDict, Field

from models.candidate.model import GenderEnum
from schemas.resume.sections_schema import ResumeSectionsSchema


class AgentCandidateSchema(ResumeSectionsSchema):
    name: str | None = Field(
        None, description="候选人姓名，只填姓名本身；不要填写称呼、自我介绍或整段正文"
    )
    gender: GenderEnum = Field(GenderEnum.UNKNOWN, description="候选人性别")
    birthday: str | None = Field(
        None, description="候选人出生日期，如果只有年份，那么就把日期设置为1月1日"
    )
    email: str | None = Field(
        None, description="候选人的完整邮箱地址；没有明确有效邮箱时填 null，不得拼接姓名或学校"
    )
    phone_number: str | None = Field(None, description="候选人电话")
    extraction_warnings: list[str] = Field(default_factory=list, description="服务端字段校验提示")

    model_config = ConfigDict(from_attributes=True)


class AgentCandidateScoreSchema(BaseModel):
    """单份投递的岗位匹配评分建议，各维度和综合分均为 1 至 10 的整数。"""

    work_experience_score: int = Field(..., description="工作经验匹配度得分", ge=1, le=10)
    technical_skills_score: int = Field(..., description="技术技能匹配度得分", ge=1, le=10)
    soft_skills_score: int = Field(..., description="软技能潜力得分", ge=1, le=10)
    educational_background_score: int = Field(..., description="教育背景得分", ge=1, le=10)
    project_experience_score: int = Field(..., description="项目经验匹配度得分", ge=1, le=10)
    overall_score: int = Field(..., description="总分", ge=1, le=10)
    summary: str = Field(..., description="总结")
    strengths: list[str] = Field(..., description="优点")
    weaknesses: list[str] = Field(..., description="缺点")
