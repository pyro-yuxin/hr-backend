"""
@Time        : 2026/11/19 16:29
@Author      : yuxin
@description : 漏桶限流算法实现。
@highlights  : 队列 + 定时消费 or Redis + 时间戳计算。
@problem     : 无
"""

# ======================================== 队列 + 定时消费 ====================================

import asyncio
from typing import Any


class LeakyBucket:
    def __init__(
        self,
        capacity: int,
        leak_rate: float,
    ):
        self.queue = asyncio.Queue(maxsize=capacity)
        self.leak_rate = leak_rate

    async def put(self, request: Any) -> bool:
        """请求进入桶，桶满则拒绝。"""
        try:
            self.queue.put_nowait(request)
            return True
        except asyncio.QueueFull:
            return False

    async def run(self):
        """按照固定速率处理请求。"""
        while True:
            request = await self.queue.get()

            try:
                await self.process(request)
            finally:
                self.queue.task_done()

            await asyncio.sleep(1 / self.leak_rate)

    async def process(self, request: Any):
        """实际业务处理逻辑。"""
        print(f"处理请求: {request}")


async def main():
    leaky_bucket = LeakyBucket(capacity=100, leak_rate=2)

    # 创建后台任务，不阻塞当前协程
    consumer_task = asyncio.create_task(leaky_bucket.run())

    # 主协程继续添加请求
    for i in range(10):
        result = await leaky_bucket.put(i)
        print(f"请求 {i} 入桶结果: {result}")

    # 等待队列中的请求全部处理完成
    await leaky_bucket.queue.join()

    # 取消后台任务
    consumer_task.cancel()

    try:
        await consumer_task
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    asyncio.run(main())

# ================================= Redis + 时间戳计算 ===========================

"""
-- lua实现伪代码


local water = tonumber(redis.call('HGET', key, 'water') or 0)
local last = tonumber(redis.call('HGET', key, 'last_time') or now)

-- 计算经过时间后，已经漏出的水量
local leaked = (now - last) * leak_rate

-- 更新水量
water = math.max(0, water - leaked)

-- 判断桶是否已满
if water + 1 > capacity then
    return 0
end

-- 新请求进入
water = water + 1

redis.call('HSET', key,
    'water', water,
    'last_time', now
)

return 1
"""
