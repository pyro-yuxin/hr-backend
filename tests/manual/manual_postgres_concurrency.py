"""
@Time : 2026/11/19 17:55
@Author : yuxin
@module : 招聘助手并发检查
@description : 在真实 PostgreSQL 上验证会话与清单锁序、评分领取和邮箱互斥。
@highlights : 使用独立 schema、数据库阻塞关系、并发连接和两个邮件工作进程。
@problem : 运行账号需要在配置的业务库中创建 schema 的权限。
"""

import asyncio
import importlib.util
import multiprocessing
import os
import sys
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver
from loguru import logger
from services.candidate.score_queue import CandidateScoreQueue, ScoreTask
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import sessionmaker

from agents.mcp.client import RecruitmentMCPClient
from models.assistant.model import (
    AssistantActionPlan,
    AssistantActionStatus,
    AssistantConversation,
    AssistantPlanStatus,
)
from models.candidate.model import (
    CandidateModel,
    CandidateScoreStateEnum,
    CandidateStatusEnum,
    ResumeModel,
)
from models.user.model import UserModel, hr_managed_departments
from schemas.assistant.assistant_schema import ActionDraft
from services.assistant.service import AssistantService
from tests.manual.manual_assistant_postgres import _create_fixtures, _reject_http
from tests.manual.postgres import isolated_postgres, schema_engine, sessions_for
from workers.interview.services.interview_service import BEIJING

_WORKERS = 8
_LOOP = asyncio.SelectorEventLoop if sys.platform == "win32" else None


async def _pid(connection: AsyncConnection) -> int:
    """读取当前连接的 PostgreSQL 进程编号并结束该次只读事务。"""
    pid = await connection.scalar(text("SELECT pg_backend_pid()"))
    await connection.commit()
    return pid


async def _wait_blocked(
    db: AsyncEngine, waiter: int, holder: int, table: str, *, clause: str = "for update"
) -> None:
    """等待 PostgreSQL 确认指定事务正在目标表上等待另一事务的行锁。

    Args:
        db: 隔离测试库的连接池。
        waiter: 等待者的 PostgreSQL 进程编号。
        holder: 预期阻塞者的 PostgreSQL 进程编号。
        table: 应当出现在等待语句中的表名。
        clause: 等待语句的锁模式或写入操作。

    Raises:
        TimeoutError: 八秒内未观察到指定阻塞关系。
        AssertionError: 等待中的语句或表与预期不符。
    """
    stmt = text("""
        SELECT query FROM pg_stat_activity
        WHERE pid = :waiter AND wait_event_type = 'Lock'
          AND :holder = ANY(pg_blocking_pids(pid))
    """)
    async with asyncio.timeout(8), db.connect() as observer:
        while True:
            sql = await observer.scalar(stmt, {"waiter": waiter, "holder": holder})
            # 每次读取新的统计快照，避免在同一事务中一直看到旧的活动语句。
            await observer.rollback()
            if sql:
                assert table in sql.lower() and clause in sql.lower(), table
                return
            await asyncio.sleep(0.03)


@asynccontextmanager
async def _hold_plan(db: AsyncEngine, plan_id: str) -> AsyncIterator[int]:
    """独占一条清单行，使业务事务的加锁顺序在数据库中可观察。

    Args:
        db: 隔离测试库的连接池。
        plan_id: 本轮用于制造竞争的清单编号。

    Yields:
        持有清单锁的 PostgreSQL 进程编号。
    """
    async with db.begin() as gate:
        await gate.execute(
            select(AssistantActionPlan.id)
            .where(AssistantActionPlan.id == plan_id)
            .with_for_update()
        )
        yield await gate.scalar(text("SELECT pg_backend_pid()"))


async def _check_plans(db: AsyncEngine, ids: dict[str, str]) -> None:
    """验证确认与删除的等待顺序，以及并发确认时只有一项动作被执行。

    Args:
        db: 隔离测试库的连接池。
        ids: 合成员工及投递标识。

    Raises:
        AssertionError: 阻塞链、清单状态或回执数量与预期不符。
    """
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(*args: object) -> tuple[AssistantActionStatus, str]:
        """在真实领取事务提交后暂停外部动作，供另一事务核对执行权。"""
        entered.set()
        await release.wait()
        return AssistantActionStatus.SUCCEEDED, "合成回执"

    async with (
        RecruitmentMCPClient.connect() as mcp_client,
        db.connect() as first,
        db.connect() as second,
        httpx.AsyncClient(transport=httpx.MockTransport(_reject_http)) as client,
    ):
        a, b = (
            AssistantService(
                client,
                AsyncMock(),
                mcp_client=mcp_client,
                checkpointer=InMemorySaver(),
                sessions=sessions_for(conn),
            )
            for conn in (first, second)
        )
        actor = ids["actor"]
        conversation = (await a.create_conversation(actor))["id"]
        draft = ActionDraft(
            kind="send_invitation",
            candidate_id=ids["candidate"],
            scheduled_time=datetime.now(BEIJING) + timedelta(days=1),
        )
        plan = await a.create_plan(actor, conversation, [draft])
        key, version = plan["id"], plan["version"]
        a_pid, b_pid = await _pid(first), await _pid(second)

        async def try_delete() -> int:
            """返回删除会话的 HTTP 结果，供测试核对执行中清单的保护。"""
            try:
                await b.delete_conversation(actor, conversation)
            except HTTPException as exc:
                return exc.status_code
            return 200

        with (
            patch.object(a, "_execute_action", side_effect=execute) as effect,
            patch.object(b, "_execute_action", side_effect=AssertionError("重复执行")) as duplicate,
        ):
            async with asyncio.TaskGroup() as tasks:
                # 确认持有会话锁并等待清单时，删除应阻塞在确认所在的连接上。
                async with _hold_plan(db, key) as gate_pid:
                    execute_task = tasks.create_task(a.execute_plan(actor, key, version))
                    await _wait_blocked(db, a_pid, gate_pid, "assistant_action_plans")
                    deletion = tasks.create_task(try_delete())
                    await _wait_blocked(db, b_pid, a_pid, "assistant_conversations")
                try:
                    await entered.wait()
                    assert await deletion == 409
                    assert (await b.execute_plan(actor, key, version))["status"] == "executing"
                finally:
                    release.set()
            assert execute_task.result()["status"] == "completed"
            effect.assert_awaited_once()
            duplicate.assert_not_awaited()
        history = await b.get_conversation(actor, conversation)
        assert sum(msg.get("plan_id") == key for msg in history["messages"]) == 1
        logger.info("确认等待清单锁，删除等待确认持有的会话锁；删除返回 409，动作和回执均为 1 次")

        pending = await a.create_plan(actor, conversation, [draft])

        async def execute_after_delete() -> int:
            """取得后到的确认请求的状态码，供测试核对已删除会话的处理结果。"""
            try:
                await a.execute_plan(actor, pending["id"], pending["version"])
            except HTTPException as exc:
                return exc.status_code
            return 200

        with patch.object(
            a, "_execute_action", side_effect=AssertionError("已删除清单被执行")
        ) as action:
            async with asyncio.TaskGroup() as tasks:
                async with _hold_plan(db, pending["id"]) as gate_pid:
                    tasks.create_task(b.delete_conversation(actor, conversation))
                    await _wait_blocked(db, b_pid, gate_pid, "assistant_action_plans")
                    late = tasks.create_task(execute_after_delete())
                    await _wait_blocked(db, a_pid, b_pid, "assistant_conversations")
            assert late.result() == 404
            action.assert_not_awaited()
        async with db.connect() as observer:
            status = await observer.scalar(
                select(AssistantActionPlan.status).where(AssistantActionPlan.id == pending["id"])
            )
            assert status == AssistantPlanStatus.CANCELLED
        logger.info("删除先持会话锁并等待清单锁，后到确认返回 404，清单已取消，动作执行 0 次")


async def _check_revocation(db: AsyncEngine, ids: dict[str, str]) -> None:
    """以两个事务交换撤权和新建的先后顺序，并核对撤权回滚及无关成员的历史。"""
    actor, other = ids["actor"], ids["other"]
    grants = hr_managed_departments
    grant = grants.insert().values(user_id=actor, department_id=ids["department"])
    revoke = grants.delete_position().where(grants.c.user_id == actor)
    async with db.begin() as conn:
        await conn.execute(
            update(UserModel).where(UserModel.id == actor).values(is_superuser=False)
        )
        await conn.execute(grant)

    async with (
        RecruitmentMCPClient.connect() as mcp_client,
        db.connect() as creator,
        db.connect() as writer,
        httpx.AsyncClient(transport=httpx.MockTransport(_reject_http)) as client,
    ):
        service = AssistantService(
            client,
            AsyncMock(),
            mcp_client=mcp_client,
            checkpointer=InMemorySaver(),
            sessions=sessions_for(creator),
        )
        unaffected = (await service.create_conversation(other))["id"]
        creator_pid, writer_pid = await _pid(creator), await _pid(writer)

        async def revoke_department() -> None:
            """在权限写连接上提交部门撤权。"""
            async with writer.begin():
                await writer.execute(revoke)

        # 服务实际创建会话，外层事务暂缓提交。撤权触发器必须等待，即使此前没有有效会话。
        async with asyncio.TaskGroup() as tasks:
            async with creator.begin():
                old = (await service.create_conversation(actor))["id"]
                tasks.create_task(revoke_department())
                await _wait_blocked(
                    db, writer_pid, creator_pid, "hr_managed_departments", clause="delete"
                )
        assert await service.list_conversations(actor) == []
        async with writer.begin():
            assert await writer.scalar(
                select(AssistantConversation.deleted_at).where(AssistantConversation.id == old)
            )
            await writer.execute(grant)
        existing = (await service.create_conversation(actor))["id"]
        # 撤权先锁住成员。等待者只能按提交后的权限创建会话。
        async with asyncio.TaskGroup() as tasks:
            async with writer.begin():
                await writer.execute(revoke)
                later = tasks.create_task(service.create_conversation(actor))
                await _wait_blocked(db, creator_pid, writer_pid, "users", clause="for share")
        fresh = later.result()["id"]
        assert [row["id"] for row in await service.list_conversations(actor)] == [fresh]
        async with writer.begin():
            assert await writer.scalar(
                select(AssistantConversation.deleted_at).where(AssistantConversation.id == existing)
            )

        async def create_after_role_change() -> int:
            """返回并发新建请求的状态码以核对失去助手资格的情况。"""
            try:
                await service.create_conversation(actor)
            except HTTPException as exc:
                return exc.status_code
            return 200

        remove_role = update(UserModel).where(UserModel.id == actor).values(is_hr=False)
        await writer.execute(remove_role)
        await writer.rollback()
        assert (await service.get_conversation(actor, fresh))["id"] == fresh
        async with asyncio.TaskGroup() as tasks:
            async with writer.begin():
                await writer.execute(remove_role)
                rejected = tasks.create_task(create_after_role_change())
                await _wait_blocked(db, creator_pid, writer_pid, "users", clause="for share")
        assert rejected.result() == 403
        assert (await service.get_conversation(other, unaffected))["id"] == unaffected
    logger.info("已验证部门撤权与新建会话的两种提交顺序、撤权回滚、角色撤销和其他成员隔离")


async def _check_history_migration(db: AsyncEngine, ids: dict[str, str]) -> None:
    """在临时 schema 对旧版会话执行真实迁移，核对可读历史及原本不可见的记录。"""
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/8ad6f03b7c19_assistant_visibility.py"
    )
    spec = importlib.util.spec_from_file_location("assistant_visibility_migration", path)
    assert spec and spec.loader
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def migrate(connection, operation):
        """在已有测试事务中执行指定迁移方向。"""
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    async with db.begin() as conn:
        await conn.run_sync(migrate, revision.downgrade)
        await conn.execute(
            update(UserModel).where(UserModel.id == ids["actor"]).values(is_superuser=False)
        )
        await conn.execute(
            text("""
            INSERT INTO assistant_conversations (id, owner_id, title, created_at, updated_at, scope_key, messages)
            VALUES (:id, :owner, '历史', now(), now(), encode(sha256(convert_to('', 'UTF8')), 'hex'),
                    CAST(:messages AS jsonb))
        """),
            [
                dict(id=key, owner=ids["actor"], messages=msgs)
                for key, msgs in (
                    ("keep_history", '[{"role":"assistant","accessed_candidate_ids":[]}]'),
                    (
                        "out_of_scope",
                        '[{"role":"assistant","candidate_refs":[{"id":"candidate"}]}]',
                    ),
                    ("incomplete_history", '[{"role":"assistant","content":"历史摘要"}]'),
                )
            ],
        )
        await conn.run_sync(migrate, revision.upgrade)
        states = dict(
            (
                await conn.execute(
                    select(AssistantConversation.id, AssistantConversation.deleted_at)
                )
            ).all()
        )
        assert (
            states["keep_history"] is None
            and states["out_of_scope"]
            and states["incomplete_history"]
        )
    logger.info("迁移保留可读的历史并软删除旧授权范围外及引用不完整的记录")


async def _check_scores(db: AsyncEngine, ids: dict[str, str]) -> None:
    """在队首行锁未提交时并发领取，核对每份投递仅持有一个有效租约。

    Args:
        db: 隔离测试库的连接池。
        ids: 生成两份待评分投递所需的夹具标识。

    Raises:
        AssertionError: 工作连接重复、同一投递重复领取、锁定行未跳过或租约记录不符。
    """
    sessions = sessions_for(db)
    first_id, next_id = ids["candidate"], "second_candidate"
    async with sessions.begin() as session:
        await session.execute(
            update(CandidateModel)
            .where(CandidateModel.id == first_id)
            .values(status=CandidateStatusEnum.APPLICATION, created_at=datetime(2020, 1, 1))
        )
        resume = ResumeModel(file_path="second_synthetic.pdf")
        session.add(resume)
        await session.flush()
        session.add(
            CandidateModel(
                id=next_id, name="合成投递二", position_id=ids["position"], resume_id=resume.id
            )
        )

    barrier = asyncio.Barrier(_WORKERS)

    async def claim() -> tuple[int, ScoreTask | None]:
        """从独立连接同时领取队列中的下一份待评分投递。"""
        async with db.connect() as conn:
            backend = await _pid(conn)
            await barrier.wait()
            return backend, await CandidateScoreQueue(sessions_for(conn)).claim(None)

    async with db.begin() as holder:
        # 会话提交保存点，外层事务仍持第一行的锁，其他工作连接必须立即跳过它。
        nested = sessionmaker(
            holder,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        first_claim = await CandidateScoreQueue(nested).claim(first_id)
        assert first_claim and first_claim.token
        assert await CandidateScoreQueue(sessions).claim(first_id) is None
        async with asyncio.TaskGroup() as group:
            attempts = [group.create_task(claim()) for _ in range(_WORKERS)]
        results = [attempt.result() for attempt in attempts]
        assert len({pid for pid, _ in results}) == _WORKERS
        winners = [result for _, result in results if result is not None]
        assert len(winners) == 1 and winners[0].candidate_id == next_id and winners[0].token
    queue = CandidateScoreQueue(sessions)
    assert await queue.claim(None) is None
    async with sessions.begin() as session:
        rows = await session.execute(
            select(CandidateModel.id, CandidateModel.score_claim).where(
                CandidateModel.score_state == CandidateScoreStateEnum.RUNNING
            )
        )
        assert dict(rows.all()) == {first_id: first_claim.token, next_id: winners[0].token}
    logger.info(
        "评分队首持锁，{} 个独立连接竞争第二份投递：1 个领取、{} 个空返回；提交后重复领取为空",
        _WORKERS,
        _WORKERS - 1,
    )


def _mail_worker(pipe: Connection, schema: str) -> None:
    """在独立进程内运行实际邮件入口，以管道控制取得邮箱锁后的轮询时机。

    Args:
        pipe: 与测试协调进程通信的专用管道。
        schema: 本次运行的测试 schema，也用于区分合成邮箱。
    """
    from workers.interview import reply_worker as worker

    async def poll(self, redis, lock, connection_pid, reply_service, wake) -> None:
        """报告当前持锁者，等协调端放行后结束本轮。"""
        await worker.verify_mailbox_lock(lock, connection_pid)
        pipe.send(("poll", os.getpid(), connection_pid))
        assert await asyncio.to_thread(pipe.poll, 30) and pipe.recv() == "release"

    db = schema_engine(schema)
    config = SimpleNamespace(
        imap_host="test.invalid", email="test@example.invalid", imap_mailbox=schema
    )
    with (
        pipe,
        patch.object(worker, "application_mailbox_settings", return_value=config),
        patch.object(worker, "engine", db),
        patch.object(worker, "AsyncSessionFactory", sessions_for(db)),
        patch.object(worker, "redis_lifespan", return_value=nullcontext(AsyncMock())),
        patch.object(worker, "InterviewReplyAgent", return_value=nullcontext(AsyncMock())),
        patch.object(worker.InterviewReplyWorker, "_poll_inbox", poll),
        patch.object(worker.EmailReplyService, "dispatch_emails", new_callable=AsyncMock),
    ):
        while pipe.poll(40) and pipe.recv() == "start":
            asyncio.run(worker.main(), loop_factory=_LOOP)
            pipe.send(("done", os.getpid(), None))


def _check_mail(schema: str) -> None:
    """验证两个真实邮件进程对同一邮箱互斥，原持有者退出后另一个进程可以接手。

    Args:
        schema: 与其他运行隔离的测试 schema 和邮箱标识。

    Raises:
        AssertionError: 同时有两个持有者、第二进程无法接手或子进程退出异常。
        TimeoutError: 子进程没有在期限内报告状态。
    """
    ctx = multiprocessing.get_context("spawn")

    def expect(pipe: Connection, event: str) -> tuple[int, int | None]:
        """读取带超时的子进程消息并核对事件类型。"""
        if not pipe.poll(35):
            raise TimeoutError(f"邮件进程未报告 {event}")
        kind, pid, backend = pipe.recv()
        assert kind == event, (kind, event)
        return pid, backend

    with ExitStack() as stack:
        pipes = []
        processes = []
        try:
            for _ in range(2):
                parent, child = ctx.Pipe()
                stack.callback(parent.close)
                proc = ctx.Process(target=_mail_worker, args=(child, schema))
                try:
                    proc.start()
                finally:
                    child.close()
                processes.append(proc)
                pipes.append(parent)
            a, b = pipes
            a.send("start")
            owner, backend = expect(a, "poll")
            b.send("start")
            other, _ = expect(b, "done")
            assert owner != other
            a.send("release")
            expect(a, "done")
            b.send("start")
            successor, next_backend = expect(b, "poll")
            assert successor == other and next_backend != backend
            b.send("release")
            expect(b, "done")
            for pipe in pipes:
                pipe.send("stop")
            for proc in processes:
                proc.join(10)
                assert proc.exitcode == 0
            logger.info(
                "邮件进程 {} 持锁时进程 {} 退出轮询；释放后进程 {} 成功接手",
                owner,
                other,
                successor,
            )
        finally:
            for proc in processes:
                if proc.is_alive():
                    proc.terminate()
                proc.join(5)
                proc.close()


async def main() -> None:
    """创建本次独占的 schema，执行权限、迁移和后台任务并发检测并验证测试表已清理。"""
    if not __debug__:
        raise RuntimeError("并发测试需要启用 Python 断言，请使用默认模式运行")
    async with isolated_postgres() as (schema, db):
        ids = {k: k for k in ("department", "actor", "other", "position", "resume", "candidate")}
        await _create_fixtures(ids, sessions_for(db))
        async with asyncio.timeout(60):
            await _check_plans(db, ids)
            await _check_scores(db, ids)
            await _check_history_migration(db, ids)
            await _check_revocation(db, ids)
        await asyncio.to_thread(_check_mail, schema)
    logger.info("迁移与并发检查均通过")


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=_LOOP)
