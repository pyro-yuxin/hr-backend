"""
@Time : 2026/11/03 18:01
@Author : yuxin
@description : 离线回归 Redis 工具及招聘缓存的存储约定。
@highlights : 使用真实 redis-py 客户端构造命令，仅替换命令执行与连接释放。
@problem : 不连接 Redis；服务端集成需用实际容器另行验证。
"""

import asyncio
import unittest
from unittest.mock import ANY, AsyncMock, call, patch

from pydantic import SecretStr
from redis.asyncio import ConnectionPool, Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from tests import load_test_settings
from utils.cache.redis_util import RedisUtil

load_test_settings()

from schemas.common.cache_schema import InviteInfoSchema
from services.common.cache import HRCache, redis_lifespan
from settings import settings


class RedisCacheTests(unittest.IsolatedAsyncioTestCase):
    """验证业务缓存的键、JSON、过期策略及一次性授权消费。"""

    async def asyncSetUp(self) -> None:
        """提供使用真实客户端构造命令的离线缓存实例。"""
        self.command = self.enterContext(
            patch.object(Redis, "execute_command", new_callable=AsyncMock)
        )
        self.redis = await self.enterAsyncContext(
            RedisUtil(host="localhost", port=6379, max_connections=4)
        )
        self.command.reset_mock()
        self.cache = HRCache(self.redis)

    async def test_invitation_json_expiry_and_exact_delete(self) -> None:
        """新命名空间排除旧版残留邀请；消费时同时匹配邮箱和完整签发内容。"""
        invitation = InviteInfoSchema(
            email="person@example.org", department_id="研发", invite_code="123456"
        )
        key = "registration:invite:person@example.org"
        await self.cache.set_invite_info(invitation)
        self.assertEqual(
            self.command.await_args.args,
            (
                "SET",
                key,
                invitation.model_dump_json(),
                "EX",
                settings.INVITE_CODE_EXPIRE,
            ),
        )
        self.command.return_value = invitation.model_dump_json()
        self.assertEqual(await self.cache.get_invite_info(invitation.email), invitation)
        self.assertEqual(self.command.await_args.args, ("GET", key))
        self.command.side_effect = [1, 0]
        self.assertTrue(await self.cache.consume_invite(invitation))
        self.assertFalse(await self.cache.consume_invite(invitation))
        command, _, count, actual_key, value = self.command.await_args.args
        self.assertEqual(
            (command, count, actual_key, value), ("EVAL", 1, key, invitation.model_dump_json())
        )

    async def test_claim_is_atomic_and_mailbox_cursor_persists(self) -> None:
        """面试占用键须原子设置及过期，邮件进程写入零有效期的游标应永久保留。"""
        start = "2026-11-05T09:00:00+08:00"
        key = f"interview:proposal:application-1:{start}"
        self.command.side_effect = [True, None, 1, True]
        self.assertTrue(await self.cache.reserve_proposal("application-1", start))
        self.assertFalse(await self.cache.reserve_proposal("application-1", start))
        await self.cache.release_proposal("application-1", start)
        claim = call("SET", key, "sending", "NX", "EX", 7 * 86400)
        cursor = "email:cursor:mailbox:validity"
        await self.redis.set(cursor, "42", ex=0)
        self.assertEqual(
            self.command.await_args_list,
            [claim, claim, call("DEL", key), call("SET", cursor, "42")],
        )

    async def test_oauth_state_uses_one_atomic_command(self) -> None:
        """保存十分钟浏览器授权状态，回调取值及删除必须在服务端一次完成。"""
        state = await self.cache.issue_oauth_state("employee")
        key = f"dingtalk:state:{state}"
        self.assertEqual(self.command.await_args.args, ("SET", key, "employee", "EX", 600))
        self.command.reset_mock()
        self.command.side_effect = ["employee", None]
        self.assertEqual(await self.cache.consume_oauth_state(state), "employee")
        self.assertIsNone(await self.cache.consume_oauth_state(state))
        self.assertEqual(self.command.await_args_list, [call("GETDEL", key), call("GETDEL", key)])

    async def test_lifespan_uses_deployment_config_and_one_pool(self) -> None:
        """验证应用连接配置传给同一客户端，并在正常退出时关闭连接池。"""
        with (
            patch.multiple(
                settings,
                REDIS_HOST="cache.test",
                REDIS_PORT=6381,
                REDIS_USERNAME="tester",
                REDIS_PASSWORD=SecretStr("test-only"),
                REDIS_DB=2,
                REDIS_POOL_SIZE=4,
                REDIS_CONNECT_TIMEOUT=1.5,
                REDIS_SOCKET_TIMEOUT=2.5,
            ),
            patch("utils.cache.redis_util.Redis", wraps=Redis) as factory,
            patch.object(ConnectionPool, "disconnect", new_callable=AsyncMock) as disconnect,
        ):
            self.command.side_effect = [True, "first", "second"]
            async with redis_lifespan() as redis:
                self.assertEqual(await redis.get("a"), "first")
                self.assertEqual(await redis.get("b"), "second")
                disconnect.assert_not_awaited()
            factory.assert_called_once_with(
                host="cache.test",
                port=6381,
                username="tester",
                password="test-only",
                db=2,
                decode_responses=True,
                max_connections=4,
                socket_connect_timeout=1.5,
                socket_timeout=2.5,
                retry=ANY,
            )
            self.assertEqual(
                [command.args for command in self.command.await_args_list],
                [("PING",), ("GET", "a"), ("GET", "b")],
            )
            disconnect.assert_awaited_once()

    async def test_pool_closes_on_cancellation_or_failed_ping(self) -> None:
        """任务取消及启动探测失败均释放工具拥有的池，并保留原异常。"""
        with patch.object(ConnectionPool, "disconnect", new_callable=AsyncMock) as disconnect:
            with self.assertRaises(asyncio.CancelledError):
                async with RedisUtil(host="localhost", port=6379, max_connections=4):
                    raise asyncio.CancelledError
            disconnect.assert_awaited_once()
            for error in (RedisConnectionError("offline"), asyncio.CancelledError()):
                with self.subTest(error=type(error).__name__):
                    disconnect.reset_mock()
                    self.command.side_effect = error
                    with self.assertRaises(type(error)):
                        async with RedisUtil(host="localhost", port=6379, max_connections=4):
                            self.fail("启动探测失败后不应进入业务上下文")
                    disconnect.assert_awaited_once()
