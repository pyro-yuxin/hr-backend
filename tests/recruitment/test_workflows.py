"""
@Time : 2026/11/03 16:27
@Author : yuxin
@description : 离线验证独立投递回信、日历时区和面试确认的外部操作顺序。
@highlights : 使用合成邮件、HTTP MockTransport 和状态替身覆盖常见失败和重放。
@problem : 不连接真实邮箱或钉钉。
"""

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from tests import load_test_settings
from utils.cache.redis_util import RedisUtil

load_test_settings()

from langchain_core.exceptions import OutputParserException
from langgraph.checkpoint.memory import InMemorySaver

from agents.common.chat_models import create_chat_model, create_structured_model
from workers.interview.agents.reply_agent import InterviewReplyAgent
from workers.interview.agents.reply_runtime import InterviewReplyRuntime
from workers.interview.agents.reply_tools import send_interview_email
from models.candidate.model import CandidateStatusEnum
from models.interview.model import InterviewSchedulingStatusEnum
from models.user.model import UserStatus
from schemas.candidate.assessment_schema import AgentCandidateScoreSchema
from schemas.candidate.candidate_schema import CandidateSchema
from schemas.common.cache_schema import DingTalkTokenInfoSchema
from schemas.organization.position_schema import PositionSchema
from services.candidate.scoring import create_score_model, score_application
from services.common.cache import HRCache
from services.dingtalk.service import DingTalkHttp
from services.email.application import application_subject
from workers.interview import replies as interview_replies
from services.interview import service as interview_service
from services.interview.service import InterviewService
from workers.interview.services.interview_service import BEIJING
from settings import settings
from tasks.candidate.scoring import CandidateScoreRunner


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    """覆盖同邮箱双投递、非可信来信、日程写入和确认邮件幂等。"""

    async def test_scoring_tasks_share_model_and_borrow_application_http_pool(self) -> None:
        """同一执行器的并发评分任务共用模型，并由应用管理 HTTP 客户端的生命周期。"""
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500)), trust_env=False
        ) as client:
            runner = CandidateScoreRunner(client, AsyncMock())
            with patch("tasks.candidate.scoring.score_application", AsyncMock()) as score:
                await asyncio.gather(
                    runner._evaluate(SimpleNamespace(id="a", creator="hr")),
                    runner._evaluate(SimpleNamespace(id="b", creator="hr")),
                )
                self.assertEqual(score.await_count, 2)
                self.assertIs(score.await_args_list[0].args[1], score.await_args_list[1].args[1])
                self.assertFalse(client.is_closed)

    async def test_structured_scoring_limits_requests_and_validates_both_models(self) -> None:
        """正常评分只请求一次，服务错误和无效分数各触发一次备用调用。"""
        score = AgentCandidateScoreSchema(
            work_experience_score=8,
            technical_skills_score=8,
            soft_skills_score=8,
            educational_background_score=8,
            project_experience_score=8,
            overall_score=8,
            summary="具备要求的开发经验",
            strengths=["Python"],
            weaknesses=[],
        )
        candidate = CandidateSchema.model_construct(
            skills="Python", position=PositionSchema.model_construct(title="开发")
        )
        for responses, expected_models in (
            (["valid"], ["primary"]),
            (["unavailable", "valid"], ["primary", "backup"]),
            (["invalid", "valid"], ["primary", "backup"]),
            (["invalid", "invalid"], ["primary", "backup"]),
        ):
            with self.subTest(responses=responses):
                calls = []

                def respond(request: httpx.Request) -> httpx.Response:
                    body = json.loads(request.content)
                    calls.append(body["model"])
                    result = responses[len(calls) - 1]
                    self.assertEqual(body["response_format"], {"type": "json_object"})
                    self.assertFalse(body["enable_thinking"])
                    self.assertNotIn("tools", body)
                    if result == "unavailable":
                        return httpx.Response(503, json={"error": {"message": "offline"}})
                    content = score.model_dump()
                    if result == "invalid":
                        content["overall_score"] = 11
                    return httpx.Response(
                        200,
                        json={
                            "id": "score-test",
                            "object": "chat.completion",
                            "created": 0,
                            "model": body["model"],
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {
                                        "role": "assistant",
                                        "content": json.dumps(content),
                                    },
                                }
                            ],
                        },
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(respond), trust_env=False
                ) as client:
                    with patch.multiple(
                        settings, CANDIDATE_SCORE_MODEL="primary", CANDIDATE_MODEL="backup"
                    ):
                        scorer = create_score_model(client)
                    if responses[-1] == "invalid":
                        with self.assertRaises(OutputParserException):
                            await score_application(candidate, scorer)
                    else:
                        self.assertEqual(await score_application(candidate, scorer), score)
                self.assertEqual(calls, expected_models)

    async def test_chat_models_borrow_one_http_client(self) -> None:
        """多个模型只借用同一个异步连接，配置不读取系统密钥且不额外创建同步客户端。"""
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "id": "offline",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "offline",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "完成"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), trust_env=False
        ) as client:
            with patch.dict(
                "os.environ",
                {"OPENAI_API_KEY": "unused-system-key", "OPENAI_ORG_ID": "unused-system-org"},
            ):
                models = [
                    create_chat_model(name, client, timeout=7)
                    for name in ("process-test", "score-test")
                ]
                for model in models:
                    self.assertIsNone(model.client)
                    self.assertIs(model.root_async_client._client, client)
                    self.assertEqual((await model.ainvoke("合成测试")).text, "完成")
            self.assertFalse(client.is_closed)
        self.assertEqual(
            [json.loads(request.content)["model"] for request in requests],
            ["process-test", "score-test"],
        )
        self.assertTrue(
            all(
                request.headers.get("Authorization") != "Bearer unused-system-key"
                for request in requests
            )
        )
        self.assertTrue(
            all(
                request.headers.get("OpenAI-Organization") != "unused-system-org"
                for request in requests
            )
        )

    async def test_chat_model_factory_hides_provider_specific_model_types(self) -> None:
        """OpenAI、Claude 和百炼由同一个工厂创建，结构化入口返回统一 Runnable。"""
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500)), trust_env=False
        ) as client:
            dashscope = create_chat_model("qwen-test", client, timeout=5)
            openai = create_chat_model("gpt-test", client, timeout=5, provider="openai")
            claude = create_chat_model("claude-test", client, timeout=5, provider="anthropic")
            structured = create_structured_model(
                "claude-test",
                client,
                provider="anthropic",
                schema=AgentCandidateScoreSchema,
                timeout=5,
            )
        self.assertEqual(type(dashscope).__name__, "ChatOpenAI")
        self.assertEqual(type(openai).__name__, "ChatOpenAI")
        self.assertEqual(type(claude).__name__, "ChatAnthropic")
        self.assertIsNotNone(structured)

    async def test_workflow_closes_owned_resources_on_success_and_setup_failure(self) -> None:
        """候选人工作流复用两种模型的同一 HTTP 池，启动失败和正常退出都会关闭所拥有资源。"""
        for setup_fails in (False, True):
            with self.subTest(setup_fails=setup_fails):
                closed_pools: list[bool] = []
                models = []
                client = httpx.AsyncClient(
                    transport=httpx.MockTransport(Mock(side_effect=AssertionError("意外远程请求"))),
                    trust_env=False,
                )

                @asynccontextmanager
                async def pool(_size: int):
                    try:
                        if setup_fails:
                            raise RuntimeError("合成检查点错误")
                        yield InMemorySaver()
                    finally:
                        closed_pools.append(True)

                def build_model(*args, **kwargs):
                    model = create_chat_model(*args, **kwargs)
                    models.append(model)
                    return model

                agent = InterviewReplyAgent(AsyncMock(spec=HRCache))
                with (
                    patch("workers.interview.agents.reply_agent.postgres_checkpointer", side_effect=pool),
                    patch(
                        "workers.interview.agents.reply_agent.create_agent_http_client", return_value=client
                    ),
                    patch(
                        "workers.interview.agents.reply_agent.create_chat_model", side_effect=build_model
                    ),
                ):
                    if setup_fails:
                        with self.assertRaises(RuntimeError):
                            await agent.__aenter__()
                    else:
                        async with agent:
                            self.assertIsNotNone(agent._graph)
                            self.assertIsNotNone(agent._runtime.interviews)
                            self.assertEqual(len(models), 2)
                            self.assertTrue(
                                all(model.root_async_client._client is client for model in models)
                            )
                            self.assertTrue(all(model.client is None for model in models))
                            self.assertFalse(client.is_closed)
                self.assertTrue(client.is_closed)
                self.assertEqual(closed_pools, [True])
                self.assertIsNone(agent._runtime)
                self.assertIsNone(agent._resources)

    async def test_scoring_is_advisory_and_does_not_change_screening_status(self) -> None:
        """验证不同推荐阈值下，模型的原始评分不改变投递的正式初筛状态。"""
        score = AgentCandidateScoreSchema(
            work_experience_score=7,
            technical_skills_score=7,
            soft_skills_score=7,
            educational_background_score=7,
            project_experience_score=7,
            overall_score=7,
            summary="合成匹配结果",
            strengths=["岗位技能"],
            weaknesses=["待核实项目职责"],
        )
        scorer = SimpleNamespace(ainvoke=AsyncMock(return_value=score))
        for threshold in (5, 7, 8):
            candidate = CandidateSchema.model_construct(
                id=f"application-{threshold}",
                skills="Python",
                status=CandidateStatusEnum.APPLICATION,
                position=PositionSchema.model_construct(title="开发"),
            )
            with (
                self.subTest(threshold=threshold),
                patch.object(settings, "CANDIDATE_SCORE_THRESHOLD", threshold),
            ):
                self.assertEqual(await score_application(candidate, scorer), score)
                self.assertEqual(candidate.status, CandidateStatusEnum.APPLICATION)
        self.assertEqual(scorer.ainvoke.await_count, 3)

    async def test_legacy_auto_passed_reply_requires_hr_confirmation(self) -> None:
        """即使发件人与投递匹配，旧自动通过记录没有 HR 确认时也不启动预约。"""

        @asynccontextmanager
        async def session():
            yield None

        candidate = SimpleNamespace(
            id="legacy",
            email="person@example.org",
            status=CandidateStatusEnum.SCREENING_PASSED,
            screened_by_id=None,
        )
        mail = EmailMessage()
        mail["From"] = "person@example.org"
        mail["Subject"] = application_subject("回复面试", "legacy")
        mail.set_content("同意面试时间")
        handler = AsyncMock()
        imap = SimpleNamespace(fetch_reply=AsyncMock(return_value=mail))
        with (
            patch.object(interview_replies, "AsyncSessionFactory", session),
            patch.object(
                interview_replies,
                "CandidateRepo",
                return_value=SimpleNamespace(get_by_id=AsyncMock(return_value=candidate)),
            ),
        ):
            await interview_replies.consume_reply(
                await interview_replies.read_reply(1, imap), handler
            )
        handler.assert_not_awaited()

    async def test_replies_are_routed_by_application_and_sender(self):
        """同一邮箱的两笔投递隔离，错误发件人和歧义主题不会进入模型。"""

        @asynccontextmanager
        async def session():
            yield None

        async def lookup(key):
            return SimpleNamespace(
                id=key,
                email="person@example.org",
                status=CandidateStatusEnum.SCREENING_PASSED,
                screened_by_id="hr",
                position=SimpleNamespace(
                    interviewer=SimpleNamespace(id="interviewer", status=UserStatus.ACTIVE)
                ),
            )

        agent = InterviewReplyAgent(AsyncMock(spec=HRCache))
        invoke = AsyncMock(return_value={})
        agent._graph = SimpleNamespace(ainvoke=invoke)
        agent._runtime = InterviewReplyRuntime(interviews=AsyncMock(spec=InterviewService))
        imap = SimpleNamespace(fetch_reply=AsyncMock())
        with (
            patch.object(interview_replies, "AsyncSessionFactory", session),
            patch.object(
                interview_replies, "CandidateRepo", return_value=SimpleNamespace(get_by_id=lookup)
            ),
            patch.object(
                interview_replies,
                "InterviewRepo",
                return_value=SimpleNamespace(
                    get_by_candidate_id=AsyncMock(return_value=None),
                    latest_proposal=AsyncMock(return_value=None),
                ),
            ),
            patch.object(
                interview_replies.CandidateSchema, "model_validate", side_effect=lambda obj: obj
            ),
        ):
            for subject, sender in [
                (application_subject("Re: 面试", "jobA"), "person@example.org"),
                (application_subject("Re: 面试", "jobB"), "person@example.org"),
                ("Re: [HR:jobA] [HR:jobB]", "person@example.org"),
                ("Re: 面试", "person@example.org"),
                ("Re: [HR:jobB]", "wrong@example.org"),
            ]:
                mail = EmailMessage()
                mail["From"] = sender
                mail["Subject"] = subject
                mail.set_content("确认")
                imap.fetch_reply.return_value = mail
                await interview_replies.consume_reply(
                    await interview_replies.read_reply(1, imap), agent.handle_verified_reply
                )
        self.assertEqual(
            [call.args[1]["configurable"]["thread_id"] for call in invoke.await_args_list],
            ["jobA", "jobB"],
        )
        self.assertTrue(
            all(call.kwargs["context"].from_verified_reply for call in invoke.await_args_list)
        )

    async def test_calendar_uses_collection_post_and_beijing_busy_times(self):
        """日历创建使用正确集合路径，全天与 UTC 返回值按北京时间换算。"""
        calls = []

        def dispatch(request):
            calls.append(request)
            return httpx.Response(200, json={"id": "event"})

        start = datetime(2027, 1, 5, 9, tzinfo=BEIJING)
        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
            await DingTalkHttp(client).create_calendar(
                "interviewer", "test", "面试", start, start + timedelta(hours=1)
            )
        self.assertEqual(calls[0].method, "POST")
        self.assertEqual(
            calls[0].url.path, "/v1.0/calendar/users/interviewer/calendars/primary/events"
        )
        slots = InterviewService.busy_times(
            [
                {
                    "start": {"dateTime": "2027-01-05T01:00:00Z"},
                    "end": {"dateTime": "2027-01-05T02:00:00Z"},
                },
                {"start": {"date": "2027-01-06"}, "end": {"date": "2027-01-07"}},
            ]
        )
        self.assertEqual(slots[0][0], start.replace(tzinfo=None))
        self.assertEqual(slots[1][0], datetime(2027, 1, 6))

    def test_interview_slots_respect_lunch_and_overlapping_events(self) -> None:
        """排期扣除相互重叠的日程，剩余一小时面试不能跨午休或关窗时间。"""
        day = datetime(2027, 1, 5)

        def at(hour: int, minute: int = 0) -> datetime:
            return day.replace(hour=hour, minute=minute)

        busy = [(at(15), at(14)), (at(14, 30), at(16, 30)), (at(10), at(11))]
        self.assertEqual(
            InterviewService.find_available_slot(busy, start_date=day, max_days_to_search=1),
            [
                (at(9), at(10)),
                (at(11), at(12)),
                (at(16, 30), at(17, 30)),
            ],
        )
        with self.assertRaises(ValueError):
            InterviewService.find_available_slot([], hour_interval=0)

    async def test_available_times_combines_calendar_and_booked_slots(self) -> None:
        """同一次排期查询复用注入的 HTTP、缓存及会话，并同时扣除钉钉和本地预约。"""
        day = (datetime.now(BEIJING) + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        requests = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.method == "POST":
                await asyncio.sleep(0)
                return httpx.Response(
                    200, json={"refreshToken": "next", "accessToken": "access", "expireIn": 7200}
                )
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "start": {"dateTime": day.replace(hour=9).isoformat()},
                            "end": {"dateTime": day.replace(hour=10).isoformat()},
                        }
                    ]
                },
            )

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(
                scalar=AsyncMock(return_value=SimpleNamespace(union_id="interviewer")),
                scalars=AsyncMock(return_value=[day.replace(hour=10, tzinfo=None)]),
            )

        cache = AsyncMock(spec=HRCache)
        # 旧缓存没有到期时间；两个并发调用共享刷新结果，后续命中缓存时直接查询日历。
        cache.get_dingtalk_info.return_value = DingTalkTokenInfoSchema(
            user_id="employee", refresh_token="previous", access_token="old"
        )
        cache.dingtalk_token_lock.return_value = asyncio.Lock()

        async def save(tokens: DingTalkTokenInfoSchema) -> None:
            cache.get_dingtalk_info.return_value = tokens

        cache.set_dingtalk_info.side_effect = save
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            service = InterviewService(client, cache, sessions=session)
            slots, other = await asyncio.gather(
                service.available_times("employee"), service.available_times("employee")
            )
            self.assertEqual(slots, other)
            self.assertEqual(await service.available_times("employee"), slots)
            self.assertFalse(client.is_closed)
        self.assertEqual(
            slots[0], (day.replace(hour=11).isoformat(), day.replace(hour=12).isoformat())
        )
        self.assertEqual([req.method for req in requests], ["POST", "GET", "GET", "GET"])
        self.assertEqual(requests[1].headers["x-acs-dingtalk-access-token"], "access")
        cache.set_dingtalk_info.assert_awaited_once()
        self.assertEqual(cache.set_dingtalk_info.await_args.args[0].user_id, "employee")

    async def test_proposal_uses_the_agent_runtime_cache(self) -> None:
        """同一投递和时段经工具重复协商时，共用所属进程的缓存，只发送一次。"""
        candidate = SimpleNamespace(id="job", name="测试", position=SimpleNamespace(title="职位"))
        start = (datetime.now(BEIJING) + timedelta(days=1)).replace(microsecond=0).isoformat()
        cache = AsyncMock(spec=HRCache)
        cache.reserve_proposal.side_effect = [True, False]

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(
                scalar=AsyncMock(return_value=CandidateStatusEnum.SCREENING_PASSED)
            )

        interviews = InterviewService(AsyncMock(spec=httpx.AsyncClient), cache, sessions=session)
        runtime = SimpleNamespace(
            context=InterviewReplyRuntime(
                interviews=interviews,
                candidate=candidate,
                interviewer=SimpleNamespace(id="interviewer"),
                from_verified_reply=True,
            ),
            state={"candidate": candidate, "position": SimpleNamespace(title="职位")},
        )
        proposal = SimpleNamespace(id="proposal", version=1, message_id="<proposal@example.org>")
        with (
            patch.object(
                interview_service, "send_application_email", new_callable=AsyncMock
            ) as send,
            patch.object(interviews, "_prepare_proposal", AsyncMock(return_value=proposal)),
            patch.object(interviews, "_finish_proposal", new_callable=AsyncMock),
        ):
            await send_interview_email.coroutine(start, runtime)
            await send_interview_email.coroutine(start, runtime)

        send.assert_awaited_once()
        self.assertEqual(cache.reserve_proposal.await_count, 2)
        cache.reserve_proposal.assert_awaited_with(candidate.id, start)

    async def test_notification_follows_commit_and_is_not_replayed(self):
        """仅在日程成功且预约状态已提交时发送；重复确认和不确定写入都不重发。"""
        app = SimpleNamespace(id="jobA", name="示例")
        start = (datetime.now(BEIJING) + timedelta(days=1)).isoformat()
        phase = None
        actions = []
        calendar = SimpleNamespace(
            get_calendar_list=AsyncMock(return_value=[]),
            create_calendar=AsyncMock(return_value={"id": "event"}),
        )
        cache = AsyncMock(spec=HRCache)
        client = AsyncMock(spec=httpx.AsyncClient)

        interviews = InterviewService(client, cache)

        async def calendar_credentials(user_id):
            self.assertEqual(user_id, "interviewer")
            return "interviewer", "test"

        async def reserve(*args, **kwargs):
            nonlocal phase
            if phase is None:
                phase = InterviewSchedulingStatusEnum.CREATING_CALENDAR
                return phase
            return "已有预约"

        async def advance(
            _application_id,
            expected: InterviewSchedulingStatusEnum,
            target: InterviewSchedulingStatusEnum,
            **_kwargs,
        ):
            nonlocal phase
            self.assertIs(expected, phase)
            phase = target
            actions.append(target)
            return True

        async def send(*args):
            self.assertIs(phase, InterviewSchedulingStatusEnum.NOTIFYING)
            actions.append("sent")

        with (
            patch.object(interviews, "_reserve", reserve),
            patch.object(interviews, "_advance", advance),
            patch.object(interviews, "_get_dingding_credentials", calendar_credentials),
            patch.object(interviews, "_calendar", calendar),
            patch.object(interview_service, "send_application_email", send),
        ):
            await interviews.confirm_application(app, "interviewer", "职位", start)
            await interviews.confirm_application(app, "interviewer", "职位", start)
            self.assertEqual(
                actions,
                [
                    InterviewSchedulingStatusEnum.NOTIFY_PENDING,
                    InterviewSchedulingStatusEnum.NOTIFYING,
                    "sent",
                    InterviewSchedulingStatusEnum.NOTIFIED,
                ],
            )
            self.assertEqual(calendar.create_calendar.await_count, 1)
            phase = None
            actions.clear()
            calendar.create_calendar.side_effect = httpx.ReadTimeout("mock")
            await interviews.confirm_application(app, "interviewer", "职位", start)
            self.assertEqual(actions, [])
            self.assertIs(phase, InterviewSchedulingStatusEnum.CREATING_CALENDAR)

    async def test_cursor_does_not_skip_transient_failure(self):
        """收件提交失败不推进扫描进度；重试整批提交成功后才更新 Redis 游标。"""
        saved = {}

        def put(key, value, ex=None):
            saved[key] = value

        imap = SimpleNamespace(
            mailbox_limits=AsyncMock(return_value=(8, 3)),
            search_uids=AsyncMock(return_value=["1", "2"]),
        )
        queue = SimpleNamespace(
            mailbox="test", register=AsyncMock(side_effect=[RuntimeError(), None])
        )
        redis = AsyncMock(spec=RedisUtil)
        redis.get.side_effect = saved.get
        redis.set.side_effect = put
        with patch.object(interview_replies, "read_reply", new_callable=AsyncMock) as reader:
            with self.assertRaises(RuntimeError):
                await interview_replies.poll_replies(imap, queue, redis)
            self.assertNotIn("email:cursor:test:8", saved)
            self.assertFalse(await interview_replies.poll_replies(imap, queue, redis))
        self.assertEqual(saved["email:cursor:test:8"], "2")
        self.assertEqual([call.args[0] for call in reader.await_args_list], [1, 2, 1, 2])

    async def test_invitation_and_interview_mail_routing(self) -> None:
        """邀请码发至员工邮箱，面试通知可按原主题回到唯一投递。"""
        from unittest.mock import MagicMock

        from services.email import application as application_mail
        from services.email.invitation import send_invitation

        smtp_invite = MagicMock(
            connect=AsyncMock(), login=AsyncMock(), send_message=AsyncMock(), quit=AsyncMock()
        )
        with patch("services.email.invitation.SMTP", return_value=smtp_invite):
            await send_invitation("employee@example.org", "test-code")
        invitation = smtp_invite.send_message.await_args.args[0]
        self.assertEqual(invitation["To"], "employee@example.org")
        self.assertIn("test-code", invitation.get_content())
        self.assertIsNone(application_mail.subject_application_id(invitation["Subject"]))
        smtp_invite.close.assert_called_once()

        smtp = AsyncMock()
        candidate = SimpleNamespace(id="job-A", email="candidate@example.org")
        with patch("utils.email.mailbox_util.SmtpClient", return_value=smtp):
            await application_mail.send_application_email(candidate, "面试", "请确认时间")
        message = smtp.send_message.await_args.args[0]
        self.assertEqual(message["To"], candidate.email)
        self.assertEqual(application_mail.subject_application_id(message["Subject"]), candidate.id)
        self.assertEqual(message.get_content().strip(), "请确认时间")
        smtp.quit.assert_awaited_once()

    async def test_interview_smtp_failure_classification(self) -> None:
        """连接失败可以重试，提交超时保留原异常，两种情况均关闭 SMTP。"""
        from services.email.application import send_application_email
        from utils.email.mailbox_util import MailNotSubmitted

        candidate = SimpleNamespace(id="job-A", email="candidate@example.org")
        smtp = AsyncMock()
        with patch("utils.email.mailbox_util.SmtpClient", return_value=smtp):
            smtp.connect.side_effect = OSError("连接失败")
            with self.assertRaises(MailNotSubmitted):
                await send_application_email(candidate, "面试", "确认")
            smtp.send_message.assert_not_awaited()
            smtp.quit.assert_awaited_once()
            smtp.reset_mock(side_effect=True)
            smtp.send_message.side_effect = TimeoutError("提交结果未知")
            with self.assertRaises(TimeoutError):
                await send_application_email(candidate, "面试", "确认")
            smtp.send_message.assert_awaited_once()
            smtp.quit.assert_awaited_once()
