"""
@Time : 2026/11/06 18:00
@Author : yuxin
@module : 招聘助手 PostgreSQL 集成检查
@description : 显式执行招聘助手的 PostgreSQL 行锁与 Redis 集成检查。
@highlights : 使用唯一合成夹具和两个服务实例，外部模型、邮件及日历均替换，业务写入使用隔离 schema。
@problem : 必须先升级数据库并配置本地 .env；不属于默认离线 unittest 发现范围。
"""

import asyncio
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from fastapi import HTTPException
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from agents.assistant.agent import AssistantAgents
from agents.assistant.runtime import AssistantRuntime
from agents.mcp.client import RecruitmentMCPClient
from models import AsyncSessionFactory, engine
from models.candidate.model import CandidateModel, CandidateStatusEnum, ResumeModel
from models.organization.position import PositionModel
from models.user.model import DepartmentModel, UserModel, UserStatus
from repositories.candidate.repository import CandidateRepo
from repositories.common.checkpoints import postgres_checkpointer
from schemas.assistant.assistant_schema import ActionDraft
from schemas.candidate.candidate_schema import CandidateSchema
from services.assistant.data import AssistantDataService
from services.assistant.service import AssistantService
from services.common.cache import redis_lifespan
from services.interview.service import BEIJING, InterviewService
from tests.manual.postgres import isolated_postgres, sessions_for


def _reject_http(request: httpx.Request) -> httpx.Response:
    """拦截所有意外外部 HTTP 请求，本检查不允许访问模型或钉钉。"""
    raise AssertionError("集成检查不允许外部 HTTP 请求")


async def _schema_check() -> None:
    """只读取迁移元数据和助手表列定义，确认测试所需结构存在。"""
    async with AsyncSessionFactory.begin() as session:
        revisions = set(await session.scalars(text("SELECT version_num FROM alembic_version")))
        assert revisions, "数据库缺少 Alembic 版本"
        columns = await session.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name IN ('assistant_conversations', 'assistant_action_plans')"
            )
        )
        present = set(columns.all())
        required = {
            ("assistant_conversations", "owner_id"),
            ("assistant_conversations", "run_token"),
            ("assistant_conversations", "messages"),
            ("assistant_conversations", "memory_checkpoint_id"),
            ("assistant_action_plans", "conversation_id"),
            ("assistant_action_plans", "actions"),
            ("assistant_action_plans", "execution_token"),
            ("assistant_action_plans", "execution_until"),
        }
        assert required <= present and ("assistant_conversations", "scope_key") not in present, (
            "请先执行助手表迁移"
        )


async def _create_fixtures(ids: dict[str, str], sessions: sessionmaker[AsyncSession]) -> None:
    """为助手集成测试提供一套关联的员工、岗位、简历和投递记录。

    Args:
        ids: 本组测试数据使用的标识。
        sessions: 目标测试库或隔离 schema 对应的会话工厂。
    """
    async with sessions.begin() as session:
        department = DepartmentModel(
            id=ids["department"], name=ids["department"], description="助手集成检查合成数据"
        )
        session.add(department)
        await session.flush()
        for key in ("actor", "other"):
            session.add(
                UserModel(
                    id=ids[key],
                    username=ids[key],
                    _password="integration-test-no-login",
                    email=f"{ids[key]}@example.org",
                    realname="合成测试人员",
                    department_id=ids["department"],
                    status=UserStatus.ACTIVE,
                    is_hr=True,
                    is_superuser=True,
                )
            )
        await session.flush()
        session.add(
            PositionModel(
                publication_status="published",
                interviewer_id=ids["actor"],
                id=ids["position"],
                title="合成开发岗位",
                description="不会发布或通知",
                requirements="Python API 开发",
                min_salary=10,
                max_salary=20,
                department_id=ids["department"],
                creator_id=ids["actor"],
            )
        )
        session.add(
            ResumeModel(
                id=ids["resume"], file_path=f"{ids['resume']}.pdf", uploader_id=ids["actor"]
            )
        )
        await session.flush()
        session.add(
            CandidateModel(
                id=ids["candidate"],
                name="合成候选人",
                email="synthetic-candidate@example.org",
                position_id=ids["position"],
                resume_id=ids["resume"],
                creator_id=ids["actor"],
                skills="Python",
                work_experience="合成项目经验",
                status=CandidateStatusEnum.SCREENING_PASSED,
            )
        )


async def _run_checks(sessions: sessionmaker[AsyncSession]) -> None:
    """在真实 PG/Redis 上验证行锁、请求租约和精确清理，所有业务外部调用均为替身。"""
    prefix = "pgcheck_" + uuid4().hex
    ids = {
        key: f"{prefix}_{key}"
        for key in ("department", "actor", "other", "position", "resume", "candidate")
    }
    # 用户名字段最多五十个字符；本次所有记录的完整 ID 在内存中显式保留。
    assert max(len(ids["actor"]), len(ids["other"])) <= 50
    await _schema_check()
    send_entered, send_release = asyncio.Event(), asyncio.Event()
    message_entered, message_release = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task] = []
    cache_key = f"assistant:slots:{ids['actor']}:{prefix}:cache:{ids['actor']}"

    conversation_id = None
    async with (
        postgres_checkpointer(2) as checkpointer,
        redis_lifespan() as redis,
        RecruitmentMCPClient.connect() as mcp_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(_reject_http),
            trust_env=False,
        ) as client,
    ):
        try:
            await _create_fixtures(ids, sessions)
            async with sessions.begin() as session:
                candidate = await CandidateRepo(session).get_by_id(ids["candidate"])
                assert candidate is not None
                application = CandidateSchema.model_validate(candidate)
                assert application.resume.uploader.id == ids["actor"]
                assert application.position.creator.id == ids["actor"]

            proposed = (datetime.now(BEIJING) + timedelta(days=2)).replace(
                hour=10, minute=0, second=0, microsecond=0
            )
            interviews = AsyncMock(spec=InterviewService)
            interviews.available_times.return_value = [
                (proposed.isoformat(), (proposed + timedelta(hours=1)).isoformat())
            ]

            async def send(*args: object) -> str:
                """暂停合成发信以制造跨服务实例竞争，始终不连接邮箱。"""
                send_entered.set()
                await send_release.wait()
                return "面试邀请已发送，请等待候选人回复。"

            interviews.send_proposal.side_effect = send
            agents = AsyncMock(spec=AssistantAgents)
            first = AssistantService(
                client,
                redis,
                checkpointer=checkpointer,
                mcp_client=mcp_client,
                agents=agents,
                interviews=interviews,
                sessions=sessions,
            )
            second = AssistantService(
                client,
                redis,
                checkpointer=checkpointer,
                mcp_client=mcp_client,
                agents=agents,
                interviews=interviews,
                sessions=sessions,
            )
            conversation = await first.create_conversation(ids["actor"])
            conversation_id = conversation["id"]
            try:
                await second.get_conversation(ids["other"], conversation_id)
            except HTTPException as exc:
                assert exc.status_code == 404
            else:
                raise AssertionError("另一个管理员读取了不属于自己的对话")
            plan = await first.create_plan(
                ids["actor"],
                conversation_id,
                [
                    ActionDraft(
                        kind="send_invitation",
                        candidate_id=ids["candidate"],
                        scheduled_time=proposed,
                    )
                ],
            )
            execute_tasks = [
                asyncio.create_task(service.execute_plan(ids["actor"], plan["id"], plan["version"]))
                for service in (first, second)
            ]
            tasks.extend(execute_tasks)
            await asyncio.wait_for(send_entered.wait(), timeout=15)
            done, pending = await asyncio.wait(
                execute_tasks, timeout=15, return_when=asyncio.FIRST_COMPLETED
            )
            assert len(done) == 1 and len(pending) == 1, "并发执行未正确隔离执行者"
            assert next(iter(done)).result()["status"] == "executing"
            assert interviews.send_proposal.await_count == 1
            send_release.set()
            results = await asyncio.gather(*execute_tasks)
            assert sorted(item["status"] for item in results) == ["completed", "executing"]
            repeated = await second.execute_plan(ids["actor"], plan["id"], plan["version"])
            assert repeated["status"] == "completed"
            assert interviews.send_proposal.await_count == 1

            async def analyze(messages: list[dict[str, str]], runtime: AssistantRuntime) -> str:
                """通过真实 MCP 查合成投递并暂停，验证另一个服务实例读取到会话租约。"""
                assert any("服务执行回执" in message["content"] for message in messages)
                details = await runtime.call_tool(
                    "get_candidates", {"candidate_ids": [ids["candidate"]]}
                )
                assert details["candidates"][0]["id"] == ids["candidate"]
                message_entered.set()
                await message_release.wait()
                return "合成投递分析完成。"

            agents.run.side_effect = analyze
            message_task = asyncio.create_task(
                first.message(ids["actor"], conversation_id, "请核对合成投递")
            )
            tasks.append(message_task)
            await asyncio.wait_for(message_entered.wait(), timeout=15)
            try:
                await second.message(ids["actor"], conversation_id, "竞争消息不得开始")
            except HTTPException as exc:
                assert exc.status_code == 409
            else:
                raise AssertionError("另一个服务实例绕过了会话租约")
            message_release.set()
            final_conversation = await message_task
            assert final_conversation["messages"][-1]["content"] == "合成投递分析完成。"
            assert agents.run.await_count == 1

            # 只使用本次合成用户和运行标识组成的一个已知键，不触碰已有缓存。
            interviews.available_times.reset_mock()
            backend = AssistantDataService(first, ids["actor"], conversation_id, f"{prefix}:cache")
            await backend.get_interview_slots(ids["candidate"])
            assert await redis.get(cache_key) is not None
            await backend.get_interview_slots(ids["candidate"])
            assert interviews.available_times.await_count == 1, "同轮忙闲查询未复用 Redis 缓存"
            interviews.confirm_application.assert_not_awaited()
            logger.info(
                "PG 集成检查通过：真实关联加载、跨实例单次确认、消息租约、回执和 Redis 缓存"
            )
        finally:
            # 先让任务退出并提交自己的清理，再删除其记录，避免后台任务与删除竞争。
            send_release.set()
            message_release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            try:
                if tasks:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), timeout=15
                    )
            finally:
                try:
                    await redis.delete(cache_key)
                finally:
                    if conversation_id:
                        await checkpointer.adelete_thread(f"recruitment:{conversation_id}")
                    logger.info("PG 集成检查临时 Redis 键及检查点已清理")


async def main() -> None:
    """以九十秒总任务时限运行检查，并在结束后释放当前进程数据库池。"""
    try:
        async with asyncio.timeout(90), isolated_postgres() as (_, db):
            await _run_checks(sessions_for(db))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        asyncio.run(main(), loop_factory=loop_factory)
    except Exception as exc:
        # 只打印错误类型，避免连接错误中的部署配置进入输出。
        logger.error("PG 集成检查失败（{}），请检查服务及测试断言", type(exc).__name__)
        sys.exit(1)
