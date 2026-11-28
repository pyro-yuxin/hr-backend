"""
@Time : 2026/11/03 16:27
@Author : yuxin
@module : 通过实际 API 路由回归员工权限、简历隔离和面试状态更新。
@description : 通过实际 API 路由回归员工权限、简历隔离和面试状态更新。
@highlights : 使用进程内 HTTP、SQLite 数据库与内存 OSS 替身，无需远程服务。
@problem : SQLite 不模拟 PostgreSQL 的行锁；外部钉钉交换在此不执行。
"""

import asyncio
import json
import secrets
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pymupdf
from fastapi import FastAPI
from openai import PermissionDeniedError
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from services.resume.extraction import ResumeReader
from services.resume.preview import ResumePreviewBusy

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user
from models import Base
from models.candidate.model import CandidateModel, ResumeModel
from models.candidate.model import CandidateScoreStateEnum as ScoreState
from models.candidate.model import CandidateStatusEnum as Status
from models.interview.model import (
    InterviewModel,
    InterviewResultEnum,
    InterviewSchedulingStatusEnum,
)
from models.organization.position import PositionModel
from models.user.model import DepartmentModel, DingdingUserModel, UserModel, UserStatus
from router.candidate import routes as candidate_router
from router.dashboard import routes as dashboard_router
from router.position import careers as careers_router
from router.position import routes as position_router
from router.resume import media as media_router
from router.user import routes as user_router
from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.candidate.candidate_schema import CandidateSchema
from schemas.common.cache_schema import InviteInfoSchema
from scripts.bootstrap import init_data
from services.common.cache import HRCache
from services.resume.service import ResumeService
from services.user.auth import AuthHandler
from settings import settings
from tests.resume.test_resume_storage import FakeOssStorage
from utils.documents.word2pdf_util import WordToPdf
from utils.documents.formats_util import DocumentTextError
from utils.storage.oss_util import OssStorageError


class SQLiteSession:
    """将仓储用到的异步 SQLAlchemy 接口交给内存 SQLite Session 执行。"""

    def __init__(self, session: Session):
        self.session = session

    @asynccontextmanager
    async def begin(self):
        with self.session.begin():
            yield

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def execute(self, statement):
        return self.session.execute(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)

    def add(self, entity):
        self.session.add(entity)

    async def flush(self, objects=None):
        self.session.flush(objects)


class AccessTests(unittest.IsolatedAsyncioTestCase):
    """验证授权判断经所有 API 入口、附件与状态更新一致生效。"""

    async def asyncSetUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        departments = [DepartmentModel(id=name, name=name) for name in ("tech", "sales", "support")]
        self.db.add_all(departments)
        for role in ("admin", "hr", "original", "assigned"):
            user = UserModel(
                id=role,
                username=role,
                email=f"{role}@example.org",
                realname=role,
                _password="unused",
                department_id="support" if role in {"original", "assigned"} else "tech",
                is_hiring_manager=role in {"original", "assigned"},
                is_hr=role == "hr",
                is_superuser=role == "admin",
            )
            if role == "hr":
                user.managed_departments = [departments[0]]
            self.db.add(user)
        for name, department in (("a", "tech"), ("b", "sales"), ("c", "tech")):
            self.db.add(
                PositionModel(
                    publication_status="published",
                    interviewer_id="original",
                    id=name,
                    title=name,
                    department_id=department,
                    creator_id="original",
                    requirements="",
                    min_salary=0,
                    max_salary=1,
                )
            )
            self.db.add(ResumeModel(id=name, file_path=f"{name}.pdf", uploader_id="hr"))
            self.db.add(
                CandidateModel(
                    id=name,
                    name=name,
                    email=f"{name}@example.org",
                    position_id=name,
                    resume_id=name,
                    creator_id="hr",
                )
            )
        self.db.add(InterviewModel(candidate_id="a", interviewer_id="assigned"))
        self.db.commit()
        app = FastAPI()
        app.state.recruiting_slots = asyncio.BoundedSemaphore(4)
        self.oauth_http = AsyncMock(spec=httpx.AsyncClient)
        app.state.http_client = self.oauth_http
        self.storage = app.state.oss = FakeOssStorage()
        app.state.resumes = ResumeService(self.oauth_http, self.storage)
        self.addAsyncCleanup(app.state.resumes.preview.aclose)
        self.app = app
        for router in (
            candidate_router.router,
            careers_router.router,
            dashboard_router.router,
            position_router.router,
            user_router.router,
            media_router.router,
        ):
            app.include_router(router)
        self.cache = app.state.cache = AsyncMock(spec=HRCache)
        app.dependency_overrides[get_session_instance] = lambda: SQLiteSession(self.db)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.addAsyncCleanup(self.http.aclose)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((50, 65), "Synthetic resume")
            scan_fixture = pdf.tobytes()
        for name in ("a", "b", "c"):
            self.storage.objects[f"{name}.pdf"] = scan_fixture
            self.storage.content_types[f"{name}.pdf"] = "application/pdf"

    def sign_in(self, user_id: str) -> None:
        """用真实 JWT 签名，后续请求必须通过后端认证依赖。"""
        token = AuthHandler().encode_login_token(user_id, "unused")["access_token"]
        self.http.headers["Authorization"] = f"Bearer {token}"

    async def test_manager_hr_and_external_applicant_complete_handoff(self) -> None:
        """负责人申请、HR 待办发布、匿名投递和重试；未登录者不能访问简历。"""
        from uuid import uuid4

        with self.db.begin():
            self.db.get(UserModel, "original").department_id = "tech"
            self.db.get(UserModel, "assigned").department_id = "tech"
            self.db.add(
                DingdingUserModel(
                    user_id="assigned",
                    nick="assigned",
                    union_id="assigned",
                    open_id="assigned",
                    mobile="13800000001",
                )
            )
        self.sign_in("original")
        result = await self.http.post(
            "/position/create",
            json={
                "title": "测试开发工程师",
                "requirements": "Python",
                "education": "本科",
                "min_salary": 10000,
                "max_salary": 18000,
                "interviewer_id": "assigned",
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        pid = result.json()["position"]["id"]
        link = f"/careers/{pid}"
        attempt = f"{link}/applications/{uuid4()}"
        data = {"name": "陈宁", "email": "chen@example.org", "work_experience": "接口开发"}
        pdf = self.storage.objects["a.pdf"]
        files = {"file": ("cv.pdf", pdf, "application/pdf")}
        self.http.headers.pop("Authorization")
        self.assertEqual((await self.http.get(link)).status_code, 404)
        self.assertEqual((await self.http.put(attempt, data=data, files=files)).status_code, 404)
        self.sign_in("hr")
        pending = (await self.http.get("/dashboard/todos?kind=positions")).json()["items"]
        self.assertIn(pid, [item["id"] for item in pending])
        self.assertEqual((await self.http.post(f"/position/{pid}/publish")).status_code, 200)
        self.http.headers.pop("Authorization")
        public = (await self.http.get(link)).json()
        self.assertEqual(public["title"], "测试开发工程师")
        self.assertTrue({"creator", "email", "interviewer", "publisher"}.isdisjoint(public))
        for _ in range(2):
            response = await self.http.put(attempt, data=data, files=files)
            self.assertEqual(response.json(), {"received": True}, response.text)
        with self.db.begin():
            candidate = self.db.query(CandidateModel).filter_by(position_id=pid).one()
            self.assertEqual(candidate.score_state, ScoreState.PENDING)
            snapshot = CandidateSchema.model_validate(candidate)
        self.assertIsNone(snapshot.creator)
        self.assertIsNone(snapshot.resume.uploader)
        self.assertEqual(snapshot.status, Status.APPLICATION)
        self.assertEqual(
            (await self.http.get("/media/" + snapshot.resume.file_path)).status_code, 401
        )
        self.sign_in("hr")
        self.assertIn(
            snapshot.id,
            [
                r["id"]
                for r in (await self.http.get("/dashboard/todos?kind=candidates")).json()["items"]
            ],
        )
        self.assertEqual((await self.http.get("/media/" + snapshot.resume.file_path)).content, pdf)
        await self.http.patch(f"/position/{pid}/status", json={"is_open": False})
        self.assertFalse(
            (await self.http.post(f"/position/{pid}/publish")).json()["position"]["is_open"]
        )
        self.http.headers.pop("Authorization")
        self.assertEqual(
            (
                await self.http.put(f"{link}/applications/{uuid4()}", data=data, files=files)
            ).status_code,
            404,
        )

    async def test_external_application_validation_and_close_during_upload(self) -> None:
        """上传中途关闭岗位时，回滚投递与简历并清理对象；格式错误和超限请求不发起评分。"""
        from uuid import uuid4

        url = f"/careers/a/applications/{uuid4()}"
        data = {"name": "陈宁", "email": "chen@example.org"}
        files = {"file": ("cv.pdf", self.storage.objects["a.pdf"], "application/pdf")}
        self.cache.allow_public_application.return_value = False
        self.assertEqual((await self.http.put(url, data=data, files=files)).status_code, 429)
        self.cache.allow_public_application.return_value = True
        self.assertEqual(
            (await self.http.put(url, data={**data, "email": "invalid"}, files=files)).status_code,
            422,
        )
        self.assertEqual(
            (
                await self.http.put(
                    url, data=data, files={"file": ("cv.pdf", b"invalid", "application/pdf")}
                )
            ).status_code,
            400,
        )
        objects = set(self.storage.objects)
        upload = self.storage.upload_file

        async def close_after_upload(*args):
            await upload(*args)
            with self.db.begin():
                self.db.get(PositionModel, "a").is_open = False

        with patch.object(self.storage, "upload_file", side_effect=close_after_upload):
            self.assertEqual((await self.http.put(url, data=data, files=files)).status_code, 409)
        self.assertEqual(set(self.storage.objects), objects)
        with self.db.begin():
            self.assertEqual(self.db.query(CandidateModel).count(), 3)

    async def test_todos_scope_paging_and_focused_lists(self) -> None:
        """HR 仅看管辖部门，已结案投递消失；按 ID 打开的列表也必须保留权限过滤。"""
        with self.db.begin():
            for key in ("a", "b"):
                self.db.get(PositionModel, key).publication_status = "draft"
        self.sign_in("hr")
        drafts = (await self.http.get("/dashboard/todos?kind=positions")).json()
        self.assertEqual([r["id"] for r in drafts["items"]], ["a"])
        first = (await self.http.get("/dashboard/todos?kind=candidates&size=1")).json()
        second = (await self.http.get("/dashboard/todos?kind=candidates&size=1&page=2")).json()
        self.assertEqual(first["total"], 2)
        self.assertEqual({first["items"][0]["id"], second["items"][0]["id"]}, {"a", "c"})
        for url in ("/candidate/list?candidate_id=b", "/position/list?position_id=b"):
            self.assertEqual((await self.http.get(url)).json()["total"], 0)
        with self.db.begin():
            self.db.get(CandidateModel, "c").status = Status.HIRED
        self.assertEqual(
            (await self.http.get("/dashboard/todos?kind=candidates")).json()["total"], 1
        )
        self.sign_in("admin")
        self.assertEqual(
            (await self.http.get("/dashboard/todos?kind=positions")).json()["total"], 2
        )

    async def test_todos_only_actual_interviewer_sees_the_schedule(self) -> None:
        """以实际预约为准；待反馈与未来面试按北京时间区分，HR 兼任面试官时保留两个独立范围。"""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        with self.db.begin():
            for key in ("a", "b"):
                self.db.get(CandidateModel, key).status = Status.WAITING_FOR_INTERVIEW
            self.db.query(InterviewModel).filter_by(candidate_id="a").one().scheduled_time = (
                now + timedelta(days=1)
            )
            self.db.add(
                InterviewModel(
                    candidate_id="b", interviewer_id="hr", scheduled_time=now - timedelta(days=1)
                )
            )
        self.sign_in("assigned")
        result = (await self.http.get("/dashboard/todos?kind=interviews")).json()
        self.assertEqual([(i["id"], i["task"]) for i in result["items"]], [("a", "即将面试")])
        self.assertTrue(result["items"][0]["time"].endswith("+08:00"))
        self.assertEqual((await self.http.get("/dashboard/todos?kind=candidates")).status_code, 403)
        self.assertEqual((await self.http.get("/dashboard/todos?kind=positions")).status_code, 403)
        self.sign_in("original")
        self.assertEqual(
            (await self.http.get("/dashboard/todos?kind=interviews")).json()["total"], 0
        )
        self.sign_in("hr")
        mine = (await self.http.get("/dashboard/todos?kind=interviews")).json()
        self.assertEqual([(i["id"], i["task"]) for i in mine["items"]], [("b", "待反馈")])
        self.assertEqual(
            [
                i["id"]
                for i in (await self.http.get("/dashboard/todos?kind=candidates")).json()["items"]
            ],
            ["c"],
        )

    async def test_access_dependency_rejects_refresh_and_malformed_tokens(self) -> None:
        """同一账号的刷新令牌或损坏的凭据不能作为访问令牌。"""
        refresh = AuthHandler().encode_login_token("assigned", "unused")["refresh_token"]
        for token, detail in ((refresh, "Token类型错误！"), ("broken", "Access Token不可用！")):
            with self.subTest(detail=detail):
                result = await self.http.get(
                    "/candidate/list", headers={"Authorization": f"Bearer {token}"}
                )
                self.assertEqual(result.status_code, 403)
                self.assertEqual(result.json()["detail"], detail)

    async def test_grant_hr_requires_superuser_and_writes_scope_atomically(self) -> None:
        """只允许超管为在职员工授权，校验失败时保留原角色，重复授权不扩大范围。"""
        route = "/user/hr/original/grant"
        payload = {"managed_department_ids": ["sales"]}
        for role in ("hr", "original"):
            self.sign_in(role)
            self.assertEqual((await self.http.put(route, json=payload)).status_code, 403)
        self.sign_in("admin")
        self.assertEqual(
            (await self.http.put(route, json={"managed_department_ids": []})).status_code, 422
        )
        self.assertEqual(
            (
                await self.http.put(route, json={"managed_department_ids": ["sales", "missing"]})
            ).status_code,
            400,
        )
        with self.db.begin():
            self.assertFalse(self.db.get(UserModel, "original").is_hr)
            self.db.get(UserModel, "assigned").status = UserStatus.BLOCKED
        for target in ("assigned", "admin"):
            self.assertEqual(
                (await self.http.put(f"/user/hr/{target}/grant", json=payload)).status_code, 400
            )
        for _ in range(2):
            self.assertEqual((await self.http.put(route, json=payload)).status_code, 200)
        self.assertEqual(
            (await self.http.put(route, json={"managed_department_ids": ["tech"]})).status_code, 409
        )
        hrs = (await self.http.get("/user/hr/list")).json()["hrs"]
        promoted = next(hr for hr in hrs if hr["id"] == "original")
        self.assertEqual([d["id"] for d in promoted["managed_departments"]], ["sales"])
        self.sign_in("original")
        candidates = (await self.http.get("/candidate/list")).json()["candidates"]
        self.assertEqual([c["id"] for c in candidates], ["b"])

    async def test_revoke_hr_removes_scope_for_existing_session_and_preserves_other_roles(
        self,
    ) -> None:
        """撤销仅限超管；旧令牌立即失去 HR 访问权，独立的负责人和面试权限继续有效。"""
        self.sign_in("assigned")
        headers = dict(self.http.headers)
        self.assertEqual((await self.http.delete("/user/hr/hr/grant")).status_code, 403)
        self.sign_in("hr")
        self.assertEqual((await self.http.delete("/user/hr/hr/grant")).status_code, 403)
        self.sign_in("admin")
        self.assertEqual((await self.http.delete("/user/hr/admin/grant")).status_code, 400)
        self.assertEqual((await self.http.delete("/user/hr/missing/grant")).status_code, 404)
        with self.db.begin():
            self.db.get(UserModel, "assigned").department_id = "tech"
        grant = "/user/hr/assigned/grant"
        self.assertEqual(
            (await self.http.put(grant, json={"managed_department_ids": ["sales"]})).status_code,
            200,
        )
        self.assertEqual(
            (await self.http.get("/dashboard/todos?kind=candidates", headers=headers)).status_code,
            200,
        )
        for _ in range(2):
            self.assertEqual((await self.http.delete(grant)).status_code, 200)
        self.assertEqual(
            (await self.http.get("/dashboard/todos?kind=candidates", headers=headers)).status_code,
            403,
        )
        self.assertNotIn(
            "assigned", [row["id"] for row in (await self.http.get("/user/hr/list")).json()["hrs"]]
        )
        with self.db.begin():
            user = self.db.get(UserModel, "assigned")
            self.assertFalse(user.is_hr)
            self.assertTrue(user.is_hiring_manager)
            self.assertEqual(user.managed_departments, [])
        visible = (await self.http.get("/candidate/list", headers=headers)).json()["candidates"]
        self.assertEqual({row["id"] for row in visible}, {"a", "c"})
        self.assertEqual(
            (await self.http.put(grant, json={"managed_department_ids": ["tech"]})).status_code, 200
        )

    async def test_invitation_waits_for_delivery_and_reports_failure(self) -> None:
        """接口等待发送结果；邮件服务失败时不能返回发送成功。"""
        from fastapi import HTTPException

        self.sign_in("admin")
        invitation = {"email": "delivery@example.org", "department_id": "tech"}
        started, release = asyncio.Event(), asyncio.Event()

        async def fail_delivery(**kwargs) -> None:
            started.set()
            await release.wait()
            raise HTTPException(504, "邀请邮件提交结果不确定")

        with patch("services.user.registration.send_invitation", side_effect=fail_delivery):
            request = asyncio.create_task(self.http.post("/user/invite", json=invitation))
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertFalse(request.done())
            release.set()
            response = await request
        self.assertEqual(response.status_code, 504)
        self.assertIn("不确定", response.json()["detail"])
        self.cache.set_invite_info.assert_awaited_once()
        self.cache.consume_invite.assert_not_awaited()

    async def test_hr_invitation_authorizes_only_saved_departments_at_registration(self) -> None:
        """注册角色和部门取自超管邀请，失效的管辖部门阻止建号。"""
        invitation = {
            "email": "newhr@example.org",
            "department_id": "tech",
            "is_hr": True,
            "managed_department_ids": ["sales"],
        }
        self.sign_in("hr")
        self.assertEqual((await self.http.post("/user/invite", json=invitation)).status_code, 403)
        self.sign_in("admin")
        send = self.enterContext(
            patch("services.user.registration.send_invitation", new_callable=AsyncMock)
        )
        for change, expected in (
            ({"managed_department_ids": []}, 422),
            ({"managed_department_ids": ["missing"]}, 400),
        ):
            self.assertEqual(
                (await self.http.post("/user/invite", json=invitation | change)).status_code,
                expected,
            )
        self.cache.set_invite_info.assert_not_awaited()
        self.assertEqual((await self.http.post("/user/invite", json=invitation)).status_code, 200)
        saved = self.cache.set_invite_info.await_args.args[0]
        send.assert_awaited_once_with(email=invitation["email"], invite_code=saved.invite_code)
        self.http.headers.pop("Authorization")
        form = {
            "email": saved.email,
            "username": "newhr",
            "realname": "内测 HR",
            "password": "synthetic-secret",
            "invite_code": saved.invite_code,
            "managed_department_ids": ["tech"],
            "is_superuser": True,
        }
        self.cache.get_invite_info.return_value = saved.model_copy(
            update={"managed_department_ids": ["missing"]}
        )
        self.assertEqual((await self.http.post("/user/register", json=form)).status_code, 400)
        self.cache.get_invite_info.return_value = saved
        self.assertEqual(
            (
                await self.http.post("/user/register", json=form | {"invite_code": "000000"})
            ).status_code,
            400,
        )
        self.assertEqual((await self.http.post("/user/register", json=form)).status_code, 200)
        login = await self.http.post(
            "/user/login", json={"email": saved.email, "password": form["password"]}
        )
        self.assertTrue(login.json()["user"]["is_hr"])
        self.assertFalse(login.json()["user"]["is_superuser"])
        self.http.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        candidates = (await self.http.get("/candidate/list")).json()["candidates"]
        self.assertEqual([c["id"] for c in candidates], ["b"])

    async def test_employee_invite_cannot_grant_hr_during_registration(self) -> None:
        """普通员工邀请不能通过注册请求中自行声明的字段授予 HR 权限。"""
        email = "employee@example.org"
        self.cache.get_invite_info.return_value = InviteInfoSchema(
            email=email, department_id="tech", invite_code="012345"
        )
        result = await self.http.post(
            "/user/register",
            json={
                "email": email,
                "username": "employee",
                "realname": "员工",
                "password": "synthetic-secret",
                "invite_code": "012345",
                "is_hr": True,
                "managed_department_ids": ["sales"],
            },
        )
        self.assertEqual(result.status_code, 200)
        with self.db.begin():
            employee = self.db.query(UserModel).filter_by(email=email).one()
            self.assertFalse(employee.is_hr)
            self.assertFalse(employee.is_superuser)
            self.assertEqual(employee.managed_departments, [])

    async def test_candidate_list_formats_stored_resume_without_rewriting_it(self) -> None:
        """从列表打开历史投递即可读到纯文本，读取不会重写原始投递。"""
        original = '{"经历标题":"实习经历","详情":"春季"} {"经历标题":"甲公司","详情":"接口开发"}'
        with self.db.begin():
            self.db.get(CandidateModel, "a").work_experience = original
        self.sign_in("assigned")
        response = await self.http.get("/candidate/list")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["candidates"][0]["work_experience"], "春季\n\n甲公司\n接口开发"
        )
        with self.db.begin():
            self.assertEqual(self.db.get(CandidateModel, "a").work_experience, original)

    async def test_failed_booking_does_not_grant_candidate_or_resume_access(self) -> None:
        """失败记录保留供 HR 核对；改派后原面试官看不到投递及简历。"""
        with self.db.begin():
            candidate = self.db.get(CandidateModel, "a")
            candidate.interviews.scheduling_status = InterviewSchedulingStatusEnum.CALENDAR_FAILED
            candidate.position.interviewer_id = "original"
        self.sign_in("assigned")
        self.assertEqual((await self.http.get("/candidate/list?candidate_id=a")).json()["total"], 0)
        self.assertEqual((await self.http.get("/media/a.pdf")).status_code, 404)
        self.sign_in("hr")
        self.assertEqual((await self.http.get("/media/a.pdf")).status_code, 200)

    async def test_search_positions_by_department_and_current_availability(self) -> None:
        """组合检索使用真实投递截止日期，分页总数和结果均受部门权限限制。"""
        from datetime import datetime, timedelta, timezone

        today = datetime.now(timezone(timedelta(hours=8))).replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=None
        )
        with self.db.begin():
            for key in ("a", "b", "c"):
                self.db.get(PositionModel, key).title = "Python 开发"
            self.db.get(PositionModel, "a").deadline = today
            self.db.get(PositionModel, "c").deadline = today - timedelta(days=1)
        self.sign_in("hr")
        params = {
            "department_id": "tech",
            "keyword": " PYTHON ",
            "recruitment_status": "open",
            "size": 1,
        }
        result = await self.http.get("/position/list", params=params)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["total"], 1)
        self.assertEqual(
            [(p["id"], p["recruitment_status"]) for p in result.json()["positions"]],
            [("a", "open")],
        )
        for changes, expected in (
            ({"department_id": "sales"}, 0),
            ({"keyword": "%"}, 0),
            ({"recruitment_status": "expired"}, 1),
        ):
            response = await self.http.get("/position/list", params=params | changes)
            self.assertEqual(response.json()["total"], expected)

    async def test_candidate_search_combines_contact_job_and_stage_with_scope(self) -> None:
        """姓名、联系信息及职位均可查询，页数、阶段和权限在同一组筛选条件下生效。"""
        with self.db.begin():
            for key in ("a", "b", "c"):
                self.db.get(PositionModel, key).title = "后端开发"
            candidate = self.db.get(CandidateModel, "a")
            candidate.name = "陈宁"
            candidate.phone_number = "13900001111"
        self.sign_in("hr")
        for keyword, count in (
            ("后端", 2),
            ("陈", 1),
            ("00001111", 1),
            ("A@EXAMPLE", 1),
            ("b@example", 0),
            ("%", 0),
        ):
            response = await self.http.get(
                "/candidate/list", params={"keyword": keyword, "size": 1}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], count)
            self.assertEqual(len(response.json()["candidates"]), min(count, 1))
        response = await self.http.get(
            "/candidate/list", params={"keyword": "陈", "status": Status.HIRED.value}
        )
        self.assertEqual(response.json()["total"], 0)

    async def test_list_and_media_scope(self):
        """列表、总数、简历必须遵守实际面试分配和 HR 管辖部门。"""
        self.assertEqual((await self.http.get("/media/a.pdf")).status_code, 401)
        for role, visible in (("admin", "abc"), ("hr", "ac"), ("original", ""), ("assigned", "a")):
            self.sign_in(role)
            response = await self.http.get("/candidate/list")
            self.assertEqual(response.status_code, 200)
            self.assertEqual({c["id"] for c in response.json()["candidates"]}, set(visible))
            self.assertEqual(response.json()["total"], len(visible))
            for name in "abc":
                result = await self.http.get(f"/media/{name}.pdf")
                self.assertEqual(result.status_code, 200 if name in visible else 404)
        self.assertEqual((await self.http.get("/media/..%5Cmain.py")).status_code, 404)
        self.assertEqual((await self.http.get("/candidate/list?size=101")).status_code, 422)
        self.assertEqual((await self.http.get("/user/list")).status_code, 403)

    async def test_media_checks_authorization_before_opening_oss_and_closes_stream(self) -> None:
        """越权请求不访问 OSS，合法预览完整读取后关闭借用的上游流。"""
        self.sign_in("hr")
        self.assertEqual((await self.http.get("/media/b.pdf")).status_code, 404)
        self.assertEqual(self.storage.reads, [])
        result = await self.http.get("/media/a.pdf")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.content, self.storage.objects["a.pdf"])
        self.assertEqual(result.headers["content-type"], "application/pdf")
        self.assertEqual(result.headers["cache-control"], "private, no-store")
        self.assertEqual(self.storage.reads, ["a.pdf"])
        self.assertEqual(self.storage.closed_reads, ["a.pdf"])

    async def test_preview_authentication_precedes_conversion_and_storage_reads(self) -> None:
        """预览入口先验证原件权限，匿名及跨部门请求不能触发转换或读取缓存。"""
        prepare = AsyncMock(return_value="a.pdf")
        with patch.object(self.app.state.resumes.preview, "prepare", prepare):
            self.assertEqual((await self.http.get("/media/a.pdf/preview")).status_code, 401)
            self.sign_in("hr")
            self.assertEqual((await self.http.get("/media/b.pdf/preview")).status_code, 404)
            prepare.assert_not_awaited()
            self.assertEqual(self.storage.reads, [])
            response = await self.http.get("/media/a.pdf/preview")
        prepare.assert_awaited_once_with("a.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.storage.objects["a.pdf"])
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertTrue(response.headers["content-disposition"].startswith("inline"))
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(self.storage.closed_reads, ["a.pdf"])

    async def test_word_preview_serves_cached_pdf_but_download_keeps_original(self) -> None:
        """两种 Word 原件均展示 PDF 副本，直接猜副本路径不能绕过原件权限。"""
        self.sign_in("hr")
        expected_pdf = self.storage.objects["a.pdf"]
        for suffix in ("doc", "docx"):
            with self.subTest(suffix=suffix):
                original = f"a.{suffix}"
                preview = f"{original}.preview.pdf"
                with self.db.begin():
                    self.db.get(ResumeModel, "a").file_path = original
                self.storage.objects[original] = b"synthetic Word original"
                self.storage.objects[preview] = expected_pdf
                with patch.object(WordToPdf, "convert", AsyncMock()) as convert:
                    for _ in range(2):
                        response = await self.http.get(f"/media/{original}/preview")
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.content, expected_pdf)
                        self.assertEqual(response.headers["content-type"], "application/pdf")
                        self.assertTrue(
                            response.headers["content-disposition"].startswith("inline")
                        )
                    convert.assert_not_awaited()
                download = await self.http.get(f"/media/{original}")
                self.assertEqual(download.content, b"synthetic Word original")
                self.assertTrue(download.headers["content-disposition"].startswith("attachment"))
                reads = len(self.storage.reads)
                self.assertEqual((await self.http.get(f"/media/{preview}")).status_code, 404)
                self.assertEqual(
                    (await self.http.get(f"/media/{preview}/preview")).status_code, 404
                )
                self.assertEqual(len(self.storage.reads), reads)

    async def test_preview_reports_conversion_capacity_and_storage_errors(self) -> None:
        """预览失败返回可展示的原因，转换、容量和存储错误不会伪装成空白 PDF。"""
        self.sign_in("hr")
        for error, status in (
            (DocumentTextError("Word 文档未能转换"), 422),
            (ResumePreviewBusy("预览任务已满"), 429),
            (OssStorageError("文件存储暂不可用"), 503),
        ):
            with (
                self.subTest(status=status),
                patch.object(
                    self.app.state.resumes.preview, "prepare", AsyncMock(side_effect=error)
                ),
            ):
                response = await self.http.get("/media/a.pdf/preview")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()["detail"], str(error))
        self.assertEqual(self.storage.reads, [])

    async def test_missing_oss_object_and_storage_unavailable_are_distinguished(self) -> None:
        """已授权但对象不存在返回 404，存储连接故障返回 503。"""
        self.sign_in("hr")
        self.storage.objects.pop("a.pdf")
        self.assertEqual((await self.http.get("/media/a.pdf")).status_code, 404)
        self.storage.read_error = OssStorageError("文件存储暂不可用")
        self.assertEqual((await self.http.get("/media/c.pdf")).status_code, 503)

    async def test_unconfigured_oss_returns_503_without_creating_parse_task(self) -> None:
        """未配置 OSS 时上传、预览和解析明确失败，不创建持续轮询的解析任务。"""
        self.sign_in("hr")
        self.app.state.oss = None
        self.app.state.resumes = ResumeService(self.oauth_http)
        pdf = {"file": ("cv.pdf", self.storage.objects["a.pdf"], "application/pdf")}
        self.assertEqual(
            (await self.http.post("/candidate/resume/upload", files=pdf)).status_code, 503
        )
        self.assertEqual((await self.http.get("/media/a.pdf")).status_code, 503)
        self.assertEqual(
            (await self.http.post("/candidate/resume/parse", json={"resume_id": "a"})).status_code,
            503,
        )
        self.cache.set_task_info.assert_not_awaited()
        self.assertEqual(self.storage.uploads, [])
        self.assertEqual(self.storage.downloads, [])
        self.assertEqual(self.db.query(ResumeModel).count(), 3)

    async def test_failed_oss_upload_does_not_register_resume(self) -> None:
        """对象上传失败不能产生悬空简历记录，并向页面返回存储故障。"""
        self.sign_in("hr")
        self.storage.upload_error = OssStorageError("文件存储暂不可用")
        pdf = {"file": ("cv.pdf", self.storage.objects["a.pdf"], "application/pdf")}
        self.assertEqual(
            (await self.http.post("/candidate/resume/upload", files=pdf)).status_code, 503
        )
        self.assertEqual(self.db.query(ResumeModel).count(), 3)
        self.assertEqual(set(self.storage.objects), {"a.pdf", "b.pdf", "c.pdf"})
        self.assertFalse(self.storage.uploads[0][0].exists())

    async def test_oss_download_failure_finishes_parse_task_as_failed(self) -> None:
        """后台下载失败后任务进入 failed，前端不再无限等待 running。"""
        self.sign_in("hr")
        self.storage.download_error = OssStorageError("文件存储暂不可用")

        @asynccontextmanager
        async def task_session():
            with Session(self.engine) as session:
                yield SQLiteSession(session)

        with patch("tasks.resume.parsing.AsyncSessionFactory", task_session):
            created = await self.http.post("/candidate/resume/parse", json={"resume_id": "a"})
        self.assertEqual(created.status_code, 200)
        self.cache.get_task_info.return_value = self.cache.set_task_info.await_args.args[0]
        response = await self.http.get(f"/candidate/resume/parse/{created.json()['task_id']}")
        self.assertEqual(response.json()["status"], "failed")
        self.assertTrue(response.json()["error"])
        self.assertFalse(self.storage.downloads[0][0].exists())

    async def test_interviewer_permissions_and_feedback(self):
        """旧职位负责人不能越权；实际面试官可录入结果，不能拒聘。"""
        route = "/candidate/a/status"
        with self.db.begin():
            self.db.get(CandidateModel, "a").status = Status.WAITING_FOR_INTERVIEW
        self.sign_in("original")
        result = await self.http.patch(route, json={"status": Status.INTERVIEW_PASSED})
        self.assertEqual(result.status_code, 404)
        self.sign_in("assigned")
        result = await self.http.patch(route, json={"status": Status.REJECTED})
        self.assertEqual(result.status_code, 403)
        result = await self.http.patch(
            route, json={"status": Status.INTERVIEW_REJECTED, "rejected_reason": "工作经验不足"}
        )
        self.assertEqual(result.status_code, 200)
        with self.db.begin():
            interview = self.db.get(CandidateModel, "a").interviews
            self.assertEqual(interview.result, InterviewResultEnum.FAILED)
            self.assertEqual(interview.feedback, "工作经验不足")
        self.sign_in("hr")
        result = await self.http.patch(route, json={"status": Status.REJECTED})
        self.assertEqual(result.status_code, 200)

    async def test_unauthorized_ocr_and_expired_task(self):
        """阻止用其他部门的简历提交 OCR，并明确返回过期任务。"""
        self.sign_in("hr")
        result = await self.http.post("/candidate/resume/parse", json={"resume_id": "b"})
        self.assertEqual(result.status_code, 404)
        self.cache.get_task_info.return_value = None
        self.assertEqual((await self.http.get("/candidate/resume/parse/expired")).status_code, 404)

    async def test_ocr_result_is_visible_through_the_same_cache(self) -> None:
        """通过正式接口提交并查询 OCR，后台任务和查询路由共用注入的缓存。"""
        self.sign_in("hr")
        service = self.app.state.resumes
        service._ocr = AsyncMock(spec=ResumeReader)

        @asynccontextmanager
        async def task_session():
            with Session(self.engine) as session:
                yield SQLiteSession(session)

        candidate = AgentCandidateSchema(name="测试候选人")
        service._ocr.extract.return_value = candidate
        with patch("tasks.resume.parsing.AsyncSessionFactory", task_session):
            result = await self.http.post("/candidate/resume/parse", json={"resume_id": "a"})
        self.assertEqual(result.status_code, 200)
        service._ocr.extract.assert_awaited_once()
        task_id = result.json()["task_id"]
        completed = self.cache.set_task_info.await_args.args[0]
        self.assertEqual(completed.task_id, task_id)
        self.cache.get_task_info.return_value = completed
        status = await self.http.get(f"/candidate/resume/parse/{task_id}")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["status"], "done")
        self.assertEqual(status.json()["result"]["name"], candidate.name)

    async def test_qwen_extracts_fields_from_image_with_one_http_request(self) -> None:
        """验证投给指定模型的是用户消息、页面图像和字段说明，一次请求即可完成。"""
        calls = []

        def dispatch(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host)
            data = json.loads(request.content)
            self.assertEqual(data["model"], "qwen3.5-ocr")
            self.assertNotIn("response_format", data)
            self.assertEqual([m["role"] for m in data["messages"]], ["user"])
            image, prompt = data["messages"][0]["content"]
            self.assertTrue(image["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/"))
            self.assertIn("phone_number", prompt["text"])
            return httpx.Response(
                200,
                json={
                    "id": "test",
                    "object": "chat.completion",
                    "created": 0,
                    "model": data["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": '{"name":"合成用户"}'},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
            result = await ResumeService(client, self.storage).parse("a.pdf", "test")
            self.assertEqual(result.name, "合成用户")
            self.assertFalse(client.is_closed)
        self.assertEqual(calls, ["dashscope.aliyuncs.com"])

    async def test_model_quota_error_reaches_resume_status_without_private_text(self) -> None:
        """图像字段提取遇到额度错误时，接口保留本地联系方式并隐藏原始响应。"""
        self.sign_in("hr")
        service = self.app.state.resumes
        service._ocr = AsyncMock(spec=ResumeReader)
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50, 55), "姓名：测试用户", fontname="china-s")
            page.insert_text((50, 85), "Synthetic resume sample@example.org")
            self.storage.objects["a.pdf"] = pdf.tobytes()
        rejection = PermissionDeniedError(
            "private provider response",
            response=httpx.Response(403, request=httpx.Request("POST", "https://test")),
            body={
                "error": {
                    "code": "AllocationQuota.FreeTierOnly",
                    "message": "private provider response",
                }
            },
        )

        @asynccontextmanager
        async def task_session():
            with Session(self.engine) as session:
                yield SQLiteSession(session)

        service._ocr.extract.side_effect = rejection
        with patch("tasks.resume.parsing.AsyncSessionFactory", task_session):
            created = await self.http.post("/candidate/resume/parse", json={"resume_id": "a"})
        self.assertEqual(created.status_code, 200)
        self.cache.get_task_info.return_value = self.cache.set_task_info.await_args.args[0]
        status = await self.http.get(f"/candidate/resume/parse/{created.json()['task_id']}")
        self.assertEqual(status.json()["status"], "failed")
        self.assertIn("候选人信息提取失败", status.json()["error"])
        self.assertIn("免费额度", status.json()["error"])
        self.assertEqual(status.json()["result"]["email"], "sample@example.org")
        self.assertEqual(status.json()["result"]["name"], "测试用户")
        self.assertNotIn("private provider response", status.json()["error"])

    async def test_recruiter_upload_and_create(self):
        """上传只接受格式匹配的简历，创建投递同时检查职位和简历范围。"""
        self.sign_in("assigned")
        upload = "/candidate/resume/upload"
        pdf = {"file": ("CV.PDF", self.storage.objects["a.pdf"], "application/pdf")}
        self.assertEqual((await self.http.post(upload, files=pdf)).status_code, 403)
        self.sign_in("hr")
        fake = {"file": ("CV.html", b"<script></script>", "application/pdf")}
        self.assertEqual((await self.http.post(upload, files=fake)).status_code, 400)
        uploaded = await self.http.post(upload, files=pdf)
        self.assertEqual(uploaded.status_code, 200)
        resume = uploaded.json()["resume"]
        self.assertEqual(self.storage.objects[resume["file_path"]], self.storage.objects["a.pdf"])
        payload = {
            "position_id": "b",
            "resume_id": resume["id"],
            "name": "test",
            "email": "new@example.org",
        }
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 404)
        payload["position_id"] = "a"
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 200)
        with self.db.begin():
            candidate = self.db.query(CandidateModel).filter_by(resume_id=resume["id"]).one()
            self.assertEqual(candidate.score_state, ScoreState.PENDING)

    async def test_upload_authorizes_before_parsing_and_checks_file_before_spooling(self) -> None:
        """未授权请求不解析表单；已授权请求超过文件限额时不写入超限分片。"""
        upload = "/candidate/resume/upload"
        files = {"file": ("sample.pdf", b"%PDF-sample", "application/pdf")}
        self.sign_in("assigned")
        with patch(
            "router.resume.upload_form._ResumeParser.parse", new_callable=AsyncMock
        ) as parse:
            response = await self.http.post(upload, files=files)
        self.assertEqual(response.status_code, 403)
        parse.assert_not_awaited()

        self.sign_in("hr")
        with (
            patch.object(settings, "RESUME_MAX_BYTES", 5),
            patch(
                "starlette.datastructures.UploadFile.write",
                new_callable=AsyncMock,
            ) as write,
        ):
            response = await self.http.post(upload, files=files)
        self.assertEqual(response.status_code, 413)
        write.assert_not_awaited()

    async def test_internal_application_receipt_survives_close_and_checks_changed_payload(
        self,
    ) -> None:
        """旧版表单与显式编号都支持重试，岗位关闭或基础资料编辑不改变原始投递回执。"""
        self.sign_in("hr")
        for resume_id, extra in (("new-cv", {"submission_id": str(uuid4())}), ("legacy-cv", {})):
            with self.db.begin():
                self.db.get(PositionModel, "a").is_open = True
                self.db.add(
                    ResumeModel(id=resume_id, file_path=resume_id + ".pdf", uploader_id="hr")
                )
            payload = {
                "position_id": "a",
                "resume_id": resume_id,
                "name": "陈宁",
                "email": "chen@example.org",
                **extra,
            }
            first = await self.http.post("/candidate/create", json=payload)
            self.assertEqual(first.status_code, 200, first.text)
            with self.db.begin():
                self.db.get(PositionModel, "a").is_open = False
                self.db.query(CandidateModel).filter_by(resume_id=resume_id).one().name = "陈小宁"
            retry = await self.http.post("/candidate/create", json=payload)
            self.assertEqual(retry.status_code, 200, retry.text)
            self.assertEqual(retry.json(), first.json())
            conflict = await self.http.post("/candidate/create", json={**payload, "name": "王悦"})
            self.assertEqual(conflict.status_code, 409)
        with self.db.begin():
            self.assertEqual(
                self.db.query(CandidateModel)
                .filter(CandidateModel.resume_id.in_(["new-cv", "legacy-cv"]))
                .count(),
                2,
            )

    async def test_concurrent_internal_application_primary_key_returns_prior_receipt(self) -> None:
        """令并发请求的初始读取错过已提交记录，验证主键冲突后只返回回执且不重复评分。"""
        self.sign_in("hr")
        with self.db.begin():
            self.db.add(ResumeModel(id="parallel-cv", file_path="parallel.pdf", uploader_id="hr"))
        payload = {
            "position_id": "a",
            "resume_id": "parallel-cv",
            "name": "陈宁",
            "email": "chen@example.org",
            "submission_id": str(uuid4()),
        }
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 200)
        with patch("services.candidate.entry._has_submission", side_effect=[False, True]) as check:
            response = await self.http.post("/candidate/create", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(check.await_count, 2)
        with self.db.begin():
            self.assertEqual(
                self.db.query(CandidateModel).filter_by(resume_id="parallel-cv").count(), 1
            )

    async def test_internal_application_rechecks_roles_and_scope_before_receipt(self) -> None:
        """模拟鉴权后撤销权限、移出管辖部门和停用账号，旧身份不能写入或领取已提交回执。"""
        self.sign_in("hr")
        with self.db.begin():
            self.db.add(ResumeModel(id="role-cv", file_path="role.pdf", uploader_id="hr"))
        payload = {
            "position_id": "a",
            "resume_id": "role-cv",
            "name": "陈宁",
            "email": "chen@example.org",
            "submission_id": str(uuid4()),
        }
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 200)
        original_login = SimpleNamespace(id="hr", is_hr=True, is_superuser=False)
        self.app.dependency_overrides[get_current_user] = lambda: original_login
        with self.db.begin():
            self.db.get(UserModel, "hr").is_hr = False
        for attempt in (payload["submission_id"], str(uuid4())):
            response = await self.http.post(
                "/candidate/create", json={**payload, "submission_id": attempt}
            )
            self.assertEqual(response.status_code, 403, response.text)
        with self.db.begin():
            user = self.db.get(UserModel, "hr")
            user.is_hr = True
            user.managed_departments = []
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 404)
        with self.db.begin():
            self.db.get(UserModel, "hr").status = UserStatus.BLOCKED
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 403)
        with self.db.begin():
            self.assertEqual(
                self.db.query(CandidateModel).filter_by(resume_id="role-cv").count(), 1
            )

    async def test_upload_closes_incomplete_form_on_cancellation(self) -> None:
        """上传中取消请求时，解析器已经创建的文件立即关闭。"""
        self.sign_in("hr")
        spool = SpooledTemporaryFile()
        self.addCleanup(spool.close)

        async def body():
            yield b'--cv\r\nContent-Disposition: form-data; name="file"; filename="test.pdf"\r\n\r\n%PDF-'
            raise asyncio.CancelledError()

        with (
            patch("starlette.formparsers.SpooledTemporaryFile", return_value=spool),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.http.post(
                "/candidate/resume/upload",
                content=body(),
                headers={"Content-Type": "multipart/form-data; boundary=cv"},
            )
        self.assertTrue(spool.closed)

    async def test_expired_position_rejects_new_submissions_but_keeps_receipts(self) -> None:
        """同一岗位截止后，各入口拒绝新投递，内部已提交表单仍能查询原回执。"""
        self.sign_in("hr")
        payload = {
            "position_id": "a",
            "resume_id": "a",
            "name": "测试候选人",
            "email": "new@example.org",
            "submission_id": str(uuid4()),
        }
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 200)
        with self.db.begin():
            self.db.get(PositionModel, "a").deadline = datetime(2000, 1, 1)
        available = await self.http.get(
            "/position/list", params={"recruitment_status": "open", "position_id": "a"}
        )
        self.assertEqual(available.json()["total"], 0)
        self.assertEqual((await self.http.get("/careers/a")).status_code, 404)
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 200)
        payload["submission_id"] = str(uuid4())
        self.assertEqual((await self.http.post("/candidate/create", json=payload)).status_code, 409)

    async def test_interviewer_outside_hr_scope_only_sees_permitted_actions(self) -> None:
        """跨部门 HR 以面试官身份查看投递时，只能登记自己的面试结果。"""
        with self.db.begin():
            self.db.get(UserModel, "assigned").is_hr = True
            self.db.get(CandidateModel, "a").status = Status.WAITING_FOR_INTERVIEW
        self.sign_in("assigned")
        result = await self.http.get("/candidate/list", params={"candidate_id": "a"})
        item = result.json()["candidates"][0]
        self.assertFalse(item["can_manage"])
        self.assertCountEqual(
            item["allowed_statuses"], [Status.INTERVIEW_PASSED, Status.INTERVIEW_REJECTED]
        )
        with self.db.begin():
            self.db.get(
                CandidateModel, "a"
            ).interviews.scheduling_status = InterviewSchedulingStatusEnum.NOTIFY_PENDING
        result = await self.http.get("/candidate/list", params={"candidate_id": "a"})
        self.assertEqual(result.json()["candidates"][0]["allowed_statuses"], [])

    async def test_closed_position_rejects_new_application(self) -> None:
        """职位关闭后禁止新增投递，不触发后台解析及邮件流程。"""
        with self.db.begin():
            self.db.get(PositionModel, "a").is_open = False
        self.sign_in("hr")
        payload = {
            "position_id": "a",
            "resume_id": "a",
            "name": "测试候选人",
            "email": "new@example.org",
        }
        response = await self.http.post("/candidate/create", json=payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("已关闭招聘", response.json()["detail"])
        with self.db.begin():
            self.assertEqual(self.db.query(CandidateModel).count(), 3)

    async def test_text_docx_converts_only_when_image_extraction_starts(self) -> None:
        """上传保存 Word 原件，解析时单次转换并通过图像模型回填表单。"""
        self.sign_in("hr")
        service = self.app.state.resumes
        buffer = BytesIO()
        with ZipFile(buffer, "w") as doc:
            doc.writestr(
                "[Content_Types].xml",
                """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
                <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
                </Types>""",
            )
            doc.writestr(
                "word/document.xml",
                """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                <w:body><w:p><w:r><w:t>测试候选人，邮箱 sample@example.org</w:t></w:r></w:p>
                <w:tbl><w:tr><w:tc><w:p><w:r><w:t>技能：Python 和 SQL</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>""",
            )
        files = {
            "file": (
                "cv.docx",
                buffer.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        }

        async def convert(word: WordToPdf) -> None:
            Path(word.output_pdf_path).write_bytes(self.storage.objects["a.pdf"])

        converter = self.enterContext(
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert)
        )
        response = await self.http.post("/candidate/resume/upload", files=files)
        self.assertEqual(response.status_code, 200)
        resume = response.json()["resume"]
        self.assertEqual(Path(resume["file_path"]).suffix, ".docx")
        self.assertEqual(self.storage.objects[resume["file_path"]], buffer.getvalue())
        converter.assert_not_awaited()

        @asynccontextmanager
        async def task_session():
            with Session(self.engine) as session:
                yield SQLiteSession(session)

        result = AgentCandidateSchema(email="sample@example.org")
        service._ocr = AsyncMock(spec=ResumeReader)
        service._ocr.extract.return_value = result
        with patch("tasks.resume.parsing.AsyncSessionFactory", task_session):
            created = await self.http.post(
                "/candidate/resume/parse", json={"resume_id": resume["id"]}
            )
        self.assertEqual(created.status_code, 200)
        service._ocr.extract.assert_awaited_once()
        self.cache.get_task_info.return_value = self.cache.set_task_info.await_args.args[0]
        status = await self.http.get(f"/candidate/resume/parse/{created.json()['task_id']}")
        self.assertEqual(status.json()["status"], "done")
        self.assertEqual(status.json()["result"]["email"], result.email)
        converter.assert_awaited_once()

    async def test_upload_rejects_images_and_disguised_documents(self) -> None:
        """筛掉图片、伪装后缀和伪造文件头的上传，不残留文件或数据库行。"""
        self.sign_in("hr")
        before = set(self.storage.objects)
        fake_word = BytesIO()
        with ZipFile(fake_word, "w") as archive:
            archive.writestr("xl/workbook.xml", "<workbook/>")
        png = b"\x89PNG\r\n\x1a\n"
        for filename, content, mime in (
            ("cv.png", png, "image/png"),
            ("cv.jpg", b"\xff\xd8\xff", "image/jpeg"),
            ("cv.pdf", png, "application/pdf"),
            ("cv.pdf", b"%PDF-broken", "application/pdf"),
            ("cv.pdf", self.storage.objects["a.pdf"], "image/png"),
            ("cv.docx", fake_word.getvalue(), "application/octet-stream"),
            ("cv.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/msword"),
        ):
            with self.subTest(filename=filename, mime=mime):
                response = await self.http.post(
                    "/candidate/resume/upload", files={"file": (filename, content, mime)}
                )
                self.assertEqual(response.status_code, 400)
        self.assertEqual(set(self.storage.objects), before)
        self.assertEqual(self.storage.uploads, [])
        self.assertEqual(self.db.query(ResumeModel).count(), 3)

    async def test_image_attachment_cannot_be_viewed_or_parsed(self) -> None:
        """非 Word/PDF 附件不能预览或解析，拒绝时不访问 OSS 或创建任务。"""
        self.sign_in("hr")
        self.storage.objects["old.png"] = b"\x89PNG\r\n\x1a\n"
        self.storage.content_types["old.png"] = "image/png"
        with self.db.begin():
            self.db.get(ResumeModel, "a").file_path = "old.png"
        self.assertEqual((await self.http.get("/media/old.png")).status_code, 404)
        self.assertEqual(self.storage.reads, [])
        result = await self.http.post("/candidate/resume/parse", json={"resume_id": "a"})
        self.assertEqual(result.status_code, 400)
        self.cache.set_task_info.assert_not_awaited()

    async def test_upload_removes_partial_and_uncommitted_files(self) -> None:
        """上传超限或提交事务失败时，不留下部分内容或无记录的原件。"""
        self.sign_in("hr")
        originals = set(self.storage.objects)
        upload = "/candidate/resume/upload"
        oversized = {"file": ("large.pdf", b"%PDF-" + b"x" * 65536, "application/pdf")}
        with patch.object(settings, "RESUME_MAX_BYTES", 65536):
            self.assertEqual((await self.http.post(upload, files=oversized)).status_code, 413)
        self.assertEqual(set(self.storage.objects), originals)

        pdf = {"file": ("cv.pdf", self.storage.objects["a.pdf"], "application/octet-stream")}
        with patch.object(
            SQLiteSession, "flush", AsyncMock(side_effect=RuntimeError("write failed"))
        ):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                await self.http.post(upload, files=pdf)
        self.assertEqual(set(self.storage.objects), originals)
        self.assertEqual(self.db.query(ResumeModel).count(), 3)

    async def test_manual_scheduling_and_final_status(self):
        """人工排期写入北京时间，保护自动排期中的记录和已办结投递。"""
        self.sign_in("hr")
        with self.db.begin():
            for candidate_id in ("b", "c"):
                self.db.get(CandidateModel, candidate_id).status = Status.SCREENING_PASSED
                self.db.get(CandidateModel, candidate_id).screened_by_id = "hr"
            self.db.get(PositionModel, "b").department_id = "tech"
        route = "/candidate/c/status"
        payload = {"status": Status.WAITING_FOR_INTERVIEW, "scheduled_time": "2030-01-02T01:00:00Z"}
        self.assertEqual((await self.http.patch(route, json=payload)).status_code, 200)
        # b 与 c 使用同一默认面试官，重叠时段应拒绝，下一段起点可预约。
        competing = dict(payload, scheduled_time="2030-01-02T01:30:00Z")
        self.assertEqual(
            (await self.http.patch("/candidate/b/status", json=competing)).status_code, 409
        )
        competing["scheduled_time"] = "2030-01-02T02:00:00Z"
        self.assertEqual(
            (await self.http.patch("/candidate/b/status", json=competing)).status_code, 200
        )
        with self.db.begin():
            interview = self.db.get(CandidateModel, "c").interviews
            self.assertEqual(interview.scheduled_time.hour, 9)
            self.assertEqual(interview.interviewer_id, "original")
            interview.scheduling_status = InterviewSchedulingStatusEnum.NOTIFYING
        self.sign_in("original")
        result = {
            "status": Status.INTERVIEW_PASSED,
            "feedback": "专业面试通过，项目经验符合岗位要求",
        }
        self.assertEqual((await self.http.patch(route, json=result)).status_code, 409)
        with self.db.begin():
            interview.scheduling_status = InterviewSchedulingStatusEnum.NOTIFIED
        self.assertEqual((await self.http.patch(route, json=result)).status_code, 200)
        self.sign_in("hr")
        self.assertEqual(
            (await self.http.patch(route, json={"status": Status.HIRED})).status_code, 200
        )
        self.assertEqual(
            (await self.http.patch(route, json={"status": Status.REJECTED})).status_code, 400
        )

    async def test_oauth_state_requires_original_browser(self):
        """绑定回调必须匹配原浏览器且能消费尚未过期的一次性凭据。"""
        self.sign_in("assigned")
        self.cache.issue_oauth_state.return_value = "one-time-state"
        with patch.object(settings, "BACKEND_BASE_URL", "http://test/api"):
            payload = (await self.http.get("/user/dingtalk/authorize")).json()
        params = parse_qs(urlparse(payload["authorize_url"]).query)
        self.assertEqual(params["state"], ["one-time-state"])
        self.assertEqual(params["redirect_uri"], ["http://test/api/user/dingtalk/callback"])
        route = "/user/dingtalk/callback"
        result = await self.http.get(route, params={"state": "assigned", "authCode": "unused"})
        self.assertEqual(result.status_code, 400)
        self.cache.consume_oauth_state.assert_not_awaited()
        self.cache.consume_oauth_state.return_value = None
        result = await self.http.get(
            route, params={"state": "one-time-state", "authCode": "unused"}
        )
        self.assertEqual(result.status_code, 400)
        self.cache.consume_oauth_state.assert_awaited_once_with("one-time-state")

    async def test_oauth_binding_and_replay(self):
        """绑定成功后清除授权 Cookie 并直达前端设置页，回放回调不会再次兑换令牌。"""
        with self.db.begin():
            self.db.get(UserModel, "assigned").is_hiring_manager = False
        self.sign_in("assigned")
        self.cache.issue_oauth_state.return_value = "opaque-state"
        self.cache.consume_oauth_state.side_effect = ["assigned", None]
        self.oauth_http.post.return_value = httpx.Response(
            200, json={"accessToken": "mock", "refreshToken": "mock", "expireIn": 7200}
        )
        self.oauth_http.get.return_value = httpx.Response(
            200,
            json={
                "nick": "Test HR",
                "mobile": "10000000000",
                "openId": "open",
                "unionId": "union",
            },
        )
        with (
            patch.object(settings, "BACKEND_BASE_URL", "http://test/api"),
            patch.object(settings, "FRONTEND_BASE_URL", "https://hr.example.org/portal/"),
        ):
            await self.http.get("/user/dingtalk/authorize")
            self.assertEqual(self.http.cookies.get("ding_oauth_state"), "opaque-state")
            params = {"state": "opaque-state", "authCode": "provider-code"}
            first = await self.http.get("/user/dingtalk/callback", params=params)
            self.assertEqual(first.status_code, 303)
            self.assertEqual(
                first.headers["location"], "https://hr.example.org/portal/settings?section=security"
            )
            self.assertNotIn("ding_oauth_state", self.http.cookies)
            account = (await self.http.get("/user/dingtalk/account")).json()
            self.assertEqual(account["dingding_user"]["user_id"], "assigned")
            self.assertEqual(account["dingding_user"]["nick"], "Test HR")
            replay = await self.http.get(
                "/user/dingtalk/callback",
                params=params,
                headers={"Cookie": "ding_oauth_state=opaque-state"},
            )
        self.assertEqual(replay.status_code, 400)
        self.oauth_http.post.assert_awaited_once()
        tokens = self.cache.set_dingtalk_info.await_args.args[0]
        self.assertEqual((tokens.user_id, tokens.union_id), ("assigned", "union"))
        self.assertTrue(tokens.access_valid)

    async def test_seed_rotation_requires_matching_role(self):
        """默认不改已有账户，显式轮换后密码可验证，邮箱角色冲突不会提权。"""

        @asynccontextmanager
        async def session_factory():
            yield SQLiteSession(self.db)

        secret = secrets.token_urlsafe(18)
        with (
            patch.object(init_data, "AsyncSessionFactory", session_factory),
            patch.multiple(
                settings,
                HR_SEED_ADMIN_EMAIL="admin@example.org",
                HR_SEED_ADMIN_PASSWORD=SecretStr(secret),
                HR_SEED_HR_EMAIL=None,
                HR_SEED_HR_PASSWORD=None,
            ),
        ):
            await init_data.init_user()
            with self.db.begin():
                self.assertEqual(self.db.get(UserModel, "admin").password, "unused")
            await init_data.init_user(rotate_existing=True)
            with self.db.begin():
                self.assertTrue(self.db.get(UserModel, "admin").check_password(secret))
            with patch.object(settings, "HR_SEED_ADMIN_EMAIL", "assigned@example.org"):
                with self.assertRaisesRegex(ValueError, "角色不符"):
                    await init_data.init_user(rotate_existing=True)
            with self.db.begin():
                self.assertFalse(self.db.get(UserModel, "assigned").is_superuser)
