"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 候选人评分 Kafka 架构测试。
@description : 验证评分消息只传标识，以及评分任务和 Outbox 表已注册。
@highlights : 不连接真实 Kafka、数据库或模型服务。
@problem : Worker 的租约、重试和数据库事务需要集成环境验证。
"""

import unittest

from models import Base
from schemas.candidate.score_task_schema import CandidateScoreMessage


class CandidateScoreKafkaTests(unittest.TestCase):
    """验证候选人评分消息契约。"""

    def test_message_contains_only_identifiers(self) -> None:
        """评分消息不携带候选人履历正文。"""
        message = CandidateScoreMessage(
            task_id="task-1",
            candidate_id="candidate-1",
            resume_id="resume-1",
            requested_at="2026-01-01T00:00:00+00:00",
        )

        payload = message.model_dump()

        self.assertEqual(payload["candidate_id"], "candidate-1")
        self.assertNotIn("candidate", payload)
        self.assertNotIn("content", payload)

    def test_score_tables_are_registered(self) -> None:
        """评分任务表和 Outbox 表已注册到 ORM 元数据。"""
        self.assertIn("candidate_score_tasks", Base.metadata.tables)
        self.assertIn("candidate_score_outbox", Base.metadata.tables)
