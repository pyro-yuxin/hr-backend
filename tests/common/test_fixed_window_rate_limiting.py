"""
@Time : 2026/11/18 11:41
@Author : yuxin
@description : 验证固定窗口限流的次数边界、窗口切换和共享 Redis 调用约定。
@highlights : 控制时钟与计数返回值，检查超限判断、键隔离及异常传播。
@problem : 不连接真实 Redis，不模拟服务端 Lua 的并发执行。
"""

import unittest
from unittest.mock import AsyncMock, call, patch

from redis.exceptions import RedisError

from study.limits.fixed_window_rate_limiting import rate_limit
from utils.cache.redis_util import RedisUtil


class FixedWindowRateLimitTests(unittest.IsolatedAsyncioTestCase):
    """请求始终借用传入的 Redis 工具，限额和窗口判断不受当前工作目录影响。"""

    def setUp(self) -> None:
        """准备共享 Redis 替身并固定时间，避免访问实际缓存或依赖墙上时钟。"""
        self.redis = AsyncMock(spec=RedisUtil)
        self.clock = self.enterContext(
            patch("study.limits.fixed_window_rate_limiting.time.time", return_value=119.9)
        )

    async def test_last_allowed_request_and_first_rejected_request(self) -> None:
        """第 100 次允许，第 101 次拒绝；全部请求通过同一个原子计数接口执行。"""
        self.redis.increment_with_expiry.side_effect = [99, 100, 101]
        results = [await rate_limit(self.redis, "user-1") for _ in range(3)]
        self.assertEqual(results, [True, True, False])
        self.assertEqual(
            self.redis.increment_with_expiry.await_args_list,
            [call("rate_limit:60:user-1:1", 60)] * 3,
        )

    async def test_exact_window_boundary_starts_a_new_counter(self) -> None:
        """旧窗口已超限时，进入下一窗口后使用新的计数键。"""
        self.clock.side_effect = [119.9, 120]
        self.redis.increment_with_expiry.side_effect = [101, 1]
        self.assertFalse(await rate_limit(self.redis, "user-1"))
        self.assertTrue(await rate_limit(self.redis, "user-1"))
        self.assertEqual(
            self.redis.increment_with_expiry.await_args_list,
            [call("rate_limit:60:user-1:1", 60), call("rate_limit:60:user-1:2", 60)],
        )

    async def test_custom_window_and_limit(self) -> None:
        """窗口与上限通过参数配置，允许达到上限但拒绝超过上限。"""
        self.redis.increment_with_expiry.side_effect = [2, 3]
        self.assertTrue(await rate_limit(self.redis, "user-1", window_seconds=10, limit=2))
        self.assertFalse(await rate_limit(self.redis, "user-1", window_seconds=10, limit=2))
        self.assertEqual(
            self.redis.increment_with_expiry.await_args_list,
            [call("rate_limit:10:user-1:11", 10)] * 2,
        )

    async def test_users_and_different_window_lengths_have_separate_keys(self) -> None:
        """即使窗口编号相同，不同用户和窗口长度也不会误用同一个计数器。"""
        self.clock.return_value = 1
        self.redis.increment_with_expiry.return_value = 1
        await rate_limit(self.redis, "user-1")
        await rate_limit(self.redis, "user-2")
        await rate_limit(self.redis, "user-1", window_seconds=120)
        self.assertEqual(
            self.redis.increment_with_expiry.await_args_list,
            [
                call("rate_limit:60:user-1:0", 60),
                call("rate_limit:60:user-2:0", 60),
                call("rate_limit:120:user-1:0", 120),
            ],
        )

    async def test_invalid_parameters_never_access_redis(self) -> None:
        """空用户和非正整数配置在访问 Redis 前拒绝，避免共享空用户计数或产生无效 TTL。"""
        for user_id in ("", "   "):
            with self.subTest(user_id=user_id), self.assertRaises(ValueError):
                await rate_limit(self.redis, user_id)
        for value in (0, -1, 1.5, True):
            with self.subTest(window=value), self.assertRaises(ValueError):
                await rate_limit(self.redis, "user-1", window_seconds=value)
            with self.subTest(limit=value), self.assertRaises(ValueError):
                await rate_limit(self.redis, "user-1", limit=value)
        self.redis.increment_with_expiry.assert_not_awaited()

    async def test_redis_failure_is_propagated_without_retry(self) -> None:
        """连接故障不能被当成允许请求，也不能自动重试导致重复计数。"""
        self.redis.increment_with_expiry.side_effect = RedisError("fixture offline")
        with self.assertRaises(RedisError):
            await rate_limit(self.redis, "user-1")
        self.redis.increment_with_expiry.assert_awaited_once()
