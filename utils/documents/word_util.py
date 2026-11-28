"""
@Time        : 2026/11/4 14:16
@Author      : yuxin
@description : 校验 Word 简历并提取 DOCX 正文、表格和使用中的页眉页脚。
@highlights  : 校验原件，按需转换为临时 PDF，保留 DOCX 取字供失败时回填联系方式。
@problem     : 需要转换时依赖本机 Microsoft Word 或 LibreOffice。
"""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from struct import error as StructError
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

import olefile
from asgiref.sync import sync_to_async
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from utils.documents.formats_util import (
    FORMAT_HINT,
    MAX_TEXT_CHARS,
    DocumentTextError,
    has_readable_text,
)
from utils.documents.word2pdf_util import WordToPdf, WordToPdfError

_WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
_MAX_XML_BYTES = 8 * 1024 * 1024
_DOCX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_DOCX_ERRORS = (
    BadZipFile,
    KeyError,
    ParseError,
    DefusedXmlException,
    RuntimeError,
    ValueError,
    ZlibError,
    EOFError,
)
_DOCX_INVALID = "无法读取 DOCX，请确认文件未加密，或在 Word 中另存为 DOCX 或 PDF。"
_DOCUMENT_TAGS = {f"{{{ns}}}document" for ns in _WORD_NAMESPACES}


def _read_xml(archive: ZipFile, name: str, remaining: int) -> tuple[Element, int]:
    """读取一个 XML 部件并扣除共享预算，拒绝超限部件以及含 DTD 的 XML。"""
    part = archive.getinfo(name)
    if part.file_size > remaining:
        raise DocumentTextError("Word 文档正文过大，请精简简历后重试。")
    return ElementTree.fromstring(archive.read(part), forbid_dtd=True), remaining - part.file_size


def _word_part_text(root: Element) -> str:
    """按文档顺序读取段落与表格，保留换行、制表符并跳过已删除的修订。"""
    parts: list[str] = []

    def visit(node: Element) -> None:
        namespace, _, tag = node.tag.rpartition("}")
        is_word = namespace.lstrip("{") in _WORD_NAMESPACES
        if is_word:
            if tag in ("del", "moveFrom"):
                return
            if tag == "t":
                parts.append(node.text or "")
            elif tag in ("br", "cr", "tab"):
                parts.append("\t" if tag == "tab" else "\n")
        for child in node:
            visit(child)
        if is_word and tag == "p":
            parts.append("\n")

    visit(root)
    return "".join(parts).strip()


class WordParser:
    """校验 Word 原件并在解析任务内提供用于渲染的临时 PDF。"""

    @staticmethod
    def validate(path: Path) -> None:
        """校验 DOC 的 Word 数据流或 DOCX 的主文档类型；格式不符时抛出 DocumentTextError。"""
        if path.suffix.lower() == ".doc":
            try:
                with olefile.OleFileIO(path) as file:
                    if (
                        file.get_type("WordDocument") != olefile.STGTY_STREAM
                        or file.get_size("WordDocument") < 32
                    ):
                        raise DocumentTextError("文件不是有效的 Word DOC 文档。")
            except (OSError, ValueError, IndexError, StructError) as exc:
                raise DocumentTextError("无法读取 DOC，请在 Word 中另存为 DOCX 或 PDF。") from exc
            return
        if path.suffix.lower() != ".docx":
            raise DocumentTextError(FORMAT_HINT)
        try:
            with ZipFile(path) as archive:
                manifest, remaining = _read_xml(archive, "[Content_Types].xml", _MAX_XML_BYTES)
                if not any(
                    part.tag
                    == "{http://schemas.openxmlformats.org/package/2006/content-types}Override"
                    and part.get("PartName") == "/word/document.xml"
                    and part.get("ContentType") == _DOCX_MAIN_TYPE
                    for part in manifest
                ):
                    raise DocumentTextError("文件不是有效的 Word DOCX 文档。")
                root, _ = _read_xml(archive, "word/document.xml", remaining)
                if root.tag not in _DOCUMENT_TAGS:
                    raise DocumentTextError(_DOCX_INVALID)
        except DocumentTextError:
            raise
        except _DOCX_ERRORS as exc:
            raise DocumentTextError(_DOCX_INVALID) from exc

    @staticmethod
    def read_docx_text(path: Path) -> str | None:
        """读取 DOCX 中的文字，扫描或图文混排需识别图像时返回 None。"""
        try:
            with ZipFile(path) as archive:
                root, remaining = _read_xml(archive, "word/document.xml", _MAX_XML_BYTES)
                if root.tag not in _DOCUMENT_TAGS:
                    raise DocumentTextError(_DOCX_INVALID)
                # 大幅图片可能承载扫描履历，即使页眉可读也不能跳过主体。
                for node in root.iter():
                    if node.tag.endswith("/wordprocessingDrawing}extent"):
                        width, height = node.get("cx", ""), node.get("cy", "")
                        if (
                            width.isdecimal()
                            and height.isdecimal()
                            and min(int(width), int(height)) >= 3_000_000
                        ):
                            return None
                body = _word_part_text(root)
                if not has_readable_text(body) and any(
                    i.filename.startswith("word/media/") for i in archive.infolist()
                ):
                    return None
                # 模板可能包含弃用的页眉，只取正文实际引用且属于文档内部的部件。
                refs = {
                    v
                    for n in root.iter()
                    if n.tag.endswith(("}headerReference", "}footerReference"))
                    for k, v in n.attrib.items()
                    if k.endswith("}id")
                }
                parts = [body]
                if refs:
                    rels, remaining = _read_xml(archive, "word/_rels/document.xml.rels", remaining)
                    for rel in rels:
                        if rel.get("Id") not in refs or rel.get("TargetMode") == "External":
                            continue
                        name = rel.get("Target", "").removeprefix("/word/")
                        if re.fullmatch(r"(?:header|footer)[\w-]*\.xml", name):
                            node, remaining = _read_xml(archive, f"word/{name}", remaining)
                            parts.append(_word_part_text(node))
                text = "\n".join(parts).strip()
                if len(text) > MAX_TEXT_CHARS:
                    raise DocumentTextError("简历正文过长，请精简简历后重试。")
                if not any(c.isalnum() for c in text):
                    raise DocumentTextError("Word 文档中没有可读取的正文，请检查文件后重新上传。")
                return text
        except DocumentTextError:
            raise
        except _DOCX_ERRORS as exc:
            raise DocumentTextError(_DOCX_INVALID) from exc

    @staticmethod
    @asynccontextmanager
    async def as_pdf(path: Path, docx_timeout: int) -> AsyncIterator[Path]:
        """按任务转换 Word，供调用者渲染成页面；退出或取消时清理临时 PDF。"""
        if not docx_timeout:
            raise DocumentTextError("Word 页面转换已关闭，请另存为 PDF 后上传。")
        validation = asyncio.create_task(sync_to_async(WordParser.validate)(path))
        try:
            await asyncio.shield(validation)
        except asyncio.CancelledError:
            # 校验也在线程中打开原件；取消请求后先等它释放句柄，调用方才能删除下载目录。
            try:
                await validation
            except Exception:
                pass  # 已取消的请求不再报告校验结果。
            raise
        with NamedTemporaryFile(suffix=".pdf", delete_on_close=False) as temporary:
            temporary.close()  # Windows 上先释放句柄，转换器才能替换目标文件。
            try:
                await WordToPdf(
                    str(path),
                    output_pdf_path=temporary.name,
                    timeout_seconds=docx_timeout,
                ).convert()
            except (WordToPdfError, OSError, NotImplementedError) as exc:
                raise DocumentTextError("Word 文档未能转换，请另存为 PDF 后上传。") from exc
            yield Path(temporary.name)
