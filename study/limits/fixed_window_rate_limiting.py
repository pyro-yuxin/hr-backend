"""
@Time        : 2026/11/18 10:36
@Author      : yuxin
@description : 固定窗口限流实现。
@highlights  : 借用共享 RedisUtil，通过现有 Lua 原子计数接口实现窗口内限流。
@problem     : 固定窗口在边界附近允许突发流量，多实例运行时需保持系统时钟同步。
"""

import asyncio

# ------------------------------- Python 实现 -----------------------------
# import time
# from collections import defaultdict
#
#
# class FixedWindowLimiter:
#
#     def __init__(self, limit: int, window: int):
#         self.limit = limit
#         self.window = window
#         self.counters = defaultdict(int)
#
#     def allow_request(self, user_id: str) -> bool:
#         # 计算当前窗口编号
#         current_window = int(time.time() // self.window)
#
#         # 用户 + 窗口编号作为唯一 Key
#         key = f"{user_id}:{current_window}"
#
#         # 判断请求是否超过限制
#         if self.counters[key] >= self.limit:
#             return False
#
#         # 计数器加一
#         self.counters[key] += 1
#
#         return True
#
#
# limiter = FixedWindowLimiter(limit=5, window=60)
#
# for i in range(7):
#     print(limiter.allow_request("user_001"))
# ------------------------------- 基于 Redis 实现 -------------------------------
import time

from services.common.cache import redis_lifespan
from utils.cache.redis_util import RedisUtil


async def rate_limit(
    redis: RedisUtil,
    user_id: str,
    *,
    window_seconds: int = 60,
    limit: int = 100,
) -> bool:
    """判断本次请求是否允许通过，默认每个用户每个固定 60 秒窗口最多 100 次。

    redis 为调用方持有的共享工具实例，本函数不创建或关闭连接。
    window_seconds 为窗口秒数，limit 为请求次数上限，均须为正整数。
    返回 True 表示允许，False 表示超限；参数无效时抛出 ValueError，Redis 异常直接传播。
    """
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("用户 ID 不能为空")
    if type(window_seconds) is not int or window_seconds <= 0:
        raise ValueError("窗口时长必须为正整数秒")
    if type(limit) is not int or limit <= 0:
        raise ValueError("请求次数上限必须为正整数")

    # 使用绝对窗口编号；将窗口长度纳入键，避免不同窗口配置共用同一个计数器。
    window_id = int(time.time()) // window_seconds
    key = f"rate_limit:{window_seconds}:{user_id}:{window_id}"
    # Lua 将递增和首次设置过期时间作为一次原子操作，避免并发超发或遗留无过期键。
    count = await redis.increment_with_expiry(key, window_seconds)
    return count <= limit


async def main():
    async with redis_lifespan() as redis:
        result = await rate_limit(redis, "001")
        print(result)


if __name__ == "__main__":
    asyncio.run(main())
