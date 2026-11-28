"""
@Time        : 2026/11/19 16:36
@Author      : yuxin
@description : 令牌桶限流算法实现。
@highlights  : 说明核心实现、关键设计或重要处理逻辑。
@problem     : 无
"""


# =============================== Python 实现 ========================
# import time
# import threading
#
#
# class TokenBucket:
#
#     def __init__(
#         self,
#         capacity: int,
#         rate: float,
#     ):
#         self.capacity = capacity
#         self.rate = rate
#
#         # 初始令牌桶是满的
#         self.tokens = float(capacity)
#
#         self.last_time = time.monotonic()
#         self.lock = threading.Lock()
#
#     def allow(self, cost: float = 1) -> bool:
#         with self.lock:
#             now = time.monotonic()
#
#             # 计算经过时间
#             elapsed = now - self.last_time
#
#             # 补充令牌
#             self.tokens = min(
#                 self.capacity,
#                 self.tokens + elapsed * self.rate,
#             )
#
#             self.last_time = now
#
#             # 判断是否有足够令牌
#             if self.tokens >= cost:
#                 self.tokens -= cost
#                 return True
#
#             return False
#
#
# bucket = TokenBucket(
#     capacity=10,
#     rate=2,
# )
#
# for i in range(15):
#     if bucket.allow():
#         print(f"请求 {i}：允许")
#     else:
#         print(f"请求 {i}：拒绝")


# ============================= Redis 实现 =============================

"""
-- lua脚本


-- KEYS[1]: 令牌桶 Redis Key
-- ARGV[1]: 桶容量
-- ARGV[2]: 每秒生成令牌数
-- ARGV[3]: 本次请求消耗令牌数

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])

-- 获取 Redis 服务端时间，避免多台应用机器时钟不一致
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000
    + math.floor(tonumber(time[2]) / 1000)

-- 获取当前令牌数量和上次更新时间
local values = redis.call(
    'HMGET', key, 'tokens', 'last_time'
)

local tokens = tonumber(values[1]) or capacity
local last_time = tonumber(values[2]) or now

-- 计算经过时间
local elapsed = math.max(0, now - last_time)

-- 计算新增令牌
local new_tokens = elapsed * rate / 1000

-- 更新令牌数量，不能超过容量
tokens = math.min(capacity, tokens + new_tokens)

local allowed = 0
local retry_after = 0

-- 判断是否有足够令牌
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
else
    -- 计算还需要等待多少毫秒
    retry_after = math.ceil(
        (cost - tokens) / rate * 1000
    )
end

-- 保存状态
redis.call(
    'HSET', key,
    'tokens', tokens,
    'last_time', now
)

-- 桶完全补满后，状态就可以重新初始化
local ttl = math.ceil(capacity / rate * 1000) + 1000
redis.call('PEXPIRE', key, ttl)

-- 返回：是否允许、剩余令牌、建议等待时间
return {
    allowed,
    tokens,
    retry_after
}
"""
