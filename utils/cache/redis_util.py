"""
@Time : 2026/11/03 18:01
@Author : yuxin
@description : 封装异步 Redis 的字符串读写、限时占用和一次性读取。
@highlights : 实例按配置创建客户端，在异步上下文内复用有界连接池。
@problem : 每个实例的连接池仅供所属进程和事件循环使用。
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Self

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff


class RedisUtil:
    """管理异步 Redis 客户端和连接池，为业务提供 UTF-8 字符串操作。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        max_connections: int,
        username: str | None = None,
        password: str | None = None,
        db: int = 0,
        connect_timeout: float = 3,
        socket_timeout: float = 5,
    ) -> None:
        """创建本实例持有的 Redis 客户端。

        Args:
            host: Redis 主机名或 IP 地址。
            port: Redis 服务端口。
            max_connections: 本实例连接池允许的最大连接数。
            username: Redis ACL 用户名，使用默认用户时可省略。
            password: Redis 认证密码。
            db: Redis 逻辑数据库编号。
            connect_timeout: 单次建立连接的超时秒数。
            socket_timeout: 套接字读写的超时秒数。
        """
        self._client = Redis(
            host=host,
            port=port,
            username=username,
            password=password,
            db=db,
            decode_responses=True,
            max_connections=max_connections,
            socket_connect_timeout=connect_timeout,
            socket_timeout=socket_timeout,
            # 断线时不能确定一次性操作是否已生效，禁止驱动重放命令。
            retry=Retry(NoBackoff(), 0),
        )

    async def __aenter__(self) -> Self:
        """提供已验证连接可用的 Redis 工具实例。

        Returns:
            当前实例，可在上下文内共享给多个协程。

        Raises:
            RedisError: Redis 连接、认证或可用性检查失败。
        """
        await self._client.__aenter__()
        try:
            await self._client.ping()
        except BaseException as exc:
            # 进入失败时 Python 不会调用本对象的退出方法，须释放已进入的客户端上下文。
            await self._client.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """结束客户端的使用，最后一个上下文退出时释放连接池。

        Args:
            exc_type: 触发退出的异常类型，正常退出时为 None。
            exc: 触发退出的异常实例，正常退出时为 None。
            traceback: 异常的回溯信息，正常退出时为 None。
        """
        await self._client.__aexit__(exc_type, exc, traceback)

    async def get(self, key: str) -> str | None:
        """返回键对应的字符串，键不存在或已过期时返回 None。"""
        return await self._client.get(key)

    @asynccontextmanager
    async def lock(self, key: str, *, timeout: float) -> AsyncIterator[None]:
        """按键跨进程互斥；限制等待及持锁时间，进程中断后由 Redis 回收租约。"""
        async with self._client.lock(key, timeout=timeout + 10, blocking_timeout=timeout):
            async with asyncio.timeout(timeout):
                yield

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        """写入一个字符串，有效期以秒计，零或 None 表示长期保留。"""
        await self._client.set(key, value, ex=ex or None)

    async def set_if_absent(self, key: str, value: str, *, ex: int) -> bool:
        """原子地写入键和以秒计的有效期，已有键时返回 False。"""
        return bool(await self._client.set(key, value, nx=True, ex=ex))

    async def delete(self, key: str) -> None:
        """删除指定键；键已过期或不存在时无需处理。"""
        await self._client.delete(key)

    async def increment_with_expiry(self, key: str, seconds: int) -> int:
        """原子递增窗口计数，首次写入时设置有效期，返回窗口内的次数。"""
        script = "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n"
        return int(await self._client.eval(script, 1, key, seconds))

    async def get_delete(self, key: str) -> str | None:
        """原子读取并删除指定键，仅首个调用者得到值，键不存在时返回 None。"""
        return await self._client.getdel(key)

    async def delete_if_value(self, key: str, expected: str) -> bool:
        """原子比较并删除字符串键；已过期、已消费或值被替换时返回 False。"""
        script = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
        return bool(await self._client.eval(script, 1, key, expected))
