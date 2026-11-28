"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分任务数据结构。
@description : 定义 Kafka 评分消息及评分任务状态。
@highlights : Kafka 消息只携带任务和候选人标识，不携带简历正文或结构化内容。
@problem : 评分结果只保存当前版本，人工补算会更新同一份当前结果。
"""

import enum
from datetime import datetime

from pydantic import BaseModel


class CandidateScoreProgressState(str, enum.Enum):
    """表示接口返回的候选人评分进度。"""

    PENDING = "pending"
    RUNNING = "running"
    FAILED = "failed"
    COMPLETED = "completed"
    SKIPPED = "skipped"


class CandidateScoreMessage(BaseModel):
    """表示 Kafka 中的候选人评分消息。"""

    task_id: str
    candidate_id: str
    resume_id: str
    requested_at: datetime
    attempt: int = 0
