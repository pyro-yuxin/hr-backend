"""
@Time : 2026/11/10 17:00
@Author : yuxin
@module : 验证用人负责人、HR 及实际面试官的职责隔离和旧数据复核。
@description : 验证用人负责人、HR 及实际面试官的职责隔离和旧数据复核。
@highlights : 使用真实 API、内存数据库、独立事务及邮件替身验证完整筛选与面试流程。
@problem : 不访问真实模型、邮箱或 PostgreSQL，不模拟数据库行锁竞争。
"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, selectinload

from tests import load_test_settings

load_test_settings()

from dependencies.common.resources import get_session_factory, get_session_instance
from dependencies.user.auth import get_current_user
from models import Base
from models.candidate.model import CandidateModel, CandidateScoreModel, ResumeModel
from models.candidate.model import CandidateScoreStateEnum as ScoreState
from models.candidate.model import CandidateStatusEnum as Status
from models.interview.model import (
    InterviewModel,
    InterviewResultEnum,
    InterviewSchedulingStatusEnum,
)
from models.organization.position import PositionModel
from models.user.model import DepartmentModel, UserModel, UserStatus
from router.candidate import routes as candidate_router
from router.position import routes as position_router
from router.user import routes as user_router
from schemas.candidate.assessment_schema import AgentCandidateSchema, AgentCandidateScoreSchema
from schemas.candidate.candidate_schema import CandidateSchema
from services.candidate.score_queue import CandidateScoreQueue
from services.common.cache import HRCache
from services.interview.service import InterviewService
from settings import settings
from tasks.candidate.scoring import CandidateScoreRunner
from tests.assistant.test_assistant import SQLiteSessions


class RecruitmentResponsibilitiesTests(unittest.IsolatedAsyncioTestCase):
    """通过用户可达入口验证角色分工和邮件发送前的真实人工确认。"""

    async def asyncSetUp(self) -> None:
        """建立三类角色及互相独立的创建人、默认面试官、实际面试官。"""
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.sessions = SQLiteSessions(self.engine)
        self.actor = "hr"
        with Session(self.engine) as session, session.begin():
            department = DepartmentModel(id="tech", name="技术部")
            session.add(department)
            for name in ("admin", "hr", "manager", "interviewer", "other", "creator"):
                user = UserModel(
                    id=name,
                    username=name,
                    realname=name,
                    email=f"{name}@example.org",
                    _password="unused",
                    department_id="tech",
                    status=UserStatus.ACTIVE,
                    is_hr=name in {"hr", "other"},
                    is_superuser=name == "admin",
                    is_hiring_manager=name in {"manager", "interviewer"},
                )
                if name == "hr":
                    user.managed_departments = [department]
                session.add(user)
            session.add(
                PositionModel(
                    id="job",
                    title="开发",
                    requirements="Python",
                    department_id="tech",
                    creator_id="creator",
                    publisher_id="hr",
                    interviewer_id="interviewer",
                    publication_status="published",
                )
            )
            for key in ("pending", "low", "legacy", "waiting"):
                session.add(ResumeModel(id=key, file_path=f"{key}.pdf", uploader_id="hr"))
                session.add(
                    CandidateModel(
                        id=key,
                        name="测试候选人",
                        email=f"{key}@example.org",
                        position_id="job",
                        resume_id=key,
                        creator_id="hr",
                        screened_by_id="hr" if key == "waiting" else None,
                        status=Status.WAITING_FOR_INTERVIEW
                        if key == "waiting"
                        else Status.SCREENING_PASSED
                        if key == "legacy"
                        else Status.APPLICATION,
                    )
                )
            session.add(
                InterviewModel(
                    candidate_id="waiting",
                    interviewer_id="other",
                    result=InterviewResultEnum.PENDING,
                )
            )
        self.time = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=2)).replace(
            microsecond=0
        )
        self.interviews = AsyncMock(spec=InterviewService)
        self.interviews.available_times.return_value = [
            (self.time.isoformat(), (self.time + timedelta(hours=1)).isoformat())
        ]

        async def send(candidate, *_args):
            with Session(self.engine) as session:
                persisted = session.get(CandidateModel, candidate.id)
                self.assertEqual(persisted.status, Status.SCREENING_PASSED)
                self.assertEqual(persisted.screened_by_id, "hr")
                self.assertIsNotNone(persisted.screened_at)
            return "面试邀请已发送，请等待候选人回复。"

        self.interviews.send_proposal.side_effect = send
        app = FastAPI()
        self.app = app
        app.state.assistant = SimpleNamespace(interviews=self.interviews)
        app.state.recruiting_slots = asyncio.BoundedSemaphore(4)
        for router in (candidate_router.router, position_router.router, user_router.router):
            app.include_router(router)

        async def actor():
            with Session(self.engine) as session:
                return session.scalar(
                    select(UserModel)
                    .where(UserModel.id == self.actor)
                    .options(selectinload(UserModel.managed_departments))
                )

        async def session_dependency():
            async with self.sessions() as session:
                yield session

        app.dependency_overrides[get_current_user] = actor
        app.dependency_overrides[get_session_instance] = session_dependency
        app.dependency_overrides[get_session_factory] = lambda: self.sessions
        self.api = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test")
        self.addAsyncCleanup(self.api.aclose)

    async def test_ai_advice_cannot_decide_status_or_send_invitation(self) -> None:
        """高分和低分都保持待 HR 初筛，重复评分只保存一次。"""
        for key, value in (("pending", 9), ("low", 2)):
            score = AgentCandidateScoreSchema(
                work_experience_score=value,
                technical_skills_score=value,
                soft_skills_score=value,
                educational_background_score=value,
                project_experience_score=value,
                overall_score=value,
                summary="测试建议",
                strengths=[],
                weaknesses=[],
            )
            scorer = SimpleNamespace(ainvoke=AsyncMock(return_value=score))
            async with httpx.AsyncClient() as client:
                runner = CandidateScoreRunner(client, AsyncMock(), self.sessions)
                runner._score_model = scorer
                claim = await runner._queue.claim(key)
                await runner._process(claim)
                self.assertIsNone(await runner._queue.claim(key))
            scorer.ainvoke.assert_awaited_once()
            with Session(self.engine) as session:
                self.assertEqual(session.get(CandidateModel, key).status, Status.APPLICATION)
                self.assertIsNone(session.get(CandidateModel, key).screened_by_id)
                self.assertEqual(
                    session.scalar(
                        select(func.count(CandidateScoreModel.id)).where(
                            CandidateScoreModel.candidate_id == key
                        )
                    ),
                    1,
                )
            with Session(self.engine) as session, session.begin():
                session.get(CandidateModel, key).status = Status.SCREENING_PASSED
            self.assertEqual(
                (await self.api.get(f"/candidate/{key}/scoring")).json()["state"], "completed"
            )
        self.interviews.send_proposal.assert_not_awaited()

    async def test_public_scoring_requires_attachment_and_projects_only_qualifications(
        self,
    ) -> None:
        """自投评分使用原件履历和表单补充，联系信息、员工资料及仅含联系方式的提取结果不进入评分。"""
        with Session(self.engine) as session, session.begin():
            for key in ("pending", "low"):
                row = session.get(CandidateModel, key)
                row.creator = None
                row.work_experience = "申请人补充的开发经历"
            candidate = CandidateSchema.model_validate(session.get(CandidateModel, "pending"))
        resumes = AsyncMock()
        resumes.parse.return_value = AgentCandidateSchema(
            skills="附件独有的数据库技能", email="ocr@example.org"
        )
        score = AgentCandidateScoreSchema(
            work_experience_score=8,
            technical_skills_score=8,
            soft_skills_score=8,
            educational_background_score=8,
            project_experience_score=8,
            overall_score=8,
            summary="参考",
            strengths=[],
            weaknesses=[],
        )
        scorer = SimpleNamespace(ainvoke=AsyncMock(return_value=score))
        async with httpx.AsyncClient() as client:
            runner = CandidateScoreRunner(client, resumes, self.sessions)
            runner._score_model = scorer
            await runner._process(await runner._queue.claim(candidate.id))
            resumes.parse.assert_awaited_once_with(candidate.resume.file_path, candidate.id)
            content = scorer.ainvoke.await_args.args[0][-1]["content"]
            for expected in ("附件独有的数据库技能", "申请人补充的开发经历", "Python"):
                self.assertIn(expected, content)
            for private in (
                "@example.org",
                "interviewer",
                "creator",
                "测试候选人",
                "is_hr",
                "pending.pdf",
            ):
                self.assertNotIn(private, content)
            resumes.parse.return_value = AgentCandidateSchema(email="ocr@example.org")
            await runner._process(await runner._queue.claim("low"))
            self.assertEqual(scorer.ainvoke.await_count, 1)
            with Session(self.engine) as session:
                self.assertEqual(session.get(CandidateModel, "low").score_state, ScoreState.FAILED)
                self.assertIn("履历", session.get(CandidateModel, "low").score_error)
                original = session.get(CandidateModel, "pending")
                self.assertEqual(original.work_experience, "申请人补充的开发经历")
                self.assertIsNone(original.skills)

    async def test_score_lease_reserves_time_for_saving_results_and_timeouts(self) -> None:
        """领取前等待不扣除执行预算；模型到达时限后，短暂提交窗口内仍保存建议或真实超时原因。"""
        queue = CandidateScoreQueue(self.sessions)
        lookup = datetime(2026, 1, 1, 10)
        locked = lookup + timedelta(minutes=10)
        finalize = locked + timedelta(
            seconds=settings.CANDIDATE_TASK_TIMEOUT + settings.CANDIDATE_SCORE_FINALIZE_TIMEOUT / 2
        )
        score = AgentCandidateScoreSchema(
            work_experience_score=7,
            technical_skills_score=7,
            soft_skills_score=7,
            educational_background_score=7,
            project_experience_score=7,
            overall_score=7,
            summary="合成建议",
            strengths=[],
            weaknesses=[],
        )
        clock = "services.candidate.score_queue._utc_now"
        for key in ("pending", "low"):
            with patch(clock, side_effect=(lookup, locked)):
                claim = await queue.claim(key)
            with patch(clock, return_value=finalize):
                self.assertIsNone(await queue.claim(key))
                if key == "pending":
                    await queue.finish(claim, score)
                else:
                    await queue.finish(claim, error="评分任务超时，请稍后补算")
        with Session(self.engine) as session:
            self.assertEqual(
                session.get(CandidateModel, "pending").score_state, ScoreState.COMPLETED
            )
            self.assertEqual(
                session.get(CandidateModel, "low").score_error, "评分任务超时，请稍后补算"
            )

    async def test_interrupted_score_is_retryable_and_old_claim_cannot_write(self) -> None:
        """中断任务只在 HR 请求后重算，重复请求和迟到的旧任务均不覆盖当前领取。"""
        queue = CandidateScoreQueue(self.sessions)
        old = await queue.claim("pending")
        self.assertIsNone(await queue.claim("pending"))
        with Session(self.engine) as session, session.begin():
            session.get(CandidateModel, "pending").score_claim_until = datetime.now(UTC).replace(
                tzinfo=None
            ) - timedelta(seconds=1)
        await queue.claim("pending")
        url = "/candidate/pending/scoring"
        self.actor = "manager"
        self.assertFalse((await self.api.get(url)).json()["can_retry"])
        self.assertEqual((await self.api.post(url + "/retry")).status_code, 403)
        self.actor = "hr"
        self.assertTrue((await self.api.get(url)).json()["can_retry"])
        for _ in range(2):
            self.assertEqual((await self.api.post(url + "/retry")).json()["state"], "pending")
        current = await queue.claim("pending")
        self.assertNotEqual(current.token, old.token)
        await queue.finish(old, error="过期失败")
        self.assertEqual((await self.api.get(url)).json()["state"], "running")
        with Session(self.engine) as session, session.begin():
            session.get(CandidateModel, "pending").status = Status.SCREENING_PASSED
        await queue.finish(current, error="模型失败")
        self.assertEqual((await self.api.get(url)).json()["state"], "skipped")
        self.assertEqual((await self.api.post(url + "/retry")).status_code, 409)

    async def test_restarted_worker_reads_pending_work_without_repeating_failures(self) -> None:
        """新 Worker 自动处理已提交投递，外部服务失败只记录一次，不立即重放。"""
        with Session(self.engine) as session, session.begin():
            session.get(CandidateModel, "low").score_state = ScoreState.FAILED
        async with httpx.AsyncClient() as client:
            runner = CandidateScoreRunner(client, AsyncMock(), self.sessions)
            with (
                patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 1),
                patch.object(runner, "_evaluate", AsyncMock(side_effect=TimeoutError)) as evaluate,
            ):
                async with runner.workers(), asyncio.timeout(5):
                    while (await self.api.get("/candidate/pending/scoring")).json()[
                        "state"
                    ] != "failed":
                        await asyncio.sleep(0.01)
                evaluate.assert_awaited_once()
        with Session(self.engine) as session:
            pending = session.get(CandidateModel, "pending")
            self.assertEqual(pending.score_state, ScoreState.FAILED)
            self.assertIn("超时", pending.score_error)
            self.assertIsNone(pending.score_claim)

    async def test_creation_succeeds_while_scoring_and_request_capacity_are_full(self) -> None:
        """评分协程与解析名额均满时仍能幂等录入，新增投递保持待评分。"""
        with Session(self.engine) as session, session.begin():
            session.add(ResumeModel(id="queued", file_path="queued.pdf", uploader_id="hr"))
        slots = self.app.state.recruiting_slots = asyncio.BoundedSemaphore(1)
        await slots.acquire()
        busy, blocked = asyncio.Event(), asyncio.Event()
        started = 0

        async def evaluate(_candidate: CandidateSchema) -> None:
            nonlocal started
            started += 1
            if started == 2:
                busy.set()
            await blocked.wait()

        try:
            async with httpx.AsyncClient() as client:
                runner = CandidateScoreRunner(client, AsyncMock(), self.sessions)
                with (
                    patch.object(settings, "CANDIDATE_SCORE_CONCURRENCY", 2),
                    patch.object(runner, "_evaluate", side_effect=evaluate),
                ):
                    async with asyncio.timeout(5), runner.workers():
                        await busy.wait()
                        payload = {
                            "position_id": "job",
                            "resume_id": "queued",
                            "name": "王宁",
                            "email": "queued@example.org",
                        }
                        for _ in range(2):
                            response = await self.api.post("/candidate/create", json=payload)
                            self.assertEqual(response.status_code, 200, response.text)
                        with Session(self.engine) as session:
                            candidate = session.scalars(
                                select(CandidateModel).where(CandidateModel.resume_id == "queued")
                            ).one()
                            self.assertEqual(candidate.score_state, ScoreState.PENDING)
                            self.assertEqual(candidate.status, Status.APPLICATION)
                        self.assertEqual(started, 2)
                        self.assertTrue(slots.locked())
                    with Session(self.engine) as session:
                        for key in ("pending", "low"):
                            candidate = session.get(CandidateModel, key)
                            self.assertEqual(candidate.score_state, ScoreState.RUNNING)
                            self.assertIsNotNone(candidate.score_claim)
        finally:
            slots.release()

    async def test_invitation_requires_interviewer_calendar_authorization_before_writes(
        self,
    ) -> None:
        """通过真实初筛与日历读取入口验证未绑定、授权过期均有提示，并且不改状态或发信。"""
        cache = AsyncMock(spec=HRCache)
        cache.get_dingtalk_info.return_value = None
        body = {"status": Status.SCREENING_PASSED.value, "scheduled_time": self.time.isoformat()}
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: self.fail("不应访问钉钉"))
        ) as client:
            service = InterviewService(client, cache, self.sessions)
            self.app.state.assistant.interviews = service
            with patch.object(service, "send_proposal", new_callable=AsyncMock) as send:
                result = await self.api.patch("/candidate/pending/status", json=body)
                self.assertEqual(result.status_code, 409, result.text)
                self.assertIn("面试官「interviewer」尚未绑定钉钉", result.json()["detail"])
                cache.get_dingtalk_info.assert_not_awaited()
                with patch(
                    "repository.user.repository.UserRepo.get_dingding_user",
                    new_callable=AsyncMock,
                    return_value=SimpleNamespace(union_id="synthetic"),
                ):
                    result = await self.api.patch("/candidate/pending/status", json=body)
                self.assertEqual(result.status_code, 409, result.text)
                self.assertIn("授权已过期", result.json()["detail"])
                send.assert_not_awaited()
        with Session(self.engine) as session:
            application = session.get(CandidateModel, "pending")
            self.assertEqual(application.status, Status.APPLICATION)
            self.assertIsNone(application.screened_by_id)

    async def test_calendar_outage_preserves_application_before_sending(self) -> None:
        """上游日历超时返回可重试提示，不能提交筛选决定或重复发信。"""
        self.interviews.available_times.side_effect = httpx.ReadTimeout("synthetic")
        response = await self.api.patch(
            "/candidate/pending/status",
            json={
                "status": Status.SCREENING_PASSED.value,
                "scheduled_time": self.time.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("尚未发送", response.json()["detail"])
        self.interviews.send_proposal.assert_not_awaited()
        with Session(self.engine) as session:
            self.assertEqual(session.get(CandidateModel, "pending").status, Status.APPLICATION)

    async def test_hr_confirmation_commits_before_invitation_and_rechecks_legacy_results(
        self,
    ) -> None:
        """HR 确认才发送邀请，旧的自动通过结果仍需记录真实人工确认人。"""
        body = {"status": Status.SCREENING_PASSED.value, "scheduled_time": self.time.isoformat()}
        for actor in ("manager", "interviewer"):
            self.actor = actor
            self.assertEqual(
                (await self.api.patch("/candidate/pending/status", json=body)).status_code, 403
            )
        self.interviews.send_proposal.assert_not_awaited()
        self.actor = "hr"
        for key in ("pending", "legacy"):
            response = await self.api.patch(f"/candidate/{key}/status", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("邀请已发送", response.json()["invitation_message"])
        self.assertEqual(self.interviews.send_proposal.await_count, 2)

    async def test_only_actual_interviewer_can_record_results(self) -> None:
        """HR 和岗位默认面试官不能替代已有预约的实际面试官。"""
        body = {"status": Status.INTERVIEW_PASSED.value, "feedback": "项目经验和技术面试符合要求"}
        for actor in ("hr", "manager", "interviewer"):
            self.actor = actor
            self.assertIn(
                (await self.api.patch("/candidate/waiting/status", json=body)).status_code,
                (403, 404),
            )
        self.actor = "other"
        response = await self.api.patch("/candidate/waiting/status", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        with Session(self.engine) as session:
            self.assertEqual(
                session.get(CandidateModel, "waiting").interviews.feedback, body["feedback"]
            )
        self.assertEqual(
            (
                await self.api.patch(
                    "/candidate/waiting/status", json={"status": Status.HIRED.value}
                )
            ).status_code,
            403,
        )
        self.actor = "hr"
        self.assertEqual(
            (
                await self.api.patch(
                    "/candidate/waiting/status", json={"status": Status.HIRED.value}
                )
            ).status_code,
            200,
        )

    async def test_refusal_releases_slot_and_preserves_booking_history(self) -> None:
        """拒面以及后续拒聘均释放时段，查询与新预约一致，原预约仍可追溯。"""
        start = self.time.replace(hour=10, minute=0, second=0)
        with Session(self.engine) as session, session.begin():
            session.get(CandidateModel, "waiting").interviews.scheduled_time = start.replace(
                tzinfo=None
            )
            session.get(CandidateModel, "legacy").screened_by_id = "hr"
            session.get(PositionModel, "job").interviewer_id = "other"
        interviews = InterviewService(self.api, AsyncMock(spec=HRCache), self.sessions)
        booking = {
            "status": Status.WAITING_FOR_INTERVIEW.value,
            "scheduled_time": start.isoformat(),
        }
        self.assertEqual(
            (await self.api.patch("/candidate/legacy/status", json=booking)).status_code, 409
        )
        with (
            patch.object(
                interviews, "_get_dingding_credentials", AsyncMock(return_value=("id", "token"))
            ),
            patch.object(interviews._calendar, "get_calendar_list", AsyncMock(return_value=[])),
        ):
            for status in (Status.REFUSED_INTERVIEW, Status.REJECTED):
                response = await self.api.patch(
                    "/candidate/waiting/status", json={"status": status.value}
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(
                    start.isoformat(),
                    [left for left, _ in await interviews.available_times("other")],
                )
        self.assertEqual(
            (await self.api.patch("/candidate/legacy/status", json=booking)).status_code, 200
        )
        with Session(self.engine) as session:
            self.assertEqual(
                session.get(CandidateModel, "waiting").interviews.scheduled_time,
                start.replace(tzinfo=None),
            )

    async def test_refused_dingtalk_booking_retries_same_event_once(self) -> None:
        """创建日程时记录事件及所属日历；拒面后的失败、重试及重复回执都针对同一外部事件。"""
        deleted_paths: list[str] = []
        retry_started = asyncio.Event()
        finish_delete = asyncio.Event()

        async def calendar(request: httpx.Request) -> httpx.Response:
            """模拟创建成功、首次删除失败及重试成功，记录真实客户端构造的请求路径。"""
            if request.method == "GET":
                return httpx.Response(200, json={"events": []})
            if request.method == "POST":
                return httpx.Response(200, json={"id": "booked-event"})
            self.assertEqual(request.method, "DELETE")
            deleted_paths.append(request.url.path)
            if len(deleted_paths) == 1:
                return httpx.Response(503, json={"code": "TemporaryUnavailable"})
            retry_started.set()
            await finish_delete.wait()
            return httpx.Response(204)

        with Session(self.engine) as session, session.begin():
            row = session.get(CandidateModel, "legacy")
            row.screened_by_id = "hr"
            candidate = CandidateSchema.model_validate(row)
        async with httpx.AsyncClient(transport=httpx.MockTransport(calendar)) as client:
            service = InterviewService(client, AsyncMock(spec=HRCache), self.sessions)
            self.app.state.assistant.interviews = service
            with (
                patch.object(
                    service,
                    "_get_dingding_credentials",
                    AsyncMock(return_value=("calendar-owner", "token")),
                ),
                patch("services.interview.service.send_application_email", new_callable=AsyncMock),
            ):
                receipt = await service.confirm_application(
                    candidate, "interviewer", "开发", self.time.isoformat()
                )
                self.assertIn("确认邮件已发送", receipt)
                with Session(self.engine) as session, session.begin():
                    interview = session.get(CandidateModel, "legacy").interviews
                    self.assertEqual(interview.calendar_event_id, "booked-event")
                    self.assertEqual(interview.calendar_owner_id, "calendar-owner")
                    session.get(PositionModel, "job").interviewer_id = "other"
                declined = await self.api.patch(
                    "/candidate/legacy/status", json={"status": Status.REFUSED_INTERVIEW.value}
                )
                self.assertEqual(declined.status_code, 200, declined.text)
                self.assertTrue(declined.json()["cancellation_message"])
                with Session(self.engine) as session:
                    row = session.get(CandidateModel, "legacy")
                    self.assertEqual(row.status, Status.REFUSED_INTERVIEW)
                    self.assertEqual(
                        row.interviews.scheduling_status,
                        InterviewSchedulingStatusEnum.CANCEL_PENDING,
                    )
                    version = row.interviews.updated_at.isoformat()
                url = "/candidate/legacy/interview/cancellation"
                command = {"action": "retry", "expected_version": version}
                self.actor = "manager"
                self.assertEqual((await self.api.post(url, json=command)).status_code, 403)
                self.actor = "hr"
                retry = asyncio.create_task(self.api.post(url, json=command))
                try:
                    await asyncio.wait_for(retry_started.wait(), timeout=3)
                    self.assertEqual((await self.api.post(url, json=command)).status_code, 409)
                finally:
                    finish_delete.set()
                    response = await retry
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((await self.api.post(url, json=command)).status_code, 200)
                self.assertEqual(
                    deleted_paths,
                    ["/v1.0/calendar/users/calendar-owner/calendars/primary/events/booked-event"]
                    * 2,
                )
                with Session(self.engine) as session:
                    self.assertEqual(
                        session.get(CandidateModel, "legacy").interviews.scheduling_status,
                        InterviewSchedulingStatusEnum.CANCELLED,
                    )

    async def test_legacy_dingtalk_event_requires_manual_cancellation(self) -> None:
        """缺少外部标识的旧自动预约保留核对状态，HR 确认后重复回执不会发起外部请求。"""
        with Session(self.engine) as session, session.begin():
            interview = session.get(CandidateModel, "waiting").interviews
            interview.scheduled_time = self.time.replace(tzinfo=None)
            interview.scheduling_status = InterviewSchedulingStatusEnum.NOTIFIED
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: self.fail("旧日程不可自动删除"))
        ) as client:
            self.app.state.assistant.interviews = InterviewService(
                client, AsyncMock(spec=HRCache), self.sessions
            )
            declined = await self.api.patch(
                "/candidate/waiting/status", json={"status": Status.REFUSED_INTERVIEW.value}
            )
            self.assertEqual(declined.status_code, 200, declined.text)
            self.assertTrue(declined.json()["cancellation_message"])
            with Session(self.engine) as session:
                row = session.get(CandidateModel, "waiting").interviews
                self.assertEqual(row.scheduling_status, InterviewSchedulingStatusEnum.CANCEL_MANUAL)
                command = {
                    "action": "verified_cancelled",
                    "expected_version": row.updated_at.isoformat(),
                }
            url = "/candidate/waiting/interview/cancellation"
            for _ in range(2):
                result = await self.api.post(url, json=command)
                self.assertEqual(result.status_code, 200, result.text)
            with Session(self.engine) as session:
                self.assertEqual(
                    session.get(CandidateModel, "waiting").interviews.scheduling_status,
                    InterviewSchedulingStatusEnum.CANCELLED,
                )

    async def test_missing_interviewer_does_not_use_creator(self) -> None:
        """缺少明确面试官时阻止邀请，岗位创建人不会获得候选人访问权限。"""
        with Session(self.engine) as session, session.begin():
            session.get(PositionModel, "job").interviewer_id = None
        response = await self.api.patch(
            "/candidate/pending/status",
            json={
                "status": Status.SCREENING_PASSED.value,
                "scheduled_time": self.time.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.interviews.available_times.assert_not_awaited()
        self.interviews.send_proposal.assert_not_awaited()
        self.actor = "creator"
        self.assertEqual((await self.api.get("/candidate/list")).json()["candidates"], [])

    async def test_admin_can_assign_manager_and_department_together(self) -> None:
        """其他部门 HR 不可任免负责人，管理员可在同一请求分配部门和角色。"""
        self.actor = "other"
        self.assertEqual(
            (await self.api.patch("/user/me", json={"is_hiring_manager": True})).status_code, 422
        )
        self.actor = "hr"
        self.assertEqual(
            (
                await self.api.patch("/user/other/profile", json={"is_hiring_manager": True})
            ).status_code,
            403,
        )
        self.actor = "admin"
        with Session(self.engine) as session, session.begin():
            session.get(UserModel, "other").department = None
        response = await self.api.patch("/user/other/profile", json={"is_hiring_manager": True})
        self.assertEqual(response.status_code, 400, response.text)
        response = await self.api.patch(
            "/user/other/profile",
            json={
                "is_hiring_manager": True,
                "department_id": "tech",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["is_hiring_manager"])
        self.assertEqual(response.json()["department"]["id"], "tech")
