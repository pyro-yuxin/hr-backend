"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析领域数据结构。
@description : 描述 PDF 页面内容和 Kafka 解析任务消息。
@highlights : 页面文字和扫描页 OCR 结果统一为文本后再交给字段提取模型。
@problem : Kafka 消息只保存对象标识，不携带简历正文或图片。
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ResumePageText(BaseModel):
    """表示一页 PDF 的文字内容及来源。"""

    page_number: int = Field(ge=1)
    text: str
    source: Literal["pdf_text", "ocr"]


class ResumeDocumentText(BaseModel):
    """表示完成文字提取后的整份简历内容。"""

    page_count: int = Field(ge=1)
    pages: list[ResumePageText]
    full_text: str
    source_type: Literal["text", "scanned", "mixed"]


class ResumeParseMessage(BaseModel):
    """表示 Kafka 中的简历解析任务消息。"""

    task_id: str
    resume_id: str
    file_path: str
    requested_at: datetime
    attempt: int = 0
