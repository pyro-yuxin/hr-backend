"""
@Time : 2026/11/06 15:30
@Author : yuxin
@description : 离线验证 OSS 工具的签名调用、流边界及资源释放。
@highlights : 保留真实 OSS SDK，替换 HTTP 传输；不需要真实账号或网络连接。
@problem : 远端桶权限、Endpoint 和真实网络需在用户配置完成后单独验证。
"""

import asyncio
import os
import tempfile
import unittest
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import alibabacloud_oss_v2 as oss
from alibabacloud_oss_v2.crc import Crc64

from tests import load_test_settings

load_test_settings()

from utils.storage.oss_util import (
    OssNotConfiguredError,
    OssObjectNotFoundError,
    OssStorageError,
    OssUtil,
)


class FakeResponse:
    """模拟 OSS HTTP 响应，记录响应流消费和关闭行为。"""

    def __init__(
        self,
        data: bytes = b"resume",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        error: Exception | None = None,
        pause: asyncio.Event | None = None,
    ) -> None:
        self.data = data
        self.status_code = status
        self.reason = "Synthetic response"
        self.headers = oss.CaseInsensitiveDict(
            {
                "Content-Length": str(len(data)),
                "Content-Type": "application/pdf",
                "Date": "Fri, 06 Nov 2026 07:30:00 GMT",
            }
        )
        self.headers.update(headers or {})
        self.error = error
        self.pause = pause
        self.request: oss.HttpRequest | None = None
        self.is_stream_consumed = False
        self.is_closed = False
        self.reads = 0

    @property
    def content(self) -> bytes:
        """返回 SDK 错误处理使用的合成正文。"""
        return self.data

    async def read(self) -> bytes:
        """模拟错误响应读取，不访问网络。"""
        self.reads += 1
        self.is_stream_consumed = True
        return self.data

    async def close(self) -> None:
        """记录响应已被释放。"""
        self.is_closed = True

    async def iter_bytes(self, *, block_size: int) -> AsyncIterator[bytes]:
        """按请求块大小产生数据，支持可控的取消或传输中断场景。"""
        if self.pause is not None:
            await self.pause.wait()
        if self.is_closed:
            raise ConnectionError("synthetic closed response")
        for offset in range(0, len(self.data), block_size):
            yield self.data[offset : offset + block_size]
        if self.error:
            raise self.error
        self.is_stream_consumed = True


class FakeTransport:
    """替代 HTTP 层，保留 SDK 请求签名、序列化、CRC64 和错误解析。"""

    def __init__(self) -> None:
        self.responses: deque[FakeResponse | Exception] = deque()
        self.requests: list[oss.HttpRequest] = []
        self.payloads: list[bytes] = []
        self.stream_flags: list[bool] = []
        self.close_count = 0

    async def send(self, request: oss.HttpRequest, **kwargs: object) -> FakeResponse:
        """消费真实 SDK 包装的异步上传流，并返回排队的合成响应。"""
        self.requests.append(request)
        self.stream_flags.append(bool(kwargs.get("stream")))
        payload = bytearray()
        if request.method == "PUT":
            async for chunk in request.body:
                payload.extend(chunk)
        self.payloads.append(bytes(payload))
        outcome = self.responses.popleft() if self.responses else FakeResponse(b"")
        if isinstance(outcome, Exception):
            raise outcome
        outcome.request = request
        if request.method == "PUT":
            checksum = Crc64(0)
            checksum.update(payload)
            outcome.headers["x-oss-hash-crc64ecma"] = str(checksum.sum64())
        return outcome

    async def close(self) -> None:
        """记录 SDK 是否关闭借用的 transport。"""
        self.close_count += 1


class OssUtilTests(unittest.IsolatedAsyncioTestCase):
    """验证具名对象访问、有限重试、流式边界和进程资源生命周期。"""

    def setUp(self) -> None:
        self.transport = FakeTransport()
        self.factory = self.enterContext(
            patch("utils.storage.oss_util.AioHttpClient", return_value=self.transport)
        )

    @asynccontextmanager
    async def connection(self, **overrides: object) -> AsyncIterator[OssUtil]:
        """使用完全合成的显式配置创建真实 SDK 客户端。"""
        config = {
            "region": "cn-hangzhou",
            "endpoint": "oss-cn-hangzhou.aliyuncs.com",
            "bucket": "synthetic-resumes",
            "access_key_id": "explicit-test-id",
            "access_key_secret": "explicit-test-secret",
            "connect_timeout": 0.5,
            "read_timeout": 1,
            "operation_timeout": 2,
            "max_connections": 2,
            "max_attempts": 2,
        }
        config.update(overrides)
        async with OssUtil.connection(**config) as storage:
            yield storage

    async def test_shared_pool_uses_explicit_credentials_and_ignores_environment(self) -> None:
        """SDK 复用一个客户端，签名只使用显式凭据，系统代理和环境密钥无效。"""
        with patch.dict(
            os.environ,
            {
                "OSS_ACCESS_KEY_ID": "system-test-id",
                "OSS_ACCESS_KEY_SECRET": "system-test-secret",
                "HTTPS_PROXY": "http://proxy.invalid:9999",
            },
        ):
            async with self.connection() as storage:
                await storage.delete("one.pdf")
                await storage.delete("two.docx")
                session = self.factory.call_args.kwargs["session"]
                self.assertFalse(session.trust_env)
                self.assertFalse(session.auto_decompress)
                self.assertEqual(session.connector.limit, 2)
                self.assertEqual(session.connector.limit_per_host, 2)
                self.assertFalse(session.closed)
                self.assertEqual(self.transport.close_count, 0)
                self.assertEqual(self.factory.call_count, 1)
                for request in self.transport.requests:
                    self.assertIn("explicit-test-id", request.headers["Authorization"])
                    self.assertNotIn("system-test-id", request.headers["Authorization"])
                    self.assertIn(
                        "synthetic-resumes.oss-cn-hangzhou.aliyuncs.com/resumes/", request.url
                    )
            self.assertTrue(session.closed)
            self.assertEqual(self.transport.close_count, 1)

    async def test_missing_config_and_invalid_prefix_do_not_create_client(self) -> None:
        """配置缺失或前缀越界时，在打开连接池前拒绝操作。"""
        for overrides in (
            {"access_key_secret": ""},
            {"prefix": "../other"},
            {"prefix": "/resumes"},
            {"endpoint": "http://oss.example.org"},
            {"max_attempts": 0},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(OssNotConfiguredError):
                async with self.connection(**overrides):
                    self.fail("invalid configuration must not enter")
        self.factory.assert_not_called()

    async def test_object_keys_never_escape_bucket_prefix(self) -> None:
        """路径、控制字符和空标识均不得到达 SDK。"""
        async with self.connection() as storage:
            for filename in (
                "",
                ".",
                "..",
                "../a.pdf",
                "a/b.pdf",
                "a\\b.pdf",
                "C:a.pdf",
                " a.pdf",
                "a\x00.pdf",
            ):
                with self.subTest(filename=filename), self.assertRaises(OssStorageError):
                    await storage.delete(filename)
        self.assertEqual(self.transport.requests, [])

    async def test_upload_retries_same_key_with_complete_file_and_crc(self) -> None:
        """失败后从头打开文件；第二次仍上传完整数据且只重试到设定次数。"""
        content = b"synthetic resume\n" * 9000
        self.transport.responses.extend([ConnectionError("synthetic reset"), FakeResponse(b"")])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            source = Path(folder) / "source.docx"
            source.write_bytes(content)
            async with self.connection() as storage:
                await storage.upload_file(
                    source,
                    "synthetic.docx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
        self.assertEqual(self.transport.payloads, [content, content])
        self.assertEqual(len({request.url for request in self.transport.requests}), 1)
        self.assertEqual(self.transport.requests[0].headers["Content-Length"], str(len(content)))

    async def test_stream_checks_headers_before_yield_and_crc_after_consumption(self) -> None:
        """读取使用单次流，不预读全文；完整消费后验证 OSS 返回的 CRC64。"""
        content = b"synthetic-pdf" * 15000
        checksum = Crc64(0)
        checksum.update(content)
        response = FakeResponse(content, headers={"x-oss-hash-crc64ecma": str(checksum.sum64())})
        self.transport.responses.append(response)
        async with self.connection() as storage:
            async with storage.open_read("synthetic.pdf", max_bytes=len(content)) as obj:
                self.assertEqual(obj.size, len(content))
                self.assertEqual(obj.content_type, "application/pdf")
                self.assertEqual(response.reads, 0)
                self.assertFalse(response.is_closed)
                chunks = [chunk async for chunk in obj.chunks()]
                self.assertEqual(b"".join(chunks), content)
                self.assertLessEqual(max(map(len, chunks)), 64 * 1024)
                with self.assertRaises(OssStorageError):
                    _ = [chunk async for chunk in obj.chunks()]
        self.assertEqual(self.transport.stream_flags, [True])
        self.assertTrue(response.is_closed)

    async def test_read_404_precedes_yield_delete_404_is_idempotent(self) -> None:
        """不存在的对象在构建下载响应前报错，删除同一不存在对象则成功。"""
        missing = b"<Error><Code>NoSuchKey</Code><Message>synthetic missing</Message></Error>"
        self.transport.responses.extend(
            [FakeResponse(missing, status=404), FakeResponse(missing, status=404)]
        )
        async with self.connection() as storage:
            with self.assertRaises(OssObjectNotFoundError):
                async with storage.open_read("missing.pdf", max_bytes=100):
                    self.fail("missing object must not yield")
            await storage.delete("missing.pdf")
        self.assertEqual(len(self.transport.requests), 2)

    async def test_exists_uses_head_and_only_missing_objects_return_false(self) -> None:
        """缓存检查不下载正文；404 表示缺失，403 必须报告存储错误而不是触发重复转换。"""
        self.transport.responses.extend(
            [
                FakeResponse(b""),
                FakeResponse(b"", status=404),
                FakeResponse(b"", status=403),
            ]
        )
        async with self.connection() as storage:
            self.assertTrue(await storage.exists("cached.docx.preview.pdf"))
            self.assertFalse(await storage.exists("missing.docx.preview.pdf"))
            with self.assertRaises(OssStorageError):
                await storage.exists("denied.docx.preview.pdf")
        self.assertEqual(
            [request.method for request in self.transport.requests], ["HEAD", "HEAD", "HEAD"]
        )

    async def test_permissions_error_is_sanitized_and_never_retried(self) -> None:
        """上游详细错误不进入业务异常，权限拒绝不触发额外请求。"""
        response = FakeResponse(
            b"<Error><Code>AccessDenied</Code><Message>private-signature-detail</Message></Error>",
            status=403,
        )
        self.transport.responses.append(response)
        async with self.connection() as storage:
            with self.assertRaises(OssStorageError) as raised:
                await storage.delete("synthetic.pdf")
        self.assertNotIn("private-signature-detail", str(raised.exception))
        self.assertNotIn("aliyuncs", str(raised.exception))
        self.assertEqual(len(self.transport.requests), 1)
        self.assertTrue(response.is_closed)

    async def test_server_error_retries_stop_at_configured_attempt_count(self) -> None:
        """服务暂时错误最多尝试配置次数，不与 SDK 内置重试叠加。"""
        error_body = (
            b"<Error><Code>InternalError</Code><Message>synthetic unavailable</Message></Error>"
        )
        self.transport.responses.extend(
            [
                FakeResponse(error_body, status=503),
                FakeResponse(error_body, status=503),
                FakeResponse(),
            ]
        )
        async with self.connection(max_attempts=2) as storage:
            with self.assertRaises(OssStorageError):
                await storage.delete("synthetic.pdf")
        self.assertEqual(len(self.transport.requests), 2)
        self.assertEqual(len(self.transport.responses), 1)

    async def test_stalled_stream_uses_read_deadline_without_retry(self) -> None:
        """响应头已收到但正文停滞时，读超时关闭流并直接返回失败。"""
        response = FakeResponse(pause=asyncio.Event())
        self.transport.responses.append(response)
        async with self.connection(read_timeout=0.02, operation_timeout=1) as storage:
            with self.assertRaisesRegex(OssStorageError, "超时"):
                async with storage.open_read("synthetic.pdf", max_bytes=100) as obj:
                    _ = [chunk async for chunk in obj.chunks()]
        self.assertTrue(response.is_closed)
        self.assertEqual(len(self.transport.requests), 1)

    async def test_size_truncation_and_crc_failures_release_response(self) -> None:
        """过大响应、虚假长度、传输截断和 CRC 不一致均不能当作成功下载。"""
        responses = [
            FakeResponse(b"abc", headers={"Content-Length": "100"}),
            FakeResponse(b"abc", headers={"Content-Length": "unknown"}),
            FakeResponse(b"abcdef", headers={"Content-Length": "2"}),
            FakeResponse(b"ab", headers={"Content-Length": "3"}),
            FakeResponse(b"abc", headers={"x-oss-hash-crc64ecma": "1"}),
        ]
        self.transport.responses.extend(responses)
        async with self.connection() as storage:
            for response in responses:
                with self.subTest(headers=response.headers), self.assertRaises(OssStorageError):
                    async with storage.open_read("synthetic.pdf", max_bytes=10) as obj:
                        _ = [chunk async for chunk in obj.chunks()]
                self.assertTrue(response.is_closed)

    async def test_cancelled_stream_and_connection_close_all_resources(self) -> None:
        """读取任务取消时，响应流、SDK 和其进程连接池均被关闭。"""
        response = FakeResponse(pause=asyncio.Event())
        self.transport.responses.append(response)
        entered = asyncio.Event()

        async def reader() -> None:
            async with self.connection() as storage:
                async with storage.open_read("synthetic.pdf", max_bytes=100) as obj:
                    entered.set()
                    _ = [chunk async for chunk in obj.chunks()]

        task = asyncio.create_task(reader())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(response.is_closed)
        self.assertTrue(self.factory.call_args.kwargs["session"].closed)
        self.assertEqual(self.transport.close_count, 1)

    async def test_pool_wait_and_idle_response_have_finite_deadlines(self) -> None:
        """慢消费者占满池时等待有界；即使没有继续读，超时也会关闭响应连接。"""
        response = FakeResponse()
        self.transport.responses.append(response)
        async with self.connection(
            max_connections=1, connect_timeout=0.02, operation_timeout=0.06
        ) as storage:
            async with storage.open_read("synthetic.pdf", max_bytes=100) as obj:
                with self.assertRaisesRegex(OssStorageError, "繁忙"):
                    await storage.delete("other.pdf")
                self.assertEqual(len(self.transport.requests), 1)
                await asyncio.sleep(0.07)
                self.assertTrue(response.is_closed)
                with self.assertRaisesRegex(OssStorageError, "超时"):
                    _ = [chunk async for chunk in obj.chunks()]
            await storage.delete("other.pdf")
        self.assertEqual(len(self.transport.requests), 2)

    async def test_stream_disconnect_is_not_replayed_and_download_is_chunked(self) -> None:
        """传输中断直接失败，不启用 SDK 无限续传；成功下载按块写入临时路径。"""
        interrupted = FakeResponse(b"abc", error=ConnectionError("synthetic interrupted"))
        content = b"synthetic resume" * 12000
        self.transport.responses.extend([interrupted, FakeResponse(content)])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            destination = Path(folder) / "download.docx"
            async with self.connection() as storage:
                with self.assertRaises(OssStorageError):
                    await storage.download(destination, "synthetic.docx", max_bytes=len(content))
                self.assertEqual(len(self.transport.requests), 1)
                self.assertTrue(interrupted.is_closed)
                await storage.download(destination, "synthetic.docx", max_bytes=len(content))
            self.assertEqual(destination.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
