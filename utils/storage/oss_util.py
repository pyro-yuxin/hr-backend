"""
@Time : 2026/11/06 15:30
@Author : yuxin
@description : 封装私有 OSS 简历对象的异步上传、下载、存在性检查和删除。
@highlights : 进程复用有界连接池；显式凭据、固定桶和前缀；流式读取限制大小和总时长。
@problem : 上下文只可在创建它的事件循环使用；上传源文件须在调用期间保持不变。
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Self, TypeVar
from urllib.parse import urlsplit

import aiofiles
import aiofiles.os
import aiohttp
import alibabacloud_oss_v2 as oss
from alibabacloud_oss_v2.aio import AsyncClient
from alibabacloud_oss_v2.aio.transport import AioHttpClient
from alibabacloud_oss_v2.crc import Crc64

_CHUNK_BYTES = 64 * 1024
_T = TypeVar("_T")


class OssStorageError(OSError):
    """提供不包含凭据、请求签名或服务端响应正文的存储错误。"""


class OssNotConfiguredError(OssStorageError):
    """OSS 必要配置缺失或无效。"""


class OssObjectNotFoundError(OssStorageError):
    """请求的简历对象不存在。"""


def _underlying_error(error: Exception) -> Exception:
    """解开 SDK 的操作异常，以判断状态码；不暴露上游异常文本。"""
    for _ in range(4):
        if not isinstance(
            error,
            (
                oss.exceptions.OperationError,
                oss.exceptions.RequestError,
                oss.exceptions.ResponseError,
            ),
        ):
            break
        nested = error.unwrap()
        if not isinstance(nested, Exception) or nested is error:
            break
        error = nested
    return error


def _safe_error(error: Exception) -> OssStorageError:
    """将 SDK、网络及本地 I/O 错误转换为安全的统一异常。"""
    if isinstance(error, OssStorageError):
        return error
    cause = _underlying_error(error)
    if isinstance(cause, oss.exceptions.ServiceError) and cause.status_code == 404:
        return OssObjectNotFoundError("简历文件不存在")
    if isinstance(cause, TimeoutError):
        return OssStorageError("文件存储操作超时，请稍后重试")
    return OssStorageError("文件存储暂不可用，请稍后重试")


class OssObject:
    """持有一次有期限的对象响应；仅在 open_read 上下文内读取一次。"""

    def __init__(
        self,
        response: oss.AsyncHttpResponse,
        *,
        size: int,
        max_bytes: int,
        deadline: float,
        read_timeout: float,
    ) -> None:
        self.size = size
        self.content_type = response.headers.get("Content-Type")
        self._response = response
        self._max_bytes = max_bytes
        self._deadline = deadline
        self._read_timeout = read_timeout
        self._consumed = False

    async def chunks(self) -> AsyncIterator[bytes]:
        """分块读取并校验长度和可用的 CRC64；超限、截断或超时抛出安全错误。"""
        if self._consumed:
            raise OssStorageError("文件响应不可重复读取")
        self._consumed = True
        received = 0
        checksum = Crc64(0)
        expected_crc = self._response.headers.get("x-oss-hash-crc64ecma")
        iterator = self._response.iter_bytes(block_size=_CHUNK_BYTES)
        try:
            while True:
                remaining = self._deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                try:
                    async with asyncio.timeout(min(self._read_timeout, remaining)):
                        chunk = await anext(iterator)
                except StopAsyncIteration:
                    break
                received += len(chunk)
                if received > self._max_bytes or received > self.size:
                    raise OssStorageError("简历文件超出允许大小或响应长度异常")
                checksum.update(chunk)
                yield chunk
            if received != self.size:
                raise OssStorageError("简历文件未完整读取，请重试")
            if expected_crc is not None and str(checksum.sum64()) != str(expected_crc):
                raise OssStorageError("简历文件完整性校验失败，请重试")
        except Exception as error:
            raise _safe_error(error) from None


class OssUtil:
    """借用同一事件循环内的异步 OSS 客户端，仅操作配置桶下的具名对象。"""

    def __init__(
        self,
        client: AsyncClient,
        *,
        bucket: str,
        prefix: str,
        connect_timeout: float,
        read_timeout: float,
        operation_timeout: float,
        max_connections: int,
        max_attempts: int,
    ) -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = prefix
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._operation_timeout = operation_timeout
        self._max_attempts = max_attempts
        self._slots = asyncio.Semaphore(max_connections)

    @classmethod
    @asynccontextmanager
    async def connection(
        cls,
        *,
        region: str,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        access_key_secret: str,
        prefix: str = "resumes/",
        connect_timeout: float = 5,
        read_timeout: float = 30,
        operation_timeout: float = 90,
        max_connections: int = 8,
        max_attempts: int = 2,
    ) -> AsyncIterator[Self]:
        """建立进程内共享池并在退出时关闭；所有配置显式传入，不读取系统环境。"""
        if not all(
            value and value.strip()
            for value in (
                region,
                endpoint,
                bucket,
                access_key_id,
                access_key_secret,
            )
        ):
            raise OssNotConfiguredError("请先在 .env 中完整配置 OSS")
        endpoint = endpoint.strip()
        if "://" not in endpoint:
            endpoint = f"https://{endpoint}"
        try:
            address = urlsplit(endpoint)
        except ValueError:
            raise OssNotConfiguredError("OSS Endpoint 必须是有效的 HTTPS 服务地址") from None
        if (
            address.scheme != "https"
            or not address.hostname
            or address.username
            or address.password
            or address.path not in ("", "/")
            or address.query
            or address.fragment
        ):
            raise OssNotConfiguredError("OSS Endpoint 必须是有效的 HTTPS 服务地址")
        if (
            min(connect_timeout, read_timeout, operation_timeout, max_connections, max_attempts)
            <= 0
        ):
            raise OssNotConfiguredError("OSS 超时、连接数和尝试次数必须大于零")
        prefix = prefix.rstrip("/")
        if (
            not prefix
            or "\\" in prefix
            or any(ord(char) < 32 for char in prefix)
            or any(part in ("", ".", "..") for part in prefix.split("/"))
        ):
            raise OssNotConfiguredError("OSS 对象前缀配置无效")
        connector = aiohttp.TCPConnector(limit=max_connections, limit_per_host=max_connections)
        timeout = aiohttp.ClientTimeout(
            total=operation_timeout,
            connect=connect_timeout,
            sock_connect=connect_timeout,
            sock_read=read_timeout,
        )
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            trust_env=False,
            auto_decompress=False,
        ) as session:
            transport = AioHttpClient(
                session=session,
                connect_timeout=connect_timeout,
                readwrite_timeout=read_timeout,
                max_connections=max_connections,
                proxy_host=None,
                enabled_redirect=False,
            )
            client = AsyncClient(
                oss.Config(
                    region=region,
                    endpoint=endpoint,
                    signature_version="v4",
                    http_client=transport,
                    credentials_provider=oss.credentials.StaticCredentialsProvider(
                        access_key_id, access_key_secret
                    ),
                    # 应用统一重试，可为每次上传重新打开文件，避免流读到一半重放空数据。
                    retry_max_attempts=1,
                    connect_timeout=connect_timeout,
                    readwrite_timeout=read_timeout,
                    enabled_redirect=False,
                    proxy_host=None,
                )
            )
            try:
                yield cls(
                    client,
                    bucket=bucket,
                    prefix=f"{prefix}/",
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                    operation_timeout=operation_timeout,
                    max_connections=max_connections,
                    max_attempts=max_attempts,
                )
            finally:
                # SDK 借用 session，不负责关闭；外层上下文统一释放实际连接池。
                try:
                    async with asyncio.timeout(connect_timeout):
                        await client.close()
                except Exception as error:
                    raise _safe_error(error) from None

    def _key(self, filename: str) -> str:
        """只接受单个文件名，防止输入越过配置前缀。"""
        if (
            not filename
            or filename in (".", "..")
            or filename != filename.strip()
            or any(char in filename for char in ("/", "\\", ":"))
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        ):
            raise OssStorageError("简历文件标识无效")
        return f"{self._prefix}{filename}"

    @asynccontextmanager
    async def _lease(self) -> AsyncIterator[float]:
        """限制在途对象数及等待时间；流响应在关闭前持续占用一个名额。"""
        deadline = asyncio.get_running_loop().time() + self._operation_timeout
        try:
            await asyncio.wait_for(
                self._slots.acquire(), min(self._connect_timeout, self._operation_timeout)
            )
        except TimeoutError:
            raise OssStorageError("文件存储繁忙，请稍后重试") from None
        try:
            yield deadline
        finally:
            self._slots.release()

    async def _request(self, operation: Callable[[], Awaitable[_T]], deadline: float) -> _T:
        """在总期限内重试瞬时网络或服务错误；认证、参数和不存在错误不重试。"""
        for attempt in range(self._max_attempts):
            try:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    return await operation()
            except Exception as error:
                cause = _underlying_error(error)
                transient = isinstance(
                    cause, (TimeoutError, aiohttp.ClientError, ConnectionError)
                ) or (
                    isinstance(cause, oss.exceptions.ServiceError)
                    and (cause.status_code == 429 or cause.status_code >= 500)
                )
                remaining = deadline - asyncio.get_running_loop().time()
                if not transient or attempt + 1 >= self._max_attempts or remaining <= 0:
                    raise _safe_error(error) from None
                await asyncio.sleep(min(0.2 * (2 ** min(attempt, 3)), remaining))
        raise OssStorageError("文件存储暂不可用，请稍后重试")

    async def _close_response(self, response: oss.AsyncHttpResponse) -> None:
        """有界地关闭单次响应；关闭失败也不泄露上游请求详情。"""
        try:
            async with asyncio.timeout(self._connect_timeout):
                await response.close()
        except Exception as error:
            raise _safe_error(error) from None

    async def upload_file(self, file_path: Path, filename: str, content_type: str) -> None:
        """以相同对象键上传稳定的临时文件；失败重试会重新打开文件并从头读取。"""
        key = self._key(filename)
        if not content_type or any(ord(char) < 32 for char in content_type):
            raise OssStorageError("文件类型无效")

        async def upload() -> None:
            size = (await aiofiles.os.stat(file_path)).st_size
            async with aiofiles.open(file_path, "rb") as source:

                async def chunks() -> AsyncIterator[bytes]:
                    while chunk := await source.read(_CHUNK_BYTES):
                        yield chunk

                await self._client.put_object(
                    oss.PutObjectRequest(
                        bucket=self._bucket,
                        key=key,
                        body=chunks(),
                        content_length=size,
                        content_type=content_type,
                    )
                )

        async with self._lease() as deadline:
            await self._request(upload, deadline)

    async def exists(self, filename: str) -> bool:
        """用 HEAD 检查对象是否存在；仅 404 返回 False，权限和网络故障继续抛出异常。"""
        key = self._key(filename)
        async with self._lease() as deadline:
            try:
                await self._request(
                    lambda: self._client.head_object(
                        oss.HeadObjectRequest(
                            bucket=self._bucket,
                            key=key,
                        )
                    ),
                    deadline,
                )
                return True
            except OssObjectNotFoundError:
                return False

    async def delete(self, filename: str) -> None:
        """删除当前桶和前缀下的单个对象；对象已不存在时视为成功。"""
        key = self._key(filename)
        async with self._lease() as deadline:
            try:
                await self._request(
                    lambda: self._client.delete_object(
                        oss.DeleteObjectRequest(
                            bucket=self._bucket,
                            key=key,
                        )
                    ),
                    deadline,
                )
            except OssObjectNotFoundError:
                pass

    @asynccontextmanager
    async def open_read(self, filename: str, *, max_bytes: int) -> AsyncIterator[OssObject]:
        """在返回响应前检查存在性及长度；结束、取消、超时均关闭响应流。"""
        key = self._key(filename)
        if max_bytes <= 0:
            raise OssStorageError("文件大小上限必须大于零")
        async with self._lease() as deadline:
            # 1.4.1 的 get_object 会整块读取，get_object_as_stream 会无限续传。
            # 使用 SDK 公开操作接口保留签名、错误处理，并由本工具管理单次流的边界。
            result = await self._request(
                lambda: self._client.invoke_operation(
                    oss.OperationInput(
                        op_name="GetObject",
                        method="GET",
                        bucket=self._bucket,
                        key=key,
                        op_metadata={"response-stream": True},
                    )
                ),
                deadline,
            )
            response = result.http_response

            async def expire() -> None:
                await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
                await self._close_response(response)

            expiry = asyncio.create_task(expire())
            try:
                raw_size = response.headers.get("Content-Length")
                try:
                    size = int(raw_size)
                except (TypeError, ValueError):
                    raise OssStorageError("文件存储响应缺少有效长度") from None
                if size < 0 or size > max_bytes:
                    raise OssStorageError("简历文件超出允许大小")
                yield OssObject(
                    response,
                    size=size,
                    max_bytes=max_bytes,
                    deadline=deadline,
                    read_timeout=self._read_timeout,
                )
            finally:
                expiry.cancel()
                await asyncio.gather(expiry, return_exceptions=True)
                await self._close_response(response)

    async def download(self, file_path: Path, filename: str, *, max_bytes: int) -> None:
        """将有大小限制的对象分块写到调用方拥有的临时路径，不保存长期本地副本。"""
        try:
            async with self.open_read(filename, max_bytes=max_bytes) as obj:
                async with aiofiles.open(file_path, "wb") as target:
                    async for chunk in obj.chunks():
                        await target.write(chunk)
        except Exception as error:
            raise _safe_error(error) from None
