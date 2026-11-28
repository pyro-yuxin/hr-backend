"""
@Time : 2026/11/04 10:33
@Author : yuxin
@module : 验证页面渲染、Word 临时转换和 OCR 字段校验。
@description : 验证页面渲染、Word 临时转换和 OCR 字段校验。
@highlights : 使用生成的 PDF 与模拟模型响应，不依赖真实简历或外部服务。
@problem : 无
"""

import asyncio
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pymupdf

from tests import load_test_settings
from utils.documents.formats_util import DocumentTextError
from utils.documents.pdf_util import PdfReader
from utils.documents.word_util import WordParser

load_test_settings()
from services.resume.extraction import ResumeFormatError, _parse_result

from services.resume.service import ResumeService
from settings import settings
from utils.documents.word2pdf_util import WordToPdf, WordToPdfError


class DocumentParsingTests(unittest.IsolatedAsyncioTestCase):
    """覆盖完整 PDF 文字层、混合页与服务商返回的文本 JSON。"""

    def test_pdf_uses_all_pages_or_falls_back(self) -> None:
        """只接受各页都可读的文字层，不能用第一页的文字冒充整份简历。"""
        path = Path(__file__).with_name(f"{uuid4()}.pdf")
        self.addCleanup(path.unlink, missing_ok=True)
        with pymupdf.open() as pdf:
            for text in (
                "Python developer with SQL experience",
                "Worked on testing and maintaining APIs",
            ):
                pdf.new_page().insert_text((40, 50), text)
            path.write_bytes(pdf.tobytes())
            self.assertIn("maintaining APIs", PdfReader.read_text(path))
            scanned = pdf.new_page()
            scanned.insert_text((40, 50), "Resume header with enough selectable characters")
            # 一页既有标题文字又有大幅扫描图，必须保留整页的识别机会。
            scanned.insert_image(
                pymupdf.Rect(20, 100, 570, 820),
                stream=b"P6\n1 1\n255\n\x00\x00\x00",
                keep_proportion=False,
            )
            path.write_bytes(pdf.tobytes())
            self.assertIsNone(PdfReader.read_text(path))
            path.write_bytes(
                pdf.tobytes(
                    encryption=pymupdf.PDF_ENCRYPT_AES_128, owner_pw="owner", user_pw="open"
                )
            )
            with self.assertRaisesRegex(DocumentTextError, "加密"):
                PdfReader.read_text(path)

    def test_docx_skips_unused_header_and_rejects_unsafe_xml(self) -> None:
        """只读当前文档引用的页眉；不能解析带 DTD 的外部上传文件。"""
        path = Path(__file__).with_name(f"{uuid4()}.docx")
        self.addCleanup(path.unlink, missing_ok=True)
        ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        with ZipFile(path, "w") as doc:
            doc.writestr(
                "word/document.xml",
                f'<w:document xmlns:w="{ns}" xmlns:r="{relns}"><w:p><w:t>Python SQL developer</w:t></w:p><w:headerReference r:id="h1"/></w:document>',
            )
            doc.writestr(
                "word/_rels/document.xml.rels",
                '<Relationships><Relationship Id="h1" Target="header1.xml"/></Relationships>',
            )
            for index, email in ((1, "active@example.org"), (2, "obsolete@example.org")):
                doc.writestr(
                    f"word/header{index}.xml",
                    f'<w:hdr xmlns:w="{ns}"><w:p><w:t>{email}</w:t></w:p></w:hdr>',
                )
        text = WordParser.read_docx_text(path)
        self.assertIn("active@example.org", text)
        self.assertNotIn("obsolete@example.org", text)
        with ZipFile(path, "w") as doc:
            doc.writestr("word/document.xml", '<!DOCTYPE r [<!ENTITY x "bad">]><r>&x;</r>')
        with self.assertRaisesRegex(DocumentTextError, "DOCX"):
            WordParser.read_docx_text(path)

    async def test_doc_pages_available_only_during_parse(self) -> None:
        """旧 DOC 转换后交给 PDF 渲染，退出时仅保留原件。"""
        source = Path(__file__).with_name(f"{uuid4()}.doc")
        self.addCleanup(source.unlink, missing_ok=True)
        source.write_bytes(b"synthetic input for converter")

        async def convert(converter: WordToPdf) -> None:
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((40, 50), "Python developer with SQL experience")
                pdf.save(converter.output_pdf_path)

        with (
            patch.object(WordParser, "validate") as validate,
            patch.object(WordToPdf, "convert", convert),
        ):
            async with WordParser.as_pdf(source, docx_timeout=30) as path:
                with PdfReader.render_ocr_image(path) as preview:
                    self.assertTrue(preview.read(2) == b"\xff\xd8")
        validate.assert_called_once_with(source)
        self.assertFalse(path.exists())
        self.assertTrue(source.is_file())

    async def test_doc_and_docx_use_the_same_configured_conversion_timeout(self) -> None:
        """旧 DOC 与 DOCX 都必须使用调用方设定的超时，不回退到转换器的长默认值。"""
        for suffix in (".doc", ".docx"):
            with self.subTest(suffix=suffix):
                source = Path(__file__).with_name(f"{uuid4()}{suffix}")
                self.addCleanup(source.unlink, missing_ok=True)
                source.write_bytes(b"synthetic input for converter")

                async def convert(converter: WordToPdf) -> None:
                    self.assertEqual(converter.timeout_seconds, 7)
                    Path(converter.output_pdf_path).write_bytes(b"%PDF-synthetic")

                with (
                    patch.object(WordParser, "validate"),
                    patch.object(WordToPdf, "convert", autospec=True, side_effect=convert),
                ):
                    async with WordParser.as_pdf(source, docx_timeout=7) as converted:
                        self.assertEqual(converted.read_bytes(), b"%PDF-synthetic")
                self.assertFalse(converted.exists())
                with (
                    patch("utils.documents.word_util.WordToPdf") as disabled,
                    self.assertRaisesRegex(DocumentTextError, "转换已关闭"),
                ):
                    async with WordParser.as_pdf(source, docx_timeout=0):
                        self.fail("禁用转换后不得启动任何 Word 转换器")
                disabled.assert_not_called()

    def test_partial_contacts_do_not_guess_ambiguous_values(self) -> None:
        """无法区分多个联系方式时仍留空；能够匹配的联系方式保留给人工确认。"""
        self.assertIsNone(ResumeService._local_contacts("联络人 a@example.org 和 b@example.org"))
        self.assertEqual(
            ResumeService._local_contacts("姓名：王小测\n13800001111").phone_number, "13800001111"
        )
        self.assertEqual(
            ResumeService._local_contacts("邮箱：a..b@example.org").email, "a..b@example.org"
        )
        partial = ResumeService._local_contacts("姓名：王小测\n邮箱：a..b@example.org")
        self.assertEqual(partial.name, "王小测")
        self.assertEqual(partial.email, "a..b@example.org")

    def test_blank_pages_are_rejected_before_model_call(self) -> None:
        """整份简历没有可见内容时，在渲染阶段提示重新上传。"""
        path = Path(__file__).with_name(f"{uuid4()}.pdf")
        self.addCleanup(path.unlink, missing_ok=True)
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.save(path)
        with self.assertRaisesRegex(DocumentTextError, "页面为空"):
            PdfReader.render_ocr_image(path)

    async def test_scanned_docx_uses_a_temporary_pdf_only_for_ocr(self) -> None:
        """扫描 DOCX 使用临时 PDF 做 OCR，转换失败或成功时都保留原件并清理临时文件。"""
        source = Path(__file__).with_name(f"{uuid4()}.docx")
        self.addCleanup(source.unlink, missing_ok=True)
        with ZipFile(source, "w") as doc:
            doc.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>',
            )
            doc.writestr("word/media/image1.png", b"test")
        original = source.read_bytes()
        converted = []

        async def convert(converter: WordToPdf):
            self.assertEqual(Path(converter.word_path), source)
            pdf = Path(converter.output_pdf_path)
            converted.append(pdf)
            pdf.write_bytes(b"%PDF-test")

        with patch.object(WordParser, "validate"):
            with patch.object(WordToPdf, "convert", convert):
                async with WordParser.as_pdf(source, docx_timeout=10) as path:
                    self.assertEqual(path.read_bytes(), b"%PDF-test")
            self.assertFalse(converted[0].exists())

            async def fail_conversion(converter):
                converted.append(Path(converter.output_pdf_path))
                raise WordToPdfError("conversion failed")

            with (
                patch.object(WordToPdf, "convert", fail_conversion),
                self.assertRaisesRegex(DocumentTextError, "另存为 PDF"),
            ):
                async with WordParser.as_pdf(source, docx_timeout=10):
                    self.fail("转换失败不应返回路径")
            self.assertFalse(converted[-1].exists())
            with (
                patch("utils.documents.word_util.WordToPdf") as disabled,
                self.assertRaisesRegex(DocumentTextError, "转换已关闭"),
            ):
                async with WordParser.as_pdf(source, docx_timeout=0):
                    self.fail("禁用转换不应返回路径")
            disabled.assert_not_called()
        self.assertEqual(source.read_bytes(), original)

    async def _check_abandoned_conversion(self, *, cancel: bool) -> None:
        """模拟转换器独占源文件；请求结束后原件应可删除，迟到输出应被丢弃。"""
        original_directory = TemporaryDirectory(prefix="word-original-test-")
        self.addCleanup(original_directory.cleanup)
        source = Path(original_directory.name) / "resume.docx"
        source.write_bytes(b"synthetic Word content")
        output = source.with_suffix(".pdf")
        entered, release = Event(), Event()
        copied = []

        def convert(staged_source: Path, staged_pdf: Path) -> None:
            copied.append(staged_source)
            with staged_source.open("rb") as document:
                self.assertEqual(document.read(), b"synthetic Word content")
                entered.set()
                if not release.wait(timeout=5):
                    raise AssertionError("测试未释放转换线程")
                staged_pdf.write_bytes(b"%PDF-synthetic")

        converter = WordToPdf(str(source))
        converter.timeout_seconds = 1 if cancel else 0.1
        task = asyncio.create_task(converter._export_pdf(source, output, convert))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            if cancel:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError if cancel else WordToPdfError):
                await task
            self.assertNotEqual(copied[0], source)
            # Windows 下转换器仍独占副本，此时删除原件目录必须成功。
            original_directory.cleanup()
            self.assertFalse(source.exists())
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        for _ in range(100):
            if not copied[0].parent.exists():
                break
            await asyncio.sleep(0.01)
        self.assertFalse(copied[0].parent.exists(), "后台转换结束后应清理副本目录")
        self.assertFalse(output.exists(), "超时或取消后不得发布迟到 PDF")

    async def test_word_timeout_releases_original_and_discards_late_pdf(self) -> None:
        """转换超时不会因原件占用导致 PermissionError，也不会留下迟到 PDF。"""
        await self._check_abandoned_conversion(cancel=False)

    async def test_word_cancellation_releases_original_and_discards_late_pdf(self) -> None:
        """转换取消后调用方可立即清理原件，后台线程退出时清理自身副本。"""
        await self._check_abandoned_conversion(cancel=True)

    async def test_queued_word_cancellation_still_cleans_staged_source(self) -> None:
        """作业尚在线程池排队时取消，不启动转换器且最终释放已创建的副本目录。"""
        with TemporaryDirectory(prefix="word-queued-test-") as directory:
            source = Path(directory) / "resume.docx"
            source.write_bytes(b"synthetic Word")
            converter = WordToPdf(str(source))
            workspace = await converter._stage_source(source)
            loop = asyncio.get_running_loop()
            submit = loop.run_in_executor
            release = Event()
            convert = Mock()
            with ThreadPoolExecutor(max_workers=1) as executor:
                blocker = executor.submit(release.wait, 5)
                with (
                    patch.object(converter, "_stage_source", AsyncMock(return_value=workspace)),
                    patch.object(
                        loop,
                        "run_in_executor",
                        side_effect=lambda _, operation: submit(executor, operation),
                    ),
                ):
                    task = asyncio.create_task(
                        converter._export_pdf(source, source.with_suffix(".pdf"), convert)
                    )
                    try:
                        await asyncio.sleep(0)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        source.unlink()
                    finally:
                        release.set()
                        await asyncio.gather(task, return_exceptions=True)
                await asyncio.wrap_future(blocker)
            convert.assert_not_called()
            self.assertFalse(Path(workspace.name).exists())

    async def test_cancelled_source_copy_waits_for_original_file_handle(self) -> None:
        """复制阶段取消先等读句柄关闭，再删除副本并传递取消。"""
        with TemporaryDirectory(prefix="word-copy-test-") as directory:
            source = Path(directory) / "resume.docx"
            source.write_bytes(b"synthetic Word")
            entered, release = Event(), Event()
            staged = []

            def copy_file(original: Path, copied: Path) -> None:
                staged.append(copied)
                with original.open("rb") as document:
                    entered.set()
                    if not release.wait(timeout=5):
                        raise AssertionError("测试未释放复制线程")
                    copied.write_bytes(document.read())

            with patch("utils.documents.word2pdf_util.shutil.copyfile", copy_file):
                task = asyncio.create_task(WordToPdf._stage_source(source))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    task.cancel()
                    await asyncio.sleep(0.01)
                    self.assertFalse(task.done(), "取消不能让调用方过早清理仍被读取的原件")
                finally:
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            source.unlink()
            self.assertFalse(staged[0].parent.exists())

    def test_valid_json_fields_and_invalid_responses(self) -> None:
        """读取模型返回的 JSON 围栏和列表字段，无有效字段时提示格式错误。"""
        result = _parse_result(
            '```json\n{"name":"测试","skills":["Python","SQL"],"gender":null}\n```'
        )
        self.assertEqual(result.skills, "Python\nSQL")
        self.assertEqual(result.name, "测试")
        result = _parse_result('{"phone_number":13800001111,"gender":"未说明"}')
        self.assertEqual(result.phone_number, "13800001111")
        self.assertEqual(result.gender.value, "未知")
        for bad in ('{"gender":"未知"}', "not json", "{}"):
            with self.subTest(response=bad), self.assertRaises(ResumeFormatError):
                _parse_result(bad)

    async def test_ocr_binds_model_and_rejects_incomplete_responses(self) -> None:
        """模型名称在创建时绑定；共用 HTTP 客户端，空响应或截断结果不能作为有效简历。"""
        responses = [
            [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": '{"name":"测试"}'},
                    "finish_reason": "stop",
                }
            ],
            [],
            [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": '{"name":"测试"}'},
                    "finish_reason": "length",
                }
            ],
        ]

        def dispatch(request: httpx.Request) -> httpx.Response:
            data = json.loads(request.content)
            self.assertEqual(data["model"], "configured-ocr")
            image, prompt = data["messages"][0]["content"]
            self.assertTrue(image["image_url"]["url"].startswith("data:image/jpeg;base64,"))
            self.assertIn("phone_number", prompt["text"])
            return httpx.Response(
                200,
                json={
                    "id": "test",
                    "object": "chat.completion",
                    "created": 0,
                    "model": data["model"],
                    "choices": responses.pop(0),
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
            with patch.object(settings, "RESUME_OCR_MODEL", "configured-ocr"):
                extractor = ResumeService(client)._ocr
            self.assertEqual((await extractor.extract(b"synthetic image")).name, "测试")
            for _ in range(2):
                with self.assertRaises(ResumeFormatError):
                    await extractor.extract(b"synthetic image")
            self.assertFalse(client.is_closed)
        self.assertFalse(responses)
