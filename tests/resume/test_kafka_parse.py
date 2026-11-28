"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : Kafka 简历解析架构测试。
@description : 验证解析消息边界、Kafka 认证配置和解析任务表注册。
@highlights : 不连接真实 Kafka、OSS 或模型服务，覆盖纯数据契约。
@problem : Worker 的数据库锁和外部服务重试需要集成环境验证。
"""

import unittest

from models import Base
from schemas.resume.document_schema import ResumeParseMessage
from settings import settings


class ResumeParseArchitectureTests(unittest.TestCase):
    """验证简历解析 Kafka 数据契约。"""

    def test_message_only_contains_file_identity(self) -> None:
        """消息只携带任务、简历和 OSS 对象标识，不携带正文。"""
        message = ResumeParseMessage(
            task_id="task-1",
            resume_id="resume-1",
            file_path="resumes/resume-1.pdf",
            requested_at="2026-01-01T00:00:00+00:00",
        )

        payload = message.model_dump()

        self.assertEqual(payload["file_path"], "resumes/resume-1.pdf")
        self.assertNotIn("text", payload)
        self.assertNotIn("content", payload)
        self.assertEqual(payload["attempt"], 0)

    def test_kafka_uses_sasl_plaintext_scram_sha256(self) -> None:
        """默认认证协议与机制符合部署约定。"""
        self.assertEqual(settings.KAFKA_SECURITY_PROTOCOL, "SASL_PLAINTEXT")
        self.assertEqual(settings.KAFKA_SASL_MECHANISM, "SCRAM-SHA-256")

    def test_parse_tables_are_registered(self) -> None:
        """任务表和 Outbox 表都注册到 ORM 元数据。"""
        self.assertIn("resume_parse_tasks", Base.metadata.tables)
        self.assertIn("resume_parse_outbox", Base.metadata.tables)
