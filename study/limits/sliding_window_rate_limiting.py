"""
@Time        : 2026/11/19 16:13
@Author      : yuxin
@description : 滑动窗口限流算法实现。
@highlights  : 使用redis的ZSET操作，在key中member为请求id，分数为时间戳。
@problem     : 无
"""

from uuid import uuid4

from utils.cache.redis_util import RedisUtil


class SlidingWindowLimiter:
    def __init__(
        self,
    ):
        pass

    def allow(
        self,
        redis: RedisUtil,
        user_id: str,
        limit: int = 100,
        window_ms: int = 60_000,
    ) -> tuple[bool, int, int]:
        key = f"rate_limit:{{{user_id}}}"

        result = redis._client.eval(
            keys=[key],
            args=[
                window_ms,
                limit,
                uuid4().hex,
            ],
        )

        allowed, remaining, retry_after = result

        return (
            bool(allowed),
            int(remaining),
            int(retry_after),
        )
