"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析服务公共入口。
@description : 对外提供 PDF 内容提取、OCR 和结构化解析能力。
@highlights : 解析服务只接收统一 PDF，不负责上传、候选人保存或招聘状态变更。
@problem : 解析任务由独立 Kafka Worker 执行。
"""

from .errors import ResumeParseError, ResumeParseModelError
from .service import ResumeParseService

__all__ = [
    "ResumeParseError",
    "ResumeParseModelError",
    "ResumeParseService",
]
