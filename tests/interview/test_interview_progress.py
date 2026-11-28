"""
@Time : 2026/11/14 21:55
@Author : yuxin
@description : 验证页面和招聘助手的统一面试结果及访问范围。
@highlights : 用隔离数据库核对真实邀约、预约、积压回信，确保不读取邮件正文。
@problem : 不连接真实数据库、邮箱或日历。
"""

import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from models.email.reply import MailReply, ReplyStatus
from models.interview.model import InterviewModel, InterviewProposal, InterviewSchedulingStatusEnum
from models.user.model import UserModel, UserStatus
from router.candidate.routes import get_candidate_list
from schemas.candidate.candidate_schema import CandidateListRespSchema, InterviewSummarySchema
from services.assistant.data import AssistantDataService
from services.interview.progress import get_interview_progress
from tests.assistant import test_assistant as fixtures


class InterviewProgressTests(unittest.IsolatedAsyncioTestCase):
    """复用部门和投递夹具，覆盖结果一致性、授权及固定查询数量。"""

    asyncSetUp = fixtures.AssistantTests.asyncSetUp

    async def test_scheduling_status_preserves_database_and_response_fields(self) -> None:
        """新 ORM 字段正确读写原列，候选人摘要和预约进度沿用接口字段及状态值。"""
        with Session(self.engine) as session, session.begin():
            session.add(
                InterviewModel(id="status-check", candidate_id="a", interviewer_id="interviewer")
            )
        self.assertEqual(
            InterviewModel.scheduling_status.property.columns[0].name, "automation_state"
        )
        for status in (None, *InterviewSchedulingStatusEnum):
            with self.subTest(status=status):
                with Session(self.engine) as session, session.begin():
                    interview = session.get(InterviewModel, "status-check")
                    interview.scheduling_status = status
                with Session(self.engine) as session:
                    summary = InterviewSummarySchema.model_validate(
                        session.get(InterviewModel, "status-check")
                    ).model_dump(mode="json")
                async with self.sessions() as session:
                    actor = await session.get(UserModel, "hr")
                    progress = (await get_interview_progress(session, actor, ["a"]))["a"]
                expected = status.value if status else None
                self.assertEqual(summary["automation_state"], expected)
                self.assertEqual(
                    progress.model_dump(mode="json")["appointment"]["automation_state"], expected
                )
                self.assertEqual(
                    InterviewSummarySchema.model_validate(summary).model_dump(mode="json"), summary
                )
                self.assertNotIn("scheduling_status", summary)

    async def test_page_and_assistant_read_the_same_business_facts(self) -> None:
        """处理完成与通知不确定分别呈现，旧的人工核对回信不被最新记录掩盖。"""
        with Session(self.engine) as session, session.begin():
            session.add_all(
                [
                    InterviewProposal(
                        candidate_id="a",
                        version=1,
                        interviewer_id="interviewer",
                        proposed_time=self.time.replace(tzinfo=None),
                        message_id="<first>",
                        delivery="sent",
                    ),
                    InterviewProposal(
                        candidate_id="a",
                        version=2,
                        interviewer_id="interviewer",
                        proposed_time=self.time.replace(tzinfo=None),
                        message_id="<second>",
                        delivery="rejected",
                    ),
                    InterviewModel(
                        candidate_id="a",
                        interviewer_id="interviewer",
                        scheduled_time=self.time.replace(tzinfo=None),
                        scheduling_status=InterviewSchedulingStatusEnum.NOTIFY_UNCERTAIN,
                    ),
                ]
            )
            for uid, status in enumerate(
                (ReplyStatus.REVIEW, ReplyStatus.PENDING, ReplyStatus.DONE), 1
            ):
                session.add(
                    MailReply(
                        mailbox="box",
                        validity=1,
                        uid=uid,
                        application_id="a",
                        status=status,
                        payload={"body": "不应出现在查询结果的正文"},
                        error="私有错误",
                        token="私有令牌",
                    )
                )
        backend = AssistantDataService(self.service, "hr", self.conversation_id, "test-run")
        data = await backend.get_candidates(["a"])
        actual = data["candidates"][0]["interview_progress"]
        async with self.sessions() as session:
            actor = await session.get(UserModel, "hr")
            _ = actor.managed_departments
        async with self.sessions() as session:
            page = await get_candidate_list(
                page=1,
                size=10,
                position_id=None,
                status=None,
                candidate_id="a",
                keyword="",
                session=session,
                current_user=actor,
            )
        page = CandidateListRespSchema.model_validate(page).model_dump(mode="json")
        self.assertEqual(page["candidates"][0]["interview_progress"], actual)
        self.assertEqual(actual["latest_invitation"]["delivery"], "rejected")
        self.assertEqual(actual["latest_invitation"]["version"], 2)
        self.assertEqual(actual["appointment"]["automation_state"], "notify_uncertain")
        self.assertEqual(actual["replies"]["latest_status"], "done")
        self.assertEqual(actual["replies"]["review_count"], 1)
        self.assertEqual(actual["replies"]["pending_count"], 1)
        for private in ("私有", "不应出现在查询结果的正文", "payload", "token", "message_id"):
            self.assertNotIn(private, str(actual))

    async def test_progress_checks_scope_before_reading_related_results(self) -> None:
        """混入部门外 ID 时整批拒绝；管理员可读，停用账号不可读。"""
        async with self.sessions() as session:
            actor = await session.get(UserModel, "hr")
            with patch.object(session, "execute", wraps=session.execute) as execute:
                with self.assertRaises(HTTPException) as denied:
                    await get_interview_progress(session, actor, ["a", "b"])
                self.assertEqual(denied.exception.status_code, 404)
                self.assertEqual(execute.await_count, 1)
            admin = await session.get(UserModel, "admin")
            self.assertEqual(
                set(await get_interview_progress(session, admin, ["a", "b"])), {"a", "b"}
            )
            admin.status = UserStatus.BLOCKED
            with self.assertRaises(HTTPException) as inactive:
                await get_interview_progress(session, admin, ["a"])
            self.assertEqual(inactive.exception.status_code, 403)
        backend = AssistantDataService(self.service, "hr", self.conversation_id, "test-run")
        self.assertIn(
            "error", await backend.call_tool("get_candidates", {"candidate_ids": ["a", "b"]})
        )

    async def test_progress_query_count_is_bounded_and_missing_records_stay_empty(self) -> None:
        """单笔与多笔共用四次批量查询，不把无回信或无预约误报为成功。"""
        async with self.sessions() as session:
            actor = await session.get(UserModel, "hr")
            for ids in (["a"], ["a", "c", "d"]):
                with patch.object(session, "execute", wraps=session.execute) as execute:
                    results = await get_interview_progress(session, actor, ids)
                    self.assertEqual(execute.await_count, 4)
                for result in results.values():
                    self.assertIsNone(result.appointment)
                    self.assertIsNone(result.latest_invitation)
                    self.assertIsNone(result.replies.latest_status)
            with self.assertRaises(ValueError):
                await get_interview_progress(session, actor, [str(n) for n in range(101)])

    async def test_assigned_employee_only_reads_own_interview_progress(self) -> None:
        """普通员工仅可读取分配给自己的投递，结果查询不扩展员工数据范围。"""
        with Session(self.engine) as session, session.begin():
            session.add(
                InterviewModel(
                    candidate_id="a",
                    interviewer_id="staff",
                    scheduled_time=self.time.replace(tzinfo=None),
                    scheduling_status=InterviewSchedulingStatusEnum.NOTIFIED,
                )
            )
        async with self.sessions() as session:
            staff = await session.get(UserModel, "staff")
            self.assertIn("a", await get_interview_progress(session, staff, ["a"]))
            with self.assertRaises(HTTPException):
                await get_interview_progress(session, staff, ["c"])
