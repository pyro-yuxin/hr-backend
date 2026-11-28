"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析接口数据结构。
@description : 定义解析任务创建和状态查询的响应结构。
@highlights : 状态从 PostgreSQL 读取，结果不依赖 Redis 临时缓存。
@problem : 解析结果需要人工确认，不自动写入候选人表。
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from schemas.candidate.assessment_schema import AgentCandidateSchema


class ResumeParseTaskSchema(BaseModel):
    """返回当前简历解析任务和最新结果。"""

    task_id: str
    resume_id: str
    status: Literal["pending", "queued", "processing", "succeeded", "failed", "dead"]
    deadline: datetime
    attempt: int
    error: str | None = None
    result: AgentCandidateSchema | None = None
