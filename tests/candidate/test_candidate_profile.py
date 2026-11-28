"""
@Time : 2026/11/06 17:10
@Author : yuxin
@description : 回归候选人资料更正入口的权限与字段约束。
@highlights : 通过真实 HTTP 路由和隔离 SQLite 数据验证修改范围，不连接外部服务。
@problem : SQLite 不模拟 PostgreSQL 行锁。
"""

import unittest

from tests import load_test_settings

load_test_settings()

from tests.recruitment import test_access as access_fixture


class CandidateProfileTests(unittest.IsolatedAsyncioTestCase):
    """确保资料编辑只能影响 HR 管辖投递的基础字段。"""

    asyncSetUp = access_fixture.AccessTests.asyncSetUp
    sign_in = access_fixture.AccessTests.sign_in

    async def test_highest_education_survives_entry_and_reload(self) -> None:
        """从实际表单入口录入最高学历，重新查询投递后仍可读取；旧记录允许为空。"""
        self.sign_in("hr")
        file = {"file": ("cv.pdf", self.storage.objects["a.pdf"], "application/pdf")}
        upload = await self.http.post("/candidate/resume/upload", files=file)
        self.assertEqual(upload.status_code, 200, upload.text)
        resume_id = upload.json()["resume"]["id"]
        result = await self.http.post(
            "/candidate/create",
            json={
                "name": "林小测",
                "email": "edu@example.org",
                "position_id": "a",
                "resume_id": resume_id,
                "highest_education": "硕士",
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        rows = (await self.http.get("/candidate/list")).json()["candidates"]
        self.assertEqual(
            next(row for row in rows if row["resume"]["id"] == resume_id)["highest_education"],
            "硕士",
        )
        self.assertIsNone(next(row for row in rows if row["id"] == "a")["highest_education"])

    async def test_profile_edit_preserves_application_and_mail_routing(self) -> None:
        """允许更正基础资料，保持邮箱、简历、职位和流程状态不变。"""
        self.sign_in("hr")
        before = (await self.http.get("/candidate/list")).json()["candidates"]
        original = next(item for item in before if item["id"] == "a")
        result = await self.http.patch(
            "/candidate/a/profile",
            json={
                "name": " 林小测 ",
                "gender": "未知",
                "birthday": "",
                "phone_number": "13800000000",
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        candidates = (await self.http.get("/candidate/list")).json()["candidates"]
        updated = next(item for item in candidates if item["id"] == "a")
        self.assertEqual(updated["name"], "林小测")
        self.assertIsNone(updated["birthday"])
        self.assertEqual(updated["phone_number"], "13800000000")
        for field in ("email", "position", "resume", "status"):
            self.assertEqual(updated[field], original[field])
        self.assertEqual(next(item for item in candidates if item["id"] == "c")["name"], "c")

    async def test_profile_scope_rejects_interviewers_and_other_departments(self) -> None:
        """已分配面试官也不能改资料，跨部门 HR 返回 404；超管可以更正。"""
        data = {"name": "林小测"}
        self.sign_in("assigned")
        self.assertEqual(
            (await self.http.patch("/candidate/a/profile", json=data)).status_code, 403
        )
        self.sign_in("hr")
        self.assertEqual(
            (await self.http.patch("/candidate/b/profile", json=data)).status_code, 404
        )
        self.sign_in("admin")
        self.assertEqual(
            (await self.http.patch("/candidate/b/profile", json=data)).status_code, 200
        )

    async def test_invalid_and_uneditable_fields_are_rejected_without_changes(self) -> None:
        """拒绝段落姓名、超长电话及绕过入口改状态、邮箱或职位的请求。"""
        self.sign_in("hr")
        for fields in (
            {"name": "面试官您好，我叫林小测"},
            {"name": ""},
            {"phone_number": "1" * 21},
            {"email": "new@example.org"},
            {"position_id": "b"},
            {"status": "已入职"},
        ):
            with self.subTest(fields=fields):
                result = await self.http.patch(
                    "/candidate/a/profile", json={"name": "林小测", **fields}
                )
                self.assertEqual(result.status_code, 422, result.text)
        candidates = (await self.http.get("/candidate/list")).json()["candidates"]
        self.assertEqual(next(item for item in candidates if item["id"] == "a")["name"], "a")
