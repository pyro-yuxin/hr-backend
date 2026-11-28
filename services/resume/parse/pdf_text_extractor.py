"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : PDF 文本提取。
@description : 从统一 PDF 中提取文本层，并标记需要 OCR 的扫描页。
@highlights : 按页保留页码和来源，文本页与扫描页可以混合处理。
@problem : 没有文本层的页面交给扫描页 OCR 服务处理。
"""

from pathlib import Path

import pymupdf

from schemas.resume.document_schema import ResumeDocumentText, ResumePageText


class PdfTextExtractor:
    """按页读取 PDF 文本层并生成待 OCR 页面清单。"""

    def extract(self, path: Path) -> ResumeDocumentText:
        """提取 PDF 的文本页，空文本页暂时留空等待 OCR。"""
        with pymupdf.open(path) as document:
            pages = [
                ResumePageText(
                    page_number=index,
                    text=text,
                    source="pdf_text",
                )
                for index, page in enumerate(document, start=1)
                if (text := page.get_text("text", sort=True).strip())
            ]
            page_count = document.page_count
        # pdf类型：文本页，混合文本扫描页，扫描页
        if len(pages) == page_count:
            source_type = "text"
        elif pages:
            source_type = "mixed"
        else:
            source_type = "scanned"

        return ResumeDocumentText(
            page_count=page_count,
            pages=pages,
            full_text="\n\n".join(page.text for page in pages),
            source_type=source_type,
        )
