"""
@Time : 2026/11/06 16:00
@Author : yuxin
@module : 离线验证 OSS 简历存储、预览复用、事务补偿和临时文件释放。
@description : 离线验证 OSS 简历存储、预览复用、事务补偿和临时文件释放。
@highlights : 用内存存储和 SQLite 覆盖并发、超时、取消及缓存复用，不调用真实 OSS。
@problem : 不验证阿里云账号权限和真实网络可用性。
"""

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from threading import Event as ThreadEvent
from unittest.mock import AsyncMock, patch

import httpx
import pymupdf
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from tests import load_test_settings

load_test_settings()

from services.resume.extraction import ResumeReader
from services.resume.preview import ResumePreviewBusy, ResumePreviewService

from models import Base
from models.candidate.model import ResumeModel
from models.user.model import DepartmentModel, UserModel
from schemas.candidate.assessment_schema import AgentCandidateSchema
from services.resume.service import ResumeService
from settings import settings
from utils.documents.word2pdf_util import WordToPdf, WordToPdfError
from utils.documents.formats_util import DocumentTextError
from utils.documents.pdf_util import PdfReader
from utils.documents.word_util import WordParser
from utils.storage.oss_util import OssNotConfiguredError, OssObjectNotFoundError, OssStorageError


class FakeOssObject:
    """保存对象元信息，并按小块提供异步内容以覆盖流式响应路径。"""

    def __init__(self, data: bytes, content_type: str) -> None:
        self.data = data
        self.size = len(data)
        self.content_type = content_type

    async def chunks(self) -> AsyncIterator[bytes]:
        """按固定小块返回内存对象，模拟网络读取而不创建外部连接。"""
        for offset in range(0, len(self.data), 128):
            yield self.data[offset : offset + 128]


class FakeOssStorage:
    """与 OSS util 接口一致的内存替身，记录业务调用和临时路径。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.uploads: list[tuple[Path, str, str]] = []
        self.downloads: list[tuple[Path, str]] = []
        self.deletes: list[str] = []
        self.reads: list[str] = []
        self.closed_reads: list[str] = []
        self.existence_checks: list[str] = []
        self.upload_error: BaseException | None = None
        self.download_error: BaseException | None = None
        self.read_error: BaseException | None = None

    async def exists(self, filename: str) -> bool:
        """查询内存对象是否存在，存储故障不能被误认为缓存缺失。"""
        self.existence_checks.append(filename)
        if self.read_error is not None:
            raise self.read_error
        return filename in self.objects

    async def upload_file(self, path: Path, filename: str, content_type: str) -> None:
        """读取临时文件写入内存存储，可注入上传异常。"""
        self.uploads.append((Path(path), filename, content_type))
        if self.upload_error is not None:
            raise self.upload_error
        self.objects[filename] = Path(path).read_bytes()
        self.content_types[filename] = content_type

    async def download(self, path: Path, filename: str, *, max_bytes: int) -> None:
        """将对象写入任务临时路径，模拟缺失、超限或下载途中故障。"""
        self.downloads.append((Path(path), filename))
        if self.download_error is not None:
            Path(path).write_bytes(b"partial download")
            raise self.download_error
        if filename not in self.objects:
            raise OssObjectNotFoundError("简历对象不存在")
        data = self.objects[filename]
        if len(data) > max_bytes:
            raise OssStorageError("对象超过允许大小")
        Path(path).write_bytes(data)

    async def delete(self, filename: str) -> None:
        """删除本次失败上传的对象并记录补偿行为。"""
        self.deletes.append(filename)
        self.objects.pop(filename, None)
        self.content_types.pop(filename, None)

    @asynccontextmanager
    async def open_read(self, filename: str, *, max_bytes: int):
        """返回对象流，退出时记录关闭；参数与真实 OSS 读取接口一致。"""
        self.reads.append(filename)
        if self.read_error is not None:
            raise self.read_error
        if filename not in self.objects:
            raise OssObjectNotFoundError("简历对象不存在")
        data = self.objects[filename]
        if len(data) > max_bytes:
            raise OssStorageError("对象超过允许大小")
        try:
            yield FakeOssObject(data, self.content_types.get(filename, "application/octet-stream"))
        finally:
            self.closed_reads.append(filename)


class StorageSession:
    """适配简历保存服务需要的异步事务接口，底层为单次测试的 SQLite 会话。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    @asynccontextmanager
    async def begin(self):
        """提交或回滚一次简历登记事务。"""
        with self.session.begin():
            yield

    def add(self, entity) -> None:
        """把简历实体加入当前事务。"""
        self.session.add(entity)

    async def flush(self, objects=None) -> None:
        """刷新实体及其生成的主键。"""
        self.session.flush(objects)

    async def scalar(self, statement):
        """执行只读标量查询。"""
        return self.session.scalar(statement)


class ResumeStorageTests(unittest.IsolatedAsyncioTestCase):
    """验证原件只进入 OSS，临时文件不会在成功、失败或取消后残留。"""

    async def asyncSetUp(self) -> None:
        """建立隔离数据及合成 PDF，所有网络操作使用替身。"""
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.db = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.db.close)
        department = DepartmentModel(id="tech", name="技术部")
        self.user = UserModel(
            id="hr",
            username="hr",
            realname="测试 HR",
            email="hr@example.org",
            _password="unused",
            department=department,
            is_hr=True,
        )
        self.db.add_all([department, self.user])
        self.db.commit()
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500)))
        self.addAsyncCleanup(self.http.aclose)
        self.storage = FakeOssStorage()
        self.service = ResumeService(self.http, self.storage)
        self.addAsyncCleanup(self.service.preview.aclose)
        self.session = StorageSession(self.db)
        with pymupdf.open() as document:
            document.new_page().insert_text((50, 50), "Synthetic storage resume")
            self.pdf = document.tobytes()
        self.storage.objects["existing.pdf"] = self.pdf

    async def save_pdf(self):
        """通过正式简历保存服务提交合成 PDF。"""
        content = BytesIO(self.pdf)

        async def read(size: int) -> bytes:
            return content.read(size)

        return await self.service.save(
            "resume.pdf", "application/pdf", read, self.user, self.session
        )

    def assert_temporary_paths_removed(self) -> None:
        """检查储存适配器曾借用的原件及任务目录均已释放。"""
        paths = [entry[0] for entry in self.storage.uploads] + [
            entry[0] for entry in self.storage.downloads
        ]
        self.assertTrue(paths)
        for path in paths:
            self.assertFalse(path.exists(), str(path))
            self.assertFalse(path.parent.exists(), str(path.parent))

    async def test_upload_records_oss_key_and_cleans_local_temporary_file(self) -> None:
        """成功保存的数据库字段是文件名，原件由 OSS 持有，临时文件已释放。"""
        saved = await self.save_pdf()
        self.assertEqual(Path(saved.file_path).name, saved.file_path)
        self.assertTrue(saved.file_path.endswith(".pdf"))
        self.assertEqual(self.storage.objects[saved.file_path], self.pdf)
        self.assertEqual(self.storage.content_types[saved.file_path], "application/pdf")
        self.assert_temporary_paths_removed()

    async def test_failed_upload_never_creates_resume_record(self) -> None:
        """OSS 上传失败时不能产生可供候选人引用的简历记录。"""
        self.storage.upload_error = OssStorageError("synthetic upload failure")
        with self.assertRaises(OssStorageError):
            await self.save_pdf()
        self.assertEqual(self.db.scalar(select(func.count()).select_from(ResumeModel)), 0)
        self.assertEqual(set(self.storage.objects), {"existing.pdf"})
        self.assert_temporary_paths_removed()

    async def test_flush_failure_deletes_uploaded_object(self) -> None:
        """上传后数据库刷新失败时，回滚记录并补偿删除本次对象。"""
        with patch.object(
            self.session, "flush", AsyncMock(side_effect=RuntimeError("synthetic flush failure"))
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic flush failure"):
                await self.save_pdf()
        self.assertEqual(self.db.scalar(select(func.count()).select_from(ResumeModel)), 0)
        self.assertEqual(self.storage.deletes, [self.storage.uploads[0][1]])
        self.assertEqual(set(self.storage.objects), {"existing.pdf"})
        self.assert_temporary_paths_removed()

    async def test_commit_acknowledgement_failure_preserves_uploaded_object(self) -> None:
        """数据库可能已提交但确认丢失时保留 OSS 原件，避免删除已登记简历的文件。"""

        @asynccontextmanager
        async def uncertain_commit():
            with self.db.begin():
                yield
            raise OSError("synthetic commit acknowledgement lost")

        with patch.object(self.session, "begin", uncertain_commit):
            with self.assertRaisesRegex(OSError, "commit acknowledgement lost"):
                await self.save_pdf()
        saved = self.db.scalar(select(ResumeModel))
        self.assertIsNotNone(saved)
        self.assertEqual(self.storage.objects[saved.file_path], self.pdf)
        self.assertEqual(self.storage.deletes, [])
        self.assert_temporary_paths_removed()

    async def test_unconfigured_storage_fails_without_local_fallback(self) -> None:
        """没有 OSS 配置时明确失败，不偷偷回退到项目本地上传目录。"""
        self.service = ResumeService(self.http)
        with self.assertRaises(OssNotConfiguredError):
            await self.save_pdf()
        self.assertEqual(self.db.scalar(select(func.count()).select_from(ResumeModel)), 0)
        self.assertEqual(self.storage.uploads, [])

    async def test_parse_downloads_then_removes_temporary_original(self) -> None:
        """解析前按数据库文件名下载对象，成功后释放原件临时目录。"""
        self.service._ocr = AsyncMock(spec=ResumeReader)
        self.service._ocr.extract.return_value = AgentCandidateSchema(name="合成候选人")
        result = await self.service.parse("existing.pdf", "synthetic-task")
        self.assertEqual(result.name, "合成候选人")
        self.assertEqual(self.storage.downloads[0][1], "existing.pdf")
        self.assert_temporary_paths_removed()

    async def test_download_failure_removes_partial_temporary_file(self) -> None:
        """网络下载途中失败时，不保留已写入的部分简历文件。"""
        self.storage.download_error = OssStorageError("synthetic download failure")
        with self.assertRaises(OssStorageError):
            await self.service.parse("existing.pdf", "synthetic-task")
        self.assert_temporary_paths_removed()

    async def test_cancelled_download_removes_partial_temporary_file(self) -> None:
        """任务取消时遵守临时目录上下文退出规则，不泄漏原件。"""
        self.storage.download_error = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.service.parse("existing.pdf", "synthetic-task")
        self.assert_temporary_paths_removed()

    async def test_parse_exception_releases_downloaded_original(self) -> None:
        """渲染或解析异常也必须清理已下载的文件。"""
        with patch.object(
            self.service,
            "_extract_pages",
            AsyncMock(side_effect=DocumentTextError("synthetic render error")),
        ):
            with self.assertRaises(DocumentTextError):
                await self.service.parse("existing.pdf", "synthetic-task")
        self.assert_temporary_paths_removed()

    async def test_cancelled_render_waits_for_file_handle_before_cleanup(self) -> None:
        """渲染线程持有原件时取消请求，应先等待句柄释放再清理任务目录。"""
        entered = asyncio.Event()
        release = ThreadEvent()
        loop = asyncio.get_running_loop()
        remained_available: list[bool] = []

        def hold_original(path: Path) -> BytesIO:
            with path.open("rb") as original:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(timeout=5):
                    raise TimeoutError("synthetic render timeout")
                remained_available.append(path.exists())
                return BytesIO(original.read())

        with patch.object(PdfReader, "render_ocr_image", side_effect=hold_original):
            running = asyncio.create_task(self.service.parse("existing.pdf", "synthetic-task"))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                running.cancel()
                await asyncio.sleep(0)
                self.assertFalse(running.done())
                self.assertTrue(self.storage.downloads[0][0].exists())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=5)
        self.assertEqual(remained_available, [True])
        self.assert_temporary_paths_removed()

    async def test_cancelled_upload_releases_original_without_database_record(self) -> None:
        """上传阶段取消不留下数据库记录，借用的临时原件始终清理。"""
        self.storage.upload_error = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.save_pdf()
        self.assertEqual(self.db.scalar(select(func.count()).select_from(ResumeModel)), 0)
        self.assert_temporary_paths_removed()

    async def test_pdf_preview_reuses_original_without_conversion_or_copy(self) -> None:
        """PDF 本身即可预览，不下载、转换或保存额外副本。"""
        with patch.object(WordToPdf, "convert", AsyncMock()) as convert:
            self.assertEqual(await self.service.preview.prepare("existing.pdf"), "existing.pdf")
        convert.assert_not_awaited()
        self.assertEqual(self.storage.uploads, [])
        self.assertEqual(self.storage.downloads, [])

    async def test_word_preview_and_ocr_share_conversion_despite_cancelled_request(self) -> None:
        """关闭预览请求不取消 OCR 共用的转换，后续预览继续复用同一 OSS 副本。"""
        self.storage.objects["shared.docx"] = b"synthetic Word"
        entered, release = asyncio.Event(), asyncio.Event()

        async def convert(converter: WordToPdf) -> None:
            entered.set()
            await release.wait()
            Path(converter.output_pdf_path).write_bytes(self.pdf)

        self.service._ocr = AsyncMock(spec=ResumeReader)
        self.service._ocr.extract.return_value = AgentCandidateSchema(name="合成候选人")
        with (
            patch.object(WordParser, "validate"),
            patch.object(
                WordToPdf, "convert", autospec=True, side_effect=convert
            ) as converted,
        ):
            preview = asyncio.create_task(self.service.preview.prepare("shared.docx"))
            await asyncio.wait_for(entered.wait(), timeout=3)
            parse = asyncio.create_task(self.service.parse("shared.docx", "synthetic-task"))
            try:
                await asyncio.sleep(0)
                preview.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await preview
                self.assertFalse(parse.done())
            finally:
                release.set()
            result = await asyncio.wait_for(parse, timeout=5)
            self.assertEqual(result.name, "合成候选人")
            self.assertEqual(
                await self.service.preview.prepare("shared.docx"), "shared.docx.preview.pdf"
            )
        converted.assert_awaited_once()
        self.assertEqual(self.storage.objects["shared.docx.preview.pdf"], self.pdf)
        self.assertEqual([key for _, key in self.storage.downloads].count("shared.docx"), 1)
        self.assertEqual([key for _, key, _ in self.storage.uploads], ["shared.docx.preview.pdf"])
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))
        self.assertTrue(all(not path.exists() for path, _, _ in self.storage.uploads))

    async def test_preview_conversion_failure_can_retry_without_losing_original(self) -> None:
        """转换失败不发布预览副本且保留 Word 原件，修复转换器后可再次尝试。"""
        self.storage.objects["retry.docx"] = b"synthetic Word"
        with (
            patch.object(WordParser, "validate"),
            patch.object(
                WordToPdf,
                "convert",
                AsyncMock(side_effect=WordToPdfError("synthetic failure")),
            ),
        ):
            with self.assertRaises(DocumentTextError):
                await self.service.preview.prepare("retry.docx")
        self.assertNotIn("retry.docx.preview.pdf", self.storage.objects)
        self.assertEqual(self.storage.objects["retry.docx"], b"synthetic Word")
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))

        async def convert(converter: WordToPdf) -> None:
            Path(converter.output_pdf_path).write_bytes(self.pdf)

        with (
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
        ):
            self.assertEqual(
                await self.service.preview.prepare("retry.docx"), "retry.docx.preview.pdf"
            )

    async def test_existing_preview_survives_ocr_failure(self) -> None:
        """OCR 失败不删除已生成的预览，用户仍可查看简历。"""
        self.storage.objects["parsed.docx"] = b"synthetic Word"
        self.storage.objects["parsed.docx.preview.pdf"] = self.pdf
        with (
            patch.object(
                self.service,
                "_extract_pages",
                AsyncMock(side_effect=DocumentTextError("synthetic OCR failure")),
            ),
            patch.object(WordToPdf, "convert", AsyncMock()) as convert,
        ):
            with self.assertRaisesRegex(DocumentTextError, "synthetic OCR failure"):
                await self.service.parse("parsed.docx", "synthetic-task")
            self.assertEqual(
                await self.service.preview.prepare("parsed.docx"), "parsed.docx.preview.pdf"
            )
        convert.assert_not_awaited()
        self.assertEqual(self.storage.objects["parsed.docx.preview.pdf"], self.pdf)

    async def test_damaged_converted_pdf_is_not_uploaded_and_can_be_regenerated(self) -> None:
        """只有 PDF 文件头但结构损坏的导出不能进入缓存，下一次有效导出仍可成功。"""
        self.storage.objects["damaged.docx"] = b"synthetic Word"
        exported: list[Path] = []

        async def damaged(converter: WordToPdf) -> None:
            path = Path(converter.output_pdf_path)
            exported.append(path)
            path.write_bytes(b"%PDF-1.7\nsynthetic invalid document")

        with (
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=damaged),
        ):
            with self.assertRaises(DocumentTextError):
                await self.service.preview.prepare("damaged.docx")
        self.assertEqual(self.storage.uploads, [])
        self.assertNotIn("damaged.docx.preview.pdf", self.storage.objects)
        self.assertTrue(all(not path.exists() for path in exported))
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))

        async def valid(converter: WordToPdf) -> None:
            Path(converter.output_pdf_path).write_bytes(self.pdf)

        with (
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=valid),
        ):
            self.assertEqual(
                await self.service.preview.prepare("damaged.docx"), "damaged.docx.preview.pdf"
            )
        self.assertEqual(self.storage.objects["damaged.docx.preview.pdf"], self.pdf)
        self.assertEqual(len(self.storage.uploads), 1)

    async def test_preview_shutdown_waits_for_pdf_validation_file_handle(self) -> None:
        """取消生成任务时等待 PDF 校验线程释放句柄，然后清理副本而不上传。"""
        self.storage.objects["validating.docx"] = b"synthetic Word"
        entered, release = asyncio.Event(), ThreadEvent()
        loop = asyncio.get_running_loop()
        validated: list[Path] = []

        async def convert(converter: WordToPdf) -> None:
            Path(converter.output_pdf_path).write_bytes(self.pdf)

        def validate(path: Path) -> None:
            validated.append(path)
            with path.open("rb") as document:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(timeout=5):
                    raise TimeoutError("synthetic validation timeout")
                self.assertEqual(document.read(), self.pdf)

        with (
            patch.object(WordParser, "validate"),
            patch.object(PdfReader, "validate", side_effect=validate),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
        ):
            pending = asyncio.create_task(self.service.preview.prepare("validating.docx"))
            await asyncio.wait_for(entered.wait(), timeout=3)
            closing = asyncio.create_task(self.service.preview.aclose())
            try:
                await asyncio.sleep(0)
                self.assertFalse(closing.done())
                self.assertTrue(validated[0].exists())
            finally:
                release.set()
                await asyncio.wait_for(closing, timeout=3)
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual(self.storage.uploads, [])
        self.assertTrue(all(not path.exists() for path in validated))
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))

    async def test_preview_limits_new_jobs_but_allows_cached_documents(self) -> None:
        """转换名额已满时拒绝新文档任务，已缓存的预览不必排队等待。"""
        self.storage.objects.update(
            {"busy.docx": b"one", "next.docx": b"two", "cached.docx.preview.pdf": self.pdf}
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def convert(converter: WordToPdf) -> None:
            entered.set()
            await release.wait()
            Path(converter.output_pdf_path).write_bytes(self.pdf)

        with (
            patch.object(settings, "RESUME_PREVIEW_CONCURRENCY", 1),
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
        ):
            service = ResumePreviewService(self.storage)
            self.addAsyncCleanup(service.aclose)
            pending = asyncio.create_task(service.prepare("busy.docx"))
            await asyncio.wait_for(entered.wait(), timeout=3)
            try:
                with self.assertRaises(ResumePreviewBusy):
                    await service.prepare("next.docx")
                self.assertEqual(await service.prepare("cached.docx"), "cached.docx.preview.pdf")
            finally:
                release.set()
                await pending

    async def test_preview_shutdown_cancels_owned_jobs_and_releases_temporary_files(self) -> None:
        """应用退出时停止自己持有的转换任务，清理文件后拒绝新请求。"""
        self.storage.objects["closing.docx"] = b"synthetic Word"
        entered = asyncio.Event()

        async def convert(converter: WordToPdf) -> None:
            entered.set()
            await asyncio.Event().wait()

        with (
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
        ):
            pending = asyncio.create_task(self.service.preview.prepare("closing.docx"))
            await asyncio.wait_for(entered.wait(), timeout=3)
            await asyncio.wait_for(self.service.preview.aclose(), timeout=3)
            with self.assertRaises(asyncio.CancelledError):
                await pending
            with self.assertRaises(ResumePreviewBusy):
                await self.service.preview.prepare("closing.docx")
        self.assertNotIn("closing.docx.preview.pdf", self.storage.objects)
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))

    async def test_preview_total_timeout_cleans_files_without_publishing(self) -> None:
        """整体转换超时后没有可用预览副本，临时文件会在任务结束时释放。"""
        self.storage.objects["timeout.docx"] = b"synthetic Word"

        async def convert(converter: WordToPdf) -> None:
            await asyncio.Event().wait()

        with (
            patch.object(settings, "RESUME_PREVIEW_TIMEOUT", 0.05),
            patch.object(WordParser, "validate"),
            patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
        ):
            service = ResumePreviewService(self.storage)
            self.addAsyncCleanup(service.aclose)
            with self.assertRaisesRegex(DocumentTextError, "超时"):
                await asyncio.wait_for(service.prepare("timeout.docx"), timeout=3)
        self.assertNotIn("timeout.docx.preview.pdf", self.storage.objects)
        self.assertTrue(all(not path.exists() for path, _ in self.storage.downloads))
