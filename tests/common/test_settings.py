"""
@Time : 2026/11/04 10:00
@Author : yuxin
@description : 核对应用的文件配置来源和解析行为。
@highlights : 故意设置冲突的系统变量，验证覆盖、漏配、密码插值和 JSON 列表。
@problem : 无
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values
from pydantic import ValidationError

from tests import TEST_ENV_FILE, load_test_settings

load_test_settings()
from settings import Settings


class SettingsTests(unittest.TestCase):
    """保证所有部署参数仅由传入文件及程序默认值决定。"""

    def test_assistant_text_and_list_limits_are_configurable(self) -> None:
        """助手字符与数量限制可独立覆盖，非法值在启动时被拒绝。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        fields = {
            "ASSISTANT_REPLY_MAX_CHARS": (50000, 100000),
            "ASSISTANT_TASK_MAX_CHARS": (10000, 100000),
            "ASSISTANT_CANDIDATE_FIELD_MAX_CHARS": (3000, 20000),
            "ASSISTANT_POSITION_REQUIREMENTS_MAX_CHARS": (6000, 50000),
            "ASSISTANT_POSITION_SEARCH_LIMIT": (20, 100),
            "ASSISTANT_CONVERSATION_LIST_LIMIT": (50, 200),
            "ASSISTANT_PLAN_LIST_LIMIT": (60, 200),
        }
        defaults = Settings.model_validate(values)
        for key, (default, maximum) in fields.items():
            with self.subTest(key=key):
                self.assertEqual(getattr(defaults, key), default)
                self.assertTrue(Settings.model_fields[key].description)
                self.assertEqual(getattr(Settings.model_validate(values | {key: "3"}), key), 3)
                for invalid in ("0", "-1", "1.5", str(maximum + 1)):
                    with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                        Settings.model_validate(values | {key: invalid})

    def test_model_providers_are_independently_configurable(self) -> None:
        """各业务模型可独立选择供应商，未知供应商在配置加载时被拒绝。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        defaults = Settings.model_validate(values)
        for key in (
            "ASSISTANT_MODEL_PROVIDER",
            "CANDIDATE_MODEL_PROVIDER",
            "CANDIDATE_SCORE_MODEL_PROVIDER",
            "RESUME_OCR_MODEL_PROVIDER",
        ):
            with self.subTest(key=key):
                self.assertEqual(getattr(defaults, key), "dashscope")
                for provider in ("openai", "anthropic"):
                    self.assertEqual(
                        getattr(Settings.model_validate(values | {key: provider}), key),
                        provider,
                    )
                with self.assertRaises(ValidationError):
                    Settings.model_validate(values | {key: "unknown"})

    def test_model_base_urls_are_configurable(self) -> None:
        """各供应商地址从统一 LLM 配置读取，不依赖模型工厂内的固定值。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        config = Settings.model_validate(
            values | {"DASHSCOPE_BASE_URL": "https://dashscope.test/v1"}
        )
        self.assertEqual(config.DASHSCOPE_BASE_URL, "https://dashscope.test/v1")

    def test_assistant_plan_budget_scales_with_actions_and_stops_at_cap(self) -> None:
        """按实际动作数计算清单预算，校验封顶以及领取一项动作的最小余量。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        config = Settings.model_validate(
            values
            | {
                "ASSISTANT_TURN_TIMEOUT": 9,
                "ASSISTANT_PLAN_BASE_SECONDS": 2,
                "ASSISTANT_PLAN_SECONDS_PER_ACTION": 3,
                "ASSISTANT_PLAN_MAX_TIMEOUT": 10,
            }
        )
        self.assertEqual([config.plan_timeout(n) for n in (1, 2, 3, 5)], [5, 8, 10, 10])
        with self.assertRaises(ValidationError):
            Settings.model_validate(
                values
                | {
                    "ASSISTANT_PLAN_SECONDS_PER_ACTION": 5,
                    "ASSISTANT_PLAN_MAX_TIMEOUT": 5,
                }
            )

    def test_assistant_summary_budgets(self) -> None:
        """阈值必须留出近期原文和摘要的空间，检查点池必须有连接。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        for overrides in (
            {"ASSISTANT_SUMMARY_TRIGGER_TOKENS": 8000, "ASSISTANT_SUMMARY_KEEP_TOKENS": 6000},
            {"ASSISTANT_CHECKPOINT_CONNECTIONS": 0},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                Settings.model_validate(values | overrides)

    def test_score_worker_concurrency_is_independent_of_request_capacity(self) -> None:
        """评分协程默认两个，与请求名额独立配置并拒绝无效或过大的数量。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        values.pop("CANDIDATE_SCORE_CONCURRENCY", None)
        self.assertEqual(Settings.model_validate(values).CANDIDATE_SCORE_CONCURRENCY, 2)
        configured = Settings.model_validate(
            values
            | {
                "RECRUITING_JOB_LIMIT": "1",
                "CANDIDATE_SCORE_CONCURRENCY": "3",
            }
        )
        self.assertEqual(configured.RECRUITING_JOB_LIMIT, 1)
        self.assertEqual(configured.CANDIDATE_SCORE_CONCURRENCY, 3)
        for invalid in ("0", "-1", "33", "1.5"):
            with self.subTest(value=invalid), self.assertRaises(ValidationError):
                Settings.model_validate(values | {"CANDIDATE_SCORE_CONCURRENCY": invalid})

    def test_jwt_issuer_defaults_and_override(self) -> None:
        """JWT 签发者有明确默认值，支持配置覆盖并拒绝空标识。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        values.pop("JWT_ISSUER", None)
        self.assertEqual(Settings.model_validate(values).JWT_ISSUER, "hr-system")
        self.assertEqual(
            Settings.model_validate(values | {"JWT_ISSUER": "hr-test"}).JWT_ISSUER, "hr-test"
        )
        with self.assertRaises(ValidationError):
            Settings.model_validate(values | {"JWT_ISSUER": ""})

    def test_email_agent_budgets_are_validated(self) -> None:
        """邮件并发、池容量、总超时与摘要阈值集中校验，错误配置无法启动。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        config = Settings.model_validate(values)
        self.assertEqual(config.EMAIL_REPLY_CONCURRENCY, 4)
        self.assertEqual(config.EMAIL_REPLY_SUMMARY_TRIGGER_TOKENS, 50000)
        self.assertEqual(config.EMAIL_REPLY_SUMMARY_KEEP_TOKENS, 10000)
        self.assertEqual(config.EMAIL_REPLY_MAX_BODY_CHARS, 32000)
        self.assertEqual(config.EMAIL_REPLY_BATCH_SIZE, 20)
        self.assertEqual(config.EMAIL_REPLY_UID_WINDOW, 1000)
        for key in (
            "EMAIL_REPLY_MAX_BODY_CHARS",
            "EMAIL_REPLY_BATCH_SIZE",
            "EMAIL_REPLY_UID_WINDOW",
            "EMAIL_REPLY_HTTP_CONNECTIONS",
            "EMAIL_REPLY_CHECKPOINT_CONNECTIONS",
            "EMAIL_REPLY_TASK_TIMEOUT",
            "EMAIL_REPLY_RECURSION_LIMIT",
        ):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                Settings.model_validate({**values, key: 0})
        with self.assertRaises(ValidationError):
            Settings.model_validate(
                {
                    **values,
                    "EMAIL_REPLY_SUMMARY_TRIGGER_TOKENS": 10000,
                    "EMAIL_REPLY_SUMMARY_KEEP_TOKENS": 10000,
                }
            )

    def test_only_file_values_and_defaults_are_used(self) -> None:
        """系统参数不能覆盖 .env、填补可选项或参与密码插值。"""
        base = TEST_ENV_FILE.read_text(encoding="utf-8")
        with tempfile.NamedTemporaryFile(
            dir=Path(__file__).parent, suffix=".env", delete=False
        ) as temp:
            path = Path(temp.name)
        self.addCleanup(path.unlink, missing_ok=True)
        with patch.dict(
            os.environ,
            {
                "DB_HOST": "system-host",
                "REDIS_PORT": "9999",
                "UNRELATED_SECRET": "system-secret",
                "DASHSCOPE_API_KEY": "system-key",
                "HR_SEED_ADMIN_EMAIL": "os@example.org",
                "OSS_REGION": "system-region",
                "OSS_ACCESS_KEY_SECRET": "system-oss-secret",
            },
        ):
            path.write_text(
                base + "\nREDIS_PASSWORD=literal${UNRELATED_SECRET}\n"
                'CORS_ORIGINS=["https://hr.example.org"]\n',
                encoding="utf-8-sig",
            )
            config = Settings.from_env_file(path)
            self.assertEqual(config.DB_HOST, "localhost")
            self.assertEqual(config.DASHSCOPE_API_KEY, "test")
            self.assertEqual(config.REDIS_PORT, 6379)
            self.assertIsNone(config.HR_SEED_ADMIN_EMAIL)
            self.assertFalse(config.oss_configured)
            self.assertEqual(config.OSS_REGION, "")
            self.assertEqual(config.OSS_ACCESS_KEY_SECRET.get_secret_value(), "")
            self.assertEqual(config.REDIS_PASSWORD.get_secret_value(), "literal${UNRELATED_SECRET}")
            self.assertEqual(config.CORS_ORIGINS, ["https://hr.example.org"])
            path.write_text(
                base.replace("DASHSCOPE_API_KEY=test", "DASHSCOPE_API_KEY="), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValidationError, "DASHSCOPE_API_KEY"):
                Settings.from_env_file(path)
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                Settings.from_env_file(path)

    def test_candidate_page_and_detail_limits_are_independent(self) -> None:
        """分页和详情配置分别覆盖且独立校验，仅保留当前参数。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        defaults = Settings.model_validate(values)
        self.assertEqual(defaults.ASSISTANT_CANDIDATE_PAGE_SIZE, 10)
        self.assertEqual(defaults.ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE, 10)
        self.assertEqual(defaults.ASSISTANT_MAX_CANDIDATE_CARDS, 100)
        values.update(ASSISTANT_CANDIDATE_PAGE_SIZE="3", ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE="2")
        config = Settings.model_validate(values)
        self.assertEqual(config.ASSISTANT_CANDIDATE_PAGE_SIZE, 3)
        self.assertEqual(config.ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE, 2)
        for key, invalid in (
            ("ASSISTANT_CANDIDATE_PAGE_SIZE", "0"),
            ("ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE", "31"),
            ("ASSISTANT_MAX_CANDIDATE_CARDS", "0"),
        ):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                Settings.model_validate({**values, key: invalid})

    def test_mail_identity_and_worker_credentials_must_be_explicit(self) -> None:
        """邀请发件地址和面试邮箱必须分别配置，缺项不能借用其他邮箱参数。"""
        values = dotenv_values(TEST_ENV_FILE, interpolate=False)
        for missing in ("MAIL_FROM", "EMAIL_BOT_EMAIL", "EMAIL_BOT_PASSWORD"):
            with self.subTest(missing=missing):
                incomplete = {key: value for key, value in values.items() if key != missing}
                with self.assertRaisesRegex(ValidationError, missing):
                    Settings.model_validate(incomplete)

    def test_candidate_score_threshold_defaults_and_range(self) -> None:
        """评分阈值默认保持为五分，支持 .env 整数覆盖并拒绝超出评分范围或非整数值。"""
        values = dict(dotenv_values(TEST_ENV_FILE, interpolate=False))
        self.assertEqual(Settings.model_validate(values).CANDIDATE_SCORE_THRESHOLD, 5)
        for threshold in ("1", "7", "10"):
            with self.subTest(threshold=threshold):
                config = Settings.model_validate({**values, "CANDIDATE_SCORE_THRESHOLD": threshold})
                self.assertEqual(config.CANDIDATE_SCORE_THRESHOLD, int(threshold))
        for threshold in ("0", "11", "5.5"):
            with self.subTest(threshold=threshold), self.assertRaises(ValidationError):
                Settings.model_validate({**values, "CANDIDATE_SCORE_THRESHOLD": threshold})
