"""
@Time : 2026/11/06 18:00
@Author : yuxin
@description : 验证个人资料、员工管理、密码变更和账号删除的 API 行为。
@highlights : 使用真实 JWT 与密码哈希，通过内存 SQLite 验证权限、冲突回滚及旧会话失效。
@problem : SQLite 不模拟 PostgreSQL 行锁，跨进程竞争仍由生产数据库锁和外键保障。
"""

import unittest
from unittest.mock import AsyncMock

import httpx
import jwt
from fastapi import Depends, FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import auth_refresh_dependency
from models import Base
from models.assistant.model import AssistantConversation
from models.candidate.model import CandidateModel, ResumeModel
from models.interview.model import InterviewModel
from models.organization.position import PositionModel
from models.user.model import (
    DepartmentModel,
    DingdingUserModel,
    UserModel,
    UserStatus,
    password_hasher,
)
from router.organization.departments import router as department_router
from router.user.routes import router
from schemas.common.cache_schema import InviteInfoSchema
from services.common.cache import HRCache
from services.user.auth import AuthHandler
from tests.assistant.test_assistant import SQLiteSession


class UserAccountTests(unittest.IsolatedAsyncioTestCase):
    """通过 HTTP 路由验证普通员工和管理员各自能修改的资料。"""

    async def test_used_registration_invite_cannot_restore_deleted_user(self) -> None:
        """校验失败不消费邀请；即使重试者已读到旧邀请，也不能在删号后重建账号。"""
        invitation = InviteInfoSchema(
            email="new@example.org",
            department_id="tech",
            invite_code="123456",
            is_hr=True,
            managed_department_ids=["tech"],
        )
        cache = self.app.state.cache = AsyncMock(spec=HRCache)
        cache.get_invite_info.return_value = invitation
        cache.consume_invite.side_effect = [True, False]
        form = dict(
            email=invitation.email,
            invite_code=invitation.invite_code,
            username="newuser",
            realname="测试员工",
            password=self.password,
        )
        self.assertEqual(
            (await self.http.post("/user/register", json=form | {"username": "staff"})).status_code,
            409,
        )
        cache.consume_invite.assert_not_awaited()
        self.assertEqual((await self.http.post("/user/register", json=form)).status_code, 200)
        with self.db.begin():
            user_id = self.db.query(UserModel).filter_by(email=invitation.email).one().id
        self.sign_in("admin")
        self.assertEqual((await self.http.delete(f"/user/hr/{user_id}/grant")).status_code, 200)
        self.assertEqual((await self.http.delete(f"/user/{user_id}")).status_code, 200)
        self.assertEqual((await self.http.post("/user/register", json=form)).status_code, 400)
        with self.db.begin():
            self.assertIsNone(self.db.query(UserModel).filter_by(email=invitation.email).first())

    @classmethod
    def setUpClass(cls) -> None:
        """为合成账号计算一次真实密码哈希，减少重复测试成本。"""
        cls.password = "synthetic-old-password"
        cls.password_hash = password_hasher.hash(cls.password)

    async def asyncSetUp(self) -> None:
        """创建本测试独立的用户与部门，不访问真实数据库或外部服务。"""
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.db = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.db.close)
        with self.db.begin():
            self.db.add_all([DepartmentModel(id=key, name=key) for key in ("tech", "sales")])
            for role in ("admin", "staff", "other", "hr"):
                self.db.add(
                    UserModel(
                        id=role,
                        username=role,
                        realname=role,
                        email=f"{role}@example.org",
                        _password=self.password_hash,
                        department_id="tech",
                        is_superuser=role == "admin",
                        is_hr=role == "hr",
                        is_hiring_manager=role == "staff",
                    )
                )
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.include_router(department_router)
        self.app.dependency_overrides[get_session_instance] = lambda: SQLiteSession(self.db)

        @self.app.get("/test-refresh")
        async def refresh_identity(user_id: str = Depends(auth_refresh_dependency)):
            return {"user_id": user_id}

        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.http.aclose)
        self.sign_in("staff")

    def sign_in(self, user_id: str) -> dict[str, str]:
        """签发与本测试用户密码版本一致的令牌，并作为后续请求的身份。"""
        tokens = AuthHandler().encode_login_token(user_id, self.password_hash)
        self.http.headers["Authorization"] = f"Bearer {tokens['access_token']}"
        return tokens

    async def test_profile_is_current_and_only_allowed_fields_can_change(self) -> None:
        """本人编辑资料后立即可读，敏感字段及空更新不会偷偷生效。"""
        result = await self.http.patch(
            "/user/me",
            json={
                "username": "  new_name  ",
                "realname": "林小测",
                "phone_number": "+8613812345678",
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["username"], "new_name")
        self.assertNotIn("password", result.json())
        for payload in (
            {},
            {"username": None},
            {"realname": "   "},
            {"username": "bad\nname"},
            {"phone_number": "abc"},
            {"email": "new@example.org"},
            {"is_hr": True},
            {"department_id": "sales"},
        ):
            self.assertEqual(
                (await self.http.patch("/user/me", json=payload)).status_code, 422, payload
            )
        self.assertEqual(
            (await self.http.patch("/user/me", json={"phone_number": ""})).json()["phone_number"],
            None,
        )
        self.assertEqual((await self.http.get("/user/me")).json()["realname"], "林小测")
        with self.db.begin():
            self.db.get(UserModel, "staff").department = None
        self.assertIsNone((await self.http.get("/user/me")).json()["department"])

    async def test_unique_conflicts_rollback_all_changes(self) -> None:
        """唯一用户名和手机号冲突时返回 409，同时回滚同请求其他资料。"""
        with self.db.begin():
            self.db.get(UserModel, "other").phone_number = "13812345678"
        for changes in ({"username": "other"}, {"phone_number": "13812345678"}):
            response = await self.http.patch("/user/me", json=changes | {"realname": "不应保存"})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual((await self.http.get("/user/me")).json()["realname"], "staff")

    async def test_admin_profile_edit_respects_role_and_department(self) -> None:
        """普通员工不能编辑别人，管理员仅可编辑白名单资料和有效部门。"""
        payload = {"username": "edited", "department_id": "sales"}
        self.assertEqual(
            (await self.http.patch("/user/other/profile", json=payload)).status_code, 403
        )
        self.sign_in("admin")
        self.assertEqual(
            (
                await self.http.patch("/user/other/profile", json={"department_id": "missing"})
            ).status_code,
            400,
        )
        self.assertEqual(
            (
                await self.http.patch("/user/other/profile", json={"department_id": None})
            ).status_code,
            422,
        )
        self.assertEqual(
            (await self.http.patch("/user/missing/profile", json=payload)).status_code, 404
        )
        response = await self.http.patch("/user/other/profile", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["department"]["id"], "sales")
        self.assertEqual(response.json()["username"], "edited")
        self.assertFalse(response.json()["is_superuser"])
        self.assertEqual(
            (await self.http.patch("/user/other/profile", json={"is_superuser": True})).status_code,
            422,
        )

    async def test_personnel_members_and_heads_have_distinct_organization_permissions(self) -> None:
        """人事部更名后仍能维护员工；任免、负责人调岗与管理员专属操作分别鉴权。"""
        with self.db.begin():
            self.db.add(DepartmentModel(id="personnel", name="组织与人事部", is_personnel=True))
            self.db.get(UserModel, "staff").department_id = "personnel"
            self.db.get(UserModel, "staff").is_hr = True
            self.db.get(UserModel, "staff").is_hiring_manager = False
            self.db.get(UserModel, "other").is_hiring_manager = True
        me = (await self.http.get("/user/me")).json()
        self.assertTrue(me["can_manage_employee_profiles"])
        self.assertFalse(me["can_assign_department_heads"])
        for path in ("/user/list", "/department/list", "/user/hr/list"):
            self.assertEqual((await self.http.get(path)).status_code, 200, path)
        options = await self.http.get("/user/department/list?employee_management=true")
        self.assertEqual(
            {d["id"] for d in options.json()["departments"]}, {"tech", "sales", "personnel"}
        )
        self.assertEqual(
            (
                await self.http.patch(
                    "/user/hr/profile", json={"realname": "新姓名", "department_id": "sales"}
                )
            ).status_code,
            200,
        )
        for path, data in (
            ("/user/hr/profile", {"is_hiring_manager": True}),
            ("/user/other/profile", {"department_id": "sales"}),
            ("/user/admin/profile", {"realname": "越权修改"}),
        ):
            self.assertEqual((await self.http.patch(path, json=data)).status_code, 403)
        self.assertEqual(
            (await self.http.post("/department", json={"name": "未授权"})).status_code, 403
        )
        self.assertEqual((await self.http.delete("/user/hr/hr/grant")).status_code, 403)
        self.sign_in("hr")
        for path in (
            "/user/list",
            "/department/list",
            "/user/hr/list",
            "/user/department/list?employee_management=true",
        ):
            self.assertEqual((await self.http.get(path)).status_code, 403, path)
        self.sign_in("admin")
        self.assertEqual(
            (
                await self.http.patch("/user/staff/profile", json={"is_hiring_manager": True})
            ).status_code,
            200,
        )
        self.sign_in("staff")
        self.assertTrue((await self.http.get("/user/me")).json()["can_assign_department_heads"])
        self.assertEqual(
            (
                await self.http.patch("/user/hr/profile", json={"is_hiring_manager": True})
            ).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.http.patch(
                    "/user/other/profile",
                    json={"department_id": "sales", "is_hiring_manager": False},
                )
            ).status_code,
            200,
        )
        self.sign_in("admin")
        self.assertEqual(
            (
                await self.http.patch("/user/staff/profile", json={"department_id": "tech"})
            ).status_code,
            200,
        )
        self.sign_in("staff")
        self.assertEqual((await self.http.get("/user/hr/list")).status_code, 403)

    async def test_password_validation_does_not_mutate_account(self) -> None:
        """旧密码错误、弱长度或新旧一致均不改变密码和现有会话。"""
        for old, new, status in (
            ("wrong", "synthetic-new-password", 400),
            (self.password, "short", 422),
            (self.password, self.password, 422),
            (self.password, " " * 8, 422),
        ):
            result = await self.http.post(
                "/user/me/password", json={"old_password": old, "new_password": new}
            )
            self.assertEqual(result.status_code, status, result.text)
            self.assertEqual((await self.http.get("/user/me")).status_code, 200)

    async def test_password_change_revokes_access_and_refresh_then_new_login_works(self) -> None:
        """成功改密后旧访问/刷新令牌均失效，只有新密码能重新登录。"""
        old = self.sign_in("staff")
        claims = jwt.decode(old["access_token"], options={"verify_signature": False})
        self.assertNotIn(self.password_hash, str(claims))
        result = await self.http.post(
            "/user/me/password",
            json={"old_password": self.password, "new_password": "synthetic-new-password"},
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.http.get("/user/me")).status_code, 401)
        self.assertEqual(
            (
                await self.http.get(
                    "/test-refresh", headers={"Authorization": f"Bearer {old['refresh_token']}"}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.http.post(
                    "/user/login", json={"email": "staff@example.org", "password": self.password}
                )
            ).status_code,
            400,
        )
        login = await self.http.post(
            "/user/login", json={"email": "staff@example.org", "password": "synthetic-new-password"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.http.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        self.assertEqual((await self.http.get("/user/me")).status_code, 200)
        self.assertEqual(
            (
                await self.http.get(
                    "/test-refresh",
                    headers={"Authorization": f"Bearer {login.json()['refresh_token']}"},
                )
            ).status_code,
            200,
        )

    async def test_delete_requires_admin_and_preserves_privileged_accounts(self) -> None:
        """只有超管能删除无关联普通账号，不能删除自己、超管或 HR。"""
        self.assertEqual((await self.http.delete("/user/other")).status_code, 403)
        self.sign_in("admin")
        for protected in ("admin", "hr"):
            self.assertEqual((await self.http.delete(f"/user/{protected}")).status_code, 409)
        result = await self.http.delete("/user/other")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.http.delete("/user/other")).status_code, 404)
        self.sign_in("other")
        self.assertEqual((await self.http.get("/user/me")).status_code, 404)

    async def test_delete_preserves_each_kind_of_business_reference(self) -> None:
        """每种账号引用都阻止删除，包括没有候选人的简历与助手聊天。"""
        self.sign_in("admin")
        with self.db.begin():
            self.db.add(
                PositionModel(
                    publication_status="published",
                    interviewer_id="admin",
                    id="position",
                    title="开发",
                    department_id="tech",
                    creator_id="admin",
                    requirements="Python",
                    min_salary=1,
                    max_salary=2,
                )
            )
            self.db.add(ResumeModel(id="resume", file_path="fixture.pdf", uploader_id="admin"))
            self.db.add(
                CandidateModel(
                    id="candidate",
                    name="林小测",
                    email="candidate@example.org",
                    position_id="position",
                    resume_id="resume",
                    creator_id="admin",
                )
            )
        references = {
            "position": lambda key: PositionModel(
                publication_status="published",
                interviewer_id=key,
                title="开发",
                department_id="tech",
                creator_id=key,
                requirements="Python",
                min_salary=1,
                max_salary=2,
            ),
            "candidate": lambda key: CandidateModel(
                name="林小测",
                email="other@example.org",
                position_id="position",
                resume_id="resume",
                creator_id=key,
            ),
            "resume": lambda key: ResumeModel(file_path="other.pdf", uploader_id=key),
            "interview": lambda key: InterviewModel(candidate_id="candidate", interviewer_id=key),
            "dingtalk": lambda key: DingdingUserModel(
                user_id=key, nick=key, union_id=key, open_id=key, mobile="13800000000"
            ),
            "conversation": lambda key: AssistantConversation(owner_id=key),
        }
        for label, make_reference in references.items():
            with self.subTest(reference=label):
                user_id = f"linked-{label}"
                with self.db.begin():
                    self.db.add(
                        UserModel(
                            id=user_id,
                            username=user_id,
                            realname=user_id,
                            email=f"{user_id}@example.org",
                            _password=self.password_hash,
                            department_id="tech",
                        )
                    )
                    self.db.add(make_reference(user_id))
                response = await self.http.delete(f"/user/{user_id}")
                self.assertEqual(response.status_code, 409, response.text)
        with self.db.begin():
            self.db.get(UserModel, "other").managed_departments = [
                self.db.get(DepartmentModel, "tech")
            ]
        self.assertEqual((await self.http.delete("/user/other")).status_code, 409)

    async def test_ordinary_employee_can_login_refresh_and_request_binding(self) -> None:
        """撤下负责人职责后仍可用普通账号登录、刷新令牌及发起钉钉绑定。"""
        tokens = self.sign_in("staff")
        with self.db.begin():
            self.db.get(UserModel, "staff").is_hiring_manager = False
        self.assertEqual((await self.http.get("/user/me")).status_code, 200)
        login = await self.http.post(
            "/user/login", json={"email": "staff@example.org", "password": self.password}
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(
            (
                await self.http.get(
                    "/test-refresh", headers={"Authorization": "Bearer " + tokens["refresh_token"]}
                )
            ).status_code,
            200,
        )
        self.assertEqual((await self.http.get("/user/managers")).status_code, 403)
        self.app.state.cache = AsyncMock(spec=HRCache)
        self.app.state.cache.issue_oauth_state.return_value = "test-state"
        self.assertEqual((await self.http.get("/user/dingtalk/authorize")).status_code, 200)
        self.sign_in("admin")
        self.assertEqual(
            (await self.http.get("/user/list", params={"keyword": "staff"})).json()["total"], 1
        )

    async def test_employee_search_paginates_in_highest_role_order(self) -> None:
        """跨页按最高角色排序，同一员工只出现一次，关键词和部门共同约束总数。"""
        self.sign_in("admin")
        with self.db.begin():
            self.db.get(UserModel, "staff").is_hr = True
            self.db.get(UserModel, "other").phone_number = "13900123456"
        ordered = []
        for page in (1, 2):
            result = (
                await self.http.get(
                    "/user/list",
                    params={"keyword": "EXAMPLE", "department_id": "tech", "size": 2, "page": page},
                )
            ).json()
            self.assertEqual(result["total"], 4)
            ordered.extend(row["id"] for row in result["users"])
        self.assertEqual(ordered, ["admin", "staff", "hr", "other"])
        for term, dept, count in (("123456", "tech", 1), ("staff", "sales", 0), ("%", "tech", 0)):
            self.assertEqual(
                (
                    await self.http.get(
                        "/user/list", params={"keyword": term, "department_id": dept}
                    )
                ).json()["total"],
                count,
            )

    async def test_manager_account_scope_conflict_and_password_reset(self) -> None:
        """仅超管能管理当前负责人；冲突回滚，成功改密使历史令牌失效。"""
        old = self.sign_in("staff")
        path = "/user/managers/staff/account"
        data = {"email": "head@example.org", "new_password": "synthetic-new-password"}
        self.assertEqual((await self.http.get("/user/managers")).status_code, 403)
        self.assertEqual((await self.http.patch(path, json=data)).status_code, 403)
        self.sign_in("admin")
        self.assertEqual(
            [x["id"] for x in (await self.http.get("/user/managers")).json()["users"]], ["staff"]
        )
        self.assertEqual(
            (await self.http.patch("/user/managers/hr/account", json=data)).status_code, 404
        )
        self.assertEqual(
            (await self.http.patch(path, json=data | {"email": "hr@example.org"})).status_code, 409
        )
        self.assertEqual((await self.http.patch(path, json=data)).status_code, 200)
        self.assertEqual(
            (
                await self.http.get(
                    "/user/me", headers={"Authorization": "Bearer " + old["access_token"]}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.http.get(
                    "/test-refresh", headers={"Authorization": "Bearer " + old["refresh_token"]}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.http.post(
                    "/user/login", json={"email": data["email"], "password": data["new_password"]}
                )
            ).status_code,
            200,
        )

    async def test_directory_entry_and_new_manager_credentials(self) -> None:
        """新员工和负责人使用初始密码登录；历史员工档案可由超管开通一次。"""
        self.sign_in("admin")
        entry = {
            "username": "entry",
            "realname": "员工",
            "department_id": "tech",
            "email": "entry@example.org",
        }
        self.assertEqual((await self.http.post("/user/employees", json=entry)).status_code, 422)
        self.assertEqual(
            (
                await self.http.post("/user/employees", json=entry | {"password": self.password})
            ).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.http.post("/user/employees", json=entry | {"password": self.password})
            ).status_code,
            409,
        )
        with self.db.begin():
            self.db.get(UserModel, "other")._password = "!"
        endpoint = "/user/employees/other/activate"
        self.sign_in("staff")
        self.assertEqual(
            (await self.http.post(endpoint, json={"password": self.password})).status_code, 403
        )
        self.sign_in("admin")
        self.assertEqual(
            (await self.http.post(endpoint, json={"password": self.password})).status_code, 200
        )
        self.assertEqual(
            (await self.http.post(endpoint, json={"password": self.password})).status_code, 409
        )
        manager = entry | {
            "username": "head",
            "email": "head@example.org",
            "is_hiring_manager": True,
        }
        self.assertEqual((await self.http.post("/user/employees", json=manager)).status_code, 422)
        self.assertEqual(
            (
                await self.http.post("/user/employees", json=manager | {"password": self.password})
            ).status_code,
            200,
        )
        for email in [entry["email"], manager["email"], "other@example.org"]:
            self.assertEqual(
                (
                    await self.http.post(
                        "/user/login", json={"email": email, "password": self.password}
                    )
                ).status_code,
                200,
            )

    async def test_disabled_account_cannot_read_or_mutate_profile(self) -> None:
        """停用账号即使持有尚未过期的令牌也不能读取或更新资料。"""
        with self.db.begin():
            self.db.get(UserModel, "staff").status = UserStatus.BLOCKED
        self.assertEqual((await self.http.get("/user/me")).status_code, 403)
        self.assertEqual(
            (await self.http.patch("/user/me", json={"username": "blocked"})).status_code, 403
        )

    async def test_department_options_follow_current_role(self) -> None:
        """下拉部门与真实授权保持一致，不把无权管理的部门提供给 HR。"""
        with self.db.begin():
            self.db.get(UserModel, "hr").managed_departments = [
                self.db.get(DepartmentModel, "sales")
            ]
        for role, expected in (
            ("admin", {"tech", "sales"}),
            ("hr", {"sales"}),
            ("staff", {"tech"}),
        ):
            self.sign_in(role)
            response = await self.http.get("/user/department/list")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                {department["id"] for department in response.json()["departments"]}, expected
            )
        with self.db.begin():
            self.db.get(UserModel, "staff").department = None
        self.assertEqual((await self.http.get("/user/department/list")).json()["departments"], [])
