"""
@Time : 2026/11/06 11:00
@Author : yuxin
@description : 回归部门与职位管理的权限、字段校验和关联保护。
@highlights : 使用进程内 API 与开启外键的 SQLite，测试不访问真实数据库。
@problem : SQLite 不模拟 PostgreSQL 行锁，锁的并发行为由 PostgreSQL 外键语义保证。
"""

import unittest
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, selectinload

from tests import load_test_settings

load_test_settings()

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user
from models import Base
from models.candidate.model import CandidateModel, ResumeModel
from models.organization.position import PositionModel
from models.user.model import DepartmentModel, DingdingUserModel, UserModel
from router.organization import departments as department_router
from router.position import routes as position_router


class ManagementSession:
    """将管理 API 使用的会话操作映射到内存 SQLite，保留真实事务行为。"""

    def __init__(self, session: Session):
        self.session = session

    @asynccontextmanager
    async def begin(self):
        with self.session.begin():
            yield

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)

    async def execute(self, statement):
        return self.session.execute(statement)

    async def flush(self):
        self.session.flush()

    def add(self, entity):
        self.session.add(entity)


class ManagementCrudTests(unittest.IsolatedAsyncioTestCase):
    """通过真实路由验证角色隔离、基础编辑及安全删除。"""

    async def asyncSetUp(self):
        self.engine = create_engine("sqlite://")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        departments = {
            name: DepartmentModel(id=name, name=name)
            for name in ("tech", "sales", "empty", "scope")
        }
        self.db.add_all(departments.values())
        self.db.flush()
        self.users = {}
        for role in ("admin", "hr", "employee", "manager", "interviewer", "sales-manager"):
            self.users[role] = UserModel(
                id=role,
                username=role,
                realname=role,
                email=f"{role}@example.org",
                _password="unused",
                department_id="tech" if role in {"manager", "interviewer"} else "sales",
                is_hiring_manager=role in {"manager", "sales-manager"},
                is_superuser=role == "admin",
                is_hr=role in {"hr", "interviewer"},
            )
            self.db.add(self.users[role])
        self.db.add(
            DingdingUserModel(
                user=self.users["interviewer"],
                nick="面试官",
                union_id="interviewer",
                open_id="interviewer",
                mobile="13800000001",
            )
        )
        self.users["hr"].managed_departments = [departments["tech"], departments["scope"]]
        self.db.flush()
        for name, department in (("owned", "tech"), ("outside", "sales"), ("used", "tech")):
            self.db.add(
                PositionModel(
                    publication_status="published",
                    interviewer_id="interviewer" if department == "tech" else "employee",
                    id=name,
                    title=name,
                    requirements="Python",
                    min_salary=10,
                    max_salary=20,
                    department_id=department,
                    creator_id="admin",
                )
            )
        self.db.add(ResumeModel(id="resume", file_path="synthetic.pdf", uploader_id="hr"))
        self.db.flush()
        self.db.add(
            CandidateModel(
                id="candidate",
                name="测试候选人",
                email="candidate@example.org",
                position_id="used",
                resume_id="resume",
                creator_id="hr",
            )
        )
        self.db.commit()
        self.actor = "admin"
        app = FastAPI()
        app.include_router(department_router.router)
        app.include_router(position_router.router)

        async def current_user():
            # 与真实鉴权依赖一样，每个请求在独立事务中重新加载当前员工。
            with self.db.begin():
                return self.db.scalar(
                    select(UserModel)
                    .where(UserModel.id == self.actor)
                    .options(selectinload(UserModel.managed_departments))
                )

        app.dependency_overrides[get_current_user] = current_user
        app.dependency_overrides[get_session_instance] = lambda: ManagementSession(self.db)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test")
        self.addAsyncCleanup(self.http.aclose)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)

    def position_payload(self, **changes):
        """生成有效的招聘条件，用于测试不同的字段与部门组合。"""
        return {
            "title": "后端开发",
            "description": "开发招聘平台",
            "requirements": "Python 和 SQL",
            "min_salary": 10,
            "max_salary": 20,
            "recruitment_count": 2,
            "education": "本科",
            "work_year": 2,
            "is_open": True,
            **changes,
        }

    async def test_position_actions_follow_row_scope_for_hr_who_is_also_manager(self):
        """跨部门双角色可安排本人岗位人员，仅对管辖部门获得 HR 发布维护权限。"""
        self.actor = "hr"
        with self.db.begin():
            self.users["hr"].is_hiring_manager = True
        rows = {p["id"]: p for p in (await self.http.get("/position/list")).json()["positions"]}

        def flags(row):
            return row["can_manage"], row["can_edit"], row["can_assign"]

        self.assertEqual(flags(rows["owned"]), (True, True, False))
        self.assertEqual(flags(rows["outside"]), (False, False, True))
        self.assertEqual(
            (
                await self.http.patch("/position/outside/status", json={"is_open": False})
            ).status_code,
            404,
        )
        with self.db.begin():
            self.db.get(PositionModel, "outside").publication_status = "draft"
        draft = next(
            p
            for p in (await self.http.get("/position/list")).json()["positions"]
            if p["id"] == "outside"
        )
        self.assertEqual(flags(draft), (False, True, True))
        self.assertEqual((await self.http.post("/position/outside/publish")).status_code, 403)

    async def test_department_create_update_list_delete(self):
        response = await self.http.post(
            "/department", json={"name": "  新部门  ", "description": "新职责"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        department_id = response.json()["id"]
        self.assertEqual(response.json()["name"], "新部门")
        response = await self.http.patch(
            f"/department/{department_id}", json={"name": "已更名", "description": None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["name"], "已更名")
        response = await self.http.get("/department/list", params={"size": 2})
        self.assertEqual(len(response.json()["departments"]), 2)
        self.assertEqual(response.json()["total"], 5)
        self.assertEqual((await self.http.delete(f"/department/{department_id}")).status_code, 200)
        self.assertEqual((await self.http.delete(f"/department/{department_id}")).status_code, 404)

    async def test_department_rejects_invalid_duplicate_and_associated_deletion(self):
        for body in ({"name": " "}, {"name": "a" * 101}, {"name": "x", "is_hr": True}):
            self.assertEqual((await self.http.post("/department", json=body)).status_code, 422)
        self.assertEqual(
            (await self.http.post("/department", json={"name": "tech"})).status_code, 409
        )
        for department_id in ("sales", "tech", "scope"):
            response = await self.http.delete(f"/department/{department_id}")
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual((await self.http.delete("/department/empty")).status_code, 200)

    async def test_only_superuser_can_manage_departments(self):
        for actor in ("hr", "employee"):
            self.actor = actor
            for method, path, data in (
                ("GET", "/department/list", None),
                ("POST", "/department", {"name": "forbidden"}),
                ("PATCH", "/department/tech", {"name": "forbidden"}),
                ("DELETE", "/department/empty", None),
            ):
                response = await self.http.request(method, path, json=data)
                self.assertEqual(response.status_code, 403, response.text)

    async def test_position_employee_cannot_write(self):
        self.actor = "employee"
        for method, path, data in (
            (
                "POST",
                "/position/create",
                {**self.position_payload(), "interviewer_id": "interviewer"},
            ),
            ("PUT", "/position/outside", self.position_payload()),
            ("DELETE", "/position/delete/outside", None),
        ):
            self.assertIn(
                (await self.http.request(method, path, json=data)).status_code, (403, 404)
            )
        self.assertEqual((await self.http.get("/position/list")).status_code, 200)

    async def test_manager_submits_request_and_hr_publishes(self):
        """需求提交、面试官确定和发布权限分别由负责人及 HR 承担。"""
        payload = self.position_payload(department_id="tech")
        payload.pop("is_open")
        payload["interviewer_id"] = "interviewer"
        self.actor = "hr"
        self.assertEqual((await self.http.post("/position/create", json=payload)).status_code, 403)
        self.actor = "manager"
        response = await self.http.post("/position/create", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        position = response.json()["position"]
        self.assertEqual(position["publication_status"], "draft")
        self.assertFalse(position["is_open"])
        self.assertNotIn("hiring_manager", position)
        self.assertEqual(position["interviewer"]["id"], "interviewer")
        self.assertEqual(
            (await self.http.post(f"/position/{position['id']}/publish")).status_code, 403
        )
        self.assertEqual(
            (
                await self.http.post("/position/create", json={**payload, "department_id": "sales"})
            ).status_code,
            403,
        )
        self.actor = "hr"
        published = await self.http.post(f"/position/{position['id']}/publish")
        self.assertEqual(published.status_code, 200, published.text)
        self.assertTrue(published.json()["position"]["is_open"])
        self.assertEqual(published.json()["position"]["publisher"]["id"], "hr")
        self.assertEqual(published.json()["position"]["creator"]["id"], "manager")

    async def test_department_transfer_hands_existing_draft_to_current_managers(self) -> None:
        """同部门负责人均可维护旧草稿；申请人调走后失去原部门权限，HR 可核验面试官并发布。"""
        with self.db.begin():
            draft = self.db.get(PositionModel, "owned")
            draft.publication_status = "draft"
            draft.is_open = False
            draft.creator_id = "manager"
            self.users["sales-manager"].department_id = "tech"
        url = "/position/owned/staffing"
        for self.actor in ("manager", "sales-manager"):
            self.assertEqual(
                (await self.http.put(url, json={"interviewer_id": "interviewer"})).status_code, 200
            )
        with self.db.begin():
            self.users["manager"].department_id = "sales"
        self.actor = "manager"
        self.assertEqual(
            (await self.http.put(url, json={"interviewer_id": "interviewer"})).status_code, 403
        )
        self.actor = "sales-manager"
        self.assertEqual(
            (await self.http.put(url, json={"interviewer_id": "interviewer"})).status_code, 200
        )
        self.actor = "hr"
        response = await self.http.post("/position/owned/publish")
        self.assertEqual(response.status_code, 200, response.text)
        position = response.json()["position"]
        self.assertEqual(position["creator"]["id"], "manager")
        self.assertEqual(position["interviewer"]["id"], "interviewer")
        self.assertEqual(position["publisher"]["id"], "hr")

    async def test_staffing_requires_the_manager_and_preserves_existing_assignments(self):
        """HR 不能冒充负责人选人，负责人不得选择离职或跨部门员工。"""
        self.actor = "hr"
        data = {"interviewer_id": "interviewer"}
        self.assertEqual(
            (await self.http.put("/position/used/staffing", json=data)).status_code, 403
        )
        self.actor = "manager"
        rejected = await self.http.put(
            "/position/used/staffing", json={**data, "interviewer_id": "employee"}
        )
        self.assertEqual(rejected.status_code, 400)
        assigned = await self.http.put("/position/used/staffing", json=data)
        self.assertEqual(assigned.status_code, 200, assigned.text)
        members = await self.http.get("/position/members", params={"department_id": "tech"})
        self.assertEqual(members.status_code, 200, members.text)
        self.assertNotIn("email", members.json()["members"][0])
        with self.db.begin():
            self.users["employee"].department_id = "tech"
        self.assertEqual(
            (
                await self.http.put("/position/used/staffing", json={"interviewer_id": "employee"})
            ).status_code,
            400,
        )
        members = await self.http.get("/position/members", params={"department_id": "tech"})
        self.assertNotIn("employee", [member["id"] for member in members.json()["members"]])
        payload = self.position_payload(department_id="tech")
        payload.pop("is_open")
        self.assertEqual(
            (
                await self.http.post(
                    "/position/create", json={**payload, "interviewer_id": "employee"}
                )
            ).status_code,
            400,
        )
        with self.db.begin():
            self.assertEqual(self.db.get(PositionModel, "used").interviewer_id, "interviewer")
            self.db.add(
                DingdingUserModel(
                    user=self.users["employee"],
                    nick="员工",
                    union_id="employee",
                    open_id="employee",
                    mobile="13800000002",
                )
            )
        members = await self.http.get("/position/members", params={"department_id": "tech"})
        self.assertIn("employee", [member["id"] for member in members.json()["members"]])
        self.assertEqual(
            (
                await self.http.put("/position/used/staffing", json={"interviewer_id": "employee"})
            ).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.http.get("/position/members", params={"department_id": "sales"})
            ).status_code,
            403,
        )

    async def test_position_edit_protects_scope_and_immutable_fields(self):
        self.actor = "hr"
        response = await self.http.put(
            "/position/owned", json=self.position_payload(title="已修改", is_open=False)
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["position"]["title"], "已修改")
        self.assertFalse(response.json()["position"]["is_open"])
        self.assertEqual(response.json()["position"]["creator"]["id"], "admin")
        self.assertEqual(
            (await self.http.put("/position/outside", json=self.position_payload())).status_code,
            404,
        )
        self.assertEqual(
            (
                await self.http.put(
                    "/position/owned", json=self.position_payload(department_id="sales")
                )
            ).status_code,
            422,
        )
        self.assertEqual(
            (
                await self.http.put(
                    "/position/owned", json=self.position_payload(creator_id="employee")
                )
            ).status_code,
            422,
        )

    async def test_position_rejects_invalid_conditions(self):
        for changes in (
            {"title": " "},
            {"requirements": " "},
            {"min_salary": 21},
            {"min_salary": -1},
            {"recruitment_count": 0},
            {"work_year": -1},
        ):
            response = await self.http.put("/position/owned", json=self.position_payload(**changes))
            self.assertEqual(response.status_code, 422, response.text)

    async def test_position_edit_preserves_latest_open_status(self) -> None:
        """编辑资料保留其他 HR 最新设置；显式修改状态仍和本次资料修改一起生效。"""
        self.actor = "hr"
        edits = self.position_payload(title="更新职责说明")
        del edits["is_open"]
        for current in (False, True):
            response = await self.http.patch("/position/owned/status", json={"is_open": current})
            self.assertEqual(response.status_code, 200, response.text)
            response = await self.http.put("/position/owned", json=edits)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["position"]["is_open"], current)
            self.assertEqual(response.json()["position"]["title"], edits["title"])

        response = await self.http.put("/position/owned", json={**edits, "is_open": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["position"]["is_open"])

    async def test_position_status_changes_only_open_flag_for_incomplete_position(self):
        """历史职位未填写招聘条件也能关闭，状态接口不接受或覆盖其他字段。"""
        with self.db.begin():
            position = self.db.get(PositionModel, "owned")
            position.title = "服务器上的最新标题"
            position.description = "其他 HR 刚更新的内容"
            position.requirements = ""
            position.min_salary = None
            position.max_salary = None
        self.actor = "hr"
        response = await self.http.patch("/position/owned/status", json={"is_open": False})
        self.assertEqual(response.status_code, 200, response.text)
        position = response.json()["position"]
        self.assertFalse(position["is_open"])
        self.assertEqual(position["title"], "服务器上的最新标题")
        self.assertEqual(position["description"], "其他 HR 刚更新的内容")
        self.assertEqual(position["requirements"], "")
        self.assertIsNone(position["min_salary"])
        self.assertIsNone(position["max_salary"])
        self.assertEqual(
            (
                await self.http.patch(
                    "/position/owned/status", json={"is_open": True, "title": "旧标题"}
                )
            ).status_code,
            422,
        )
        self.assertEqual(
            (
                await self.http.patch("/position/outside/status", json={"is_open": False})
            ).status_code,
            404,
        )
        self.actor = "employee"
        self.assertEqual(
            (
                await self.http.patch("/position/outside/status", json={"is_open": False})
            ).status_code,
            403,
        )

    async def test_position_delete_preserves_applications(self):
        self.actor = "hr"
        self.assertEqual((await self.http.delete("/position/delete/outside")).status_code, 404)
        response = await self.http.delete("/position/delete/used")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual((await self.http.delete("/position/delete/owned")).status_code, 200)
        with self.db.begin():
            self.assertIsNotNone(
                self.db.scalar(select(CandidateModel).where(CandidateModel.id == "candidate"))
            )
            self.assertIsNotNone(
                self.db.scalar(select(PositionModel).where(PositionModel.id == "used"))
            )
            self.assertIsNone(
                self.db.scalar(select(PositionModel).where(PositionModel.id == "owned"))
            )


if __name__ == "__main__":
    unittest.main()
