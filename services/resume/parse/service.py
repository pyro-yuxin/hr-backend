"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历 PDF 解析流程编排。
@description : 从 OSS 下载统一 PDF，提取文本、识别扫描页并生成结构化候选人信息。
@highlights : 文本页使用 PyMuPDF，缺少文本层的页面使用百炼 OCR，最后由独立 LLM 负责字段提取。
@problem : 解析结果需要人工确认后才能写入候选人业务资料。
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from agents.common.chat_models import create_chat_model
from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.resume.document_schema import ResumeDocumentText, ResumePageText
from settings import settings
from utils.storage.oss_util import OssUtil

from .field_extractor import FieldExtractor
from .pdf_text_extractor import PdfTextExtractor
from .scanned_page_ocr import ScannedPageOcr


class ResumeParseService:
    """执行统一 PDF 的文字提取、扫描页 OCR 和字段结构化。"""

    def __init__(self, client: httpx.AsyncClient, storage: OssUtil) -> None:
        self._storage = storage
        self._pdf_text_extractor = PdfTextExtractor()
        ocr_model = create_chat_model(
            settings.RESUME_OCR_MODEL,
            client,
            timeout=settings.RESUME_OCR_TIMEOUT,
            provider=settings.RESUME_OCR_MODEL_PROVIDER,
        )
        self._scanned_page_ocr = ScannedPageOcr(ocr_model)
        self._field_extractor = FieldExtractor(client)

    async def parse(self, file_path: str, task_id: str) -> AgentCandidateSchema:
        """下载并解析 OSS 中的 PDF，返回结构化候选人字段。"""
        with TemporaryDirectory(prefix="hr-resume-parse-") as temporary:
            path = Path(temporary) / Path(file_path).name
            await self._storage.download(path, file_path, max_bytes=settings.RESUME_MAX_BYTES)
            document = await asyncio.to_thread(self._pdf_text_extractor.extract, path)
            document = await self._extract_scanned_pages(path, document)
            return await self._field_extractor.extract(document.full_text)

    async def _extract_scanned_pages(
        self, path: Path, document: ResumeDocumentText
    ) -> ResumeDocumentText:
        """识别没有文本层的页面，并按页码重新组织统一文本。"""
        existing = {page.page_number: page for page in document.pages}
        for page_number in range(1, document.page_count + 1):
            if page_number in existing:
                continue
            text = await self._scanned_page_ocr.extract(path, page_number)
            existing[page_number] = ResumePageText(
                page_number=page_number,
                text=text,
                source="ocr",
            )
        pages = [existing[index] for index in range(1, document.page_count + 1)]
        return ResumeDocumentText(
            page_count=document.page_count,
            pages=pages,
            full_text="\n\n".join(page.text for page in pages),
            source_type=document.source_type,
        )
