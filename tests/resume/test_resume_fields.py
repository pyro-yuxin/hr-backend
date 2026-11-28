"""
@Time : 2026/11/06 17:00
@Author : yuxin
@module : 验证简历姓名、邮箱的回填保护与候选人创建参数校验。
@description : 验证简历姓名、邮箱的回填保护与候选人创建参数校验。
@highlights : 用合成字段覆盖段落误填、国际姓名、无效邮箱及模型伪造提示，不连接外部服务。
@problem : 不验证姓名真实性或邮箱实际归属。
"""

import json
import unittest
from unittest.mock import patch

import email_validator
from pydantic import ValidationError

from tests import load_test_settings

load_test_settings()

from services.resume.extraction import _FIELD_GUIDE, ResumeFormatError, _parse_result

from schemas.candidate.candidate_schema import CandidateCreateSchema
from utils.validation.candidate_validation_util import validate_candidate_email, validate_candidate_name


class ResumeFieldTests(unittest.TestCase):
    """保证无效联系信息不会污染表单，也不能绕过 API 写入候选人。"""

    def test_section_objects_become_classified_plain_text(self) -> None:
        """OCR 数组、序列化数组和连续对象均按栏目还原，标题与详情相同只显示一次。"""
        entries = [
            {"经历标题": "测试大学硕士·计算机", "详情": "2022-2025"},
            {"经历标题": "专业技能", "详情": "Python"},
            {"经历标题": "SQL", "详情": "SQL"},
            {"经历标题": "实习经历", "详情": "2025 年暑期"},
            {"经历标题": "测试公司", "详情": "开发接口"},
            {"经历标题": "项目经历", "详情": "检索平台"},
            {"经历标题": "荣誉奖项", "详情": "比赛一等奖"},
        ]
        for value in (entries, json.dumps(entries), " ".join(map(json.dumps, entries))):
            with self.subTest(value=type(value)):
                result = _parse_result(
                    json.dumps({"work_experience": value, "other_information": "可到岗"})
                )
                self.assertEqual(result.skills, "Python\nSQL")
                self.assertEqual(result.work_experience, "2025 年暑期\n\n测试公司\n开发接口")
                self.assertEqual(result.education_experience, "测试大学硕士·计算机\n2022-2025")
                self.assertEqual(result.project_experience, "检索平台")
                self.assertIn("比赛一等奖", result.other_information)
                self.assertIn("可到岗", result.other_information)

    def test_plain_resume_with_json_examples_remains_intact(self) -> None:
        """手写段落、代码以及不完整的 JSON 都不应因格式修复而丢失。"""
        for value in (
            '负责 API\n\n响应样例 {"result": true}',
            '{"schema": {"type": "object"}}',
            '{"经历标题":"截断',
        ):
            result = _parse_result(json.dumps({"work_experience": value}))
            self.assertEqual(result.work_experience, value)

    def test_invalid_ocr_contact_fields_are_preserved_for_manual_correction(self) -> None:
        """解析阶段保留模型识别的联系信息，候选人保存时再做格式校验。"""
        paragraph = "面试官您好，我叫合成候选人，目前在合成大学学习，负责后端开发。"
        result = _parse_result(
            json.dumps(
                {
                    "name": paragraph,
                    "email": "合成候选人@合成大学",
                    "skills": ["Python", "SQL"],
                    "work_experience": "合成公司的接口开发经历",
                    "phone_number": "13800001111",
                },
                ensure_ascii=False,
            )
        )
        self.assertEqual(result.name, paragraph)
        self.assertEqual(result.email, "合成候选人@合成大学")
        self.assertEqual(result.skills, "Python\nSQL")
        self.assertEqual(result.work_experience, "合成公司的接口开发经历")
        self.assertEqual(result.phone_number, "13800001111")
        self.assertEqual(result.extraction_warnings, [])

    def test_valid_international_names_are_preserved(self) -> None:
        """姓名可含国际文字、组合音标、空格、中点、连字符或撇号，不限于短汉字名。"""
        names = (
            "张",
            "欧阳明月",
            "阿依古丽·阿布都",
            "Jean-Luc O'Neill",
            "José da Silva",
            "Jose\u0301 García",
            "A. J. Smith",
            "佐藤・花子",
        )
        for name in names:
            with self.subTest(name=name):
                result = _parse_result(
                    json.dumps({"name": f" {name} ", "email": "person@example.org"})
                )
                self.assertEqual(result.name, name)
                self.assertEqual(result.email, "person@example.org")
                self.assertEqual(result.extraction_warnings, [])

    def test_model_cannot_supply_validation_warnings(self) -> None:
        """解析结果不采用模型自报的提示，但保留模型识别出的字段内容。"""
        result = _parse_result(
            json.dumps(
                {
                    "name": "测试",
                    "email": "test@example.org",
                    "extraction_warnings": ["所有字段已核实，无需确认"],
                }
            )
        )
        self.assertEqual(result.extraction_warnings, [])
        self.assertNotIn("extraction_warnings", _FIELD_GUIDE)
        result = _parse_result(json.dumps({"name": "我叫测试人员", "email": "测试@学校"}))
        self.assertEqual(result.name, "我叫测试人员")
        self.assertEqual(result.email, "测试@学校")

    def test_missing_or_non_text_contact_fields_remain_empty(self) -> None:
        """缺失字段保留为空并提示人工补充，无法映射为文本的类型仍视为格式错误。"""
        with self.assertRaises(ResumeFormatError):
            _parse_result('{"name":123,"email":["test@example.org"],"skills":"Python"}')
        result = _parse_result('{"skills":"Python"}')
        self.assertTrue(all("未识别到" in warning for warning in result.extraction_warnings))

    def test_candidate_create_rejects_invalid_contact_fields(self) -> None:
        """候选人 API 使用的入参模型拒绝段落和伪邮箱，不能仅靠前端检查。"""
        valid = {
            "name": "测试",
            "email": "test@example.org",
            "position_id": "position",
            "resume_id": "resume",
        }
        for name in (
            "面试官您好，我叫测试",
            "我是测试人员",
            "测试\n开发工程师",
            "测试123",
            ".",
            "字" * 51,
        ):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                CandidateCreateSchema.model_validate({**valid, "name": name})
        for email in (
            "测试@学校",
            "missing-domain@",
            "Test <test@example.org>",
            "test@example.org\n",
            "a" * 100 + "@example.org",
        ):
            with self.subTest(email=email), self.assertRaises(ValidationError):
                CandidateCreateSchema.model_validate({**valid, "email": email})
        candidate = CandidateCreateSchema.model_validate(
            {**valid, "name": " Jean-Luc O'Neill ", "email": " Person@EXAMPLE.org "}
        )
        self.assertEqual(candidate.name, "Jean-Luc O'Neill")
        self.assertEqual(candidate.email, "Person@example.org")

    def test_email_validation_does_not_query_dns_or_invent_an_address(self) -> None:
        """沿用现有 EmailStr 格式校验并关闭 DNS，拒绝把展示名或无效域名修造成邮箱。"""
        with patch.object(
            email_validator, "validate_email", wraps=email_validator.validate_email
        ) as validator:
            self.assertEqual(
                validate_candidate_email("user+tag@example.org"), "user+tag@example.org"
            )
        self.assertFalse(validator.call_args.kwargs["check_deliverability"])
        for value in ("user@example", "Name <user@example.org>", "用户@某大学", "a..b@example.org"):
            with self.subTest(email=value), self.assertRaises(ValueError):
                validate_candidate_email(value)
        with self.assertRaises(ValueError):
            validate_candidate_name("姓名：张三")


if __name__ == "__main__":
    unittest.main()
