"""
@Time : 2026/11/04 10:57
@Author : yuxin
@module : 保存和校验简历。
@description : 校验上传文件，在上传阶段将 Word 转为 PDF，并只将 PDF 保存到 OSS。
@highlights : 临时文件按操作清理；数据库提交失败时补偿删除 OSS 对象。
@problem : OSS 或 Word 转换工具未配置时上传不可用。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import aiofiles
import httpx
from asgiref.sync import sync_to_async
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from models.candidate.model import ResumeModel
from models.user.model import UserModel
from repositories.candidate.repository import ResumeRepo
from schemas.candidate.assessment_schema import AgentCandidateSchema
from schemas.candidate.candidate_schema import ResumeSchema
from services.resume.parse import ResumeParseService
from settings import settings
from utils.documents.formats_util import DOCUMENT_TYPES, FORMAT_HINT, DocumentTextError
from utils.documents.pdf_util import PdfReader
from utils.documents.word_util import WordParser
from utils.storage.oss_util import OssNotConfiguredError, OssStorageError, OssUtil

_CHUNK_BYTES = 64 * 1024

async def _file_operation(function, *args, **kwargs):
    """在线程中执行文档校验；取消请求时等待文件句柄释放。"""
    task = asyncio.create_task(sync_to_async(function)(*args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class UnsupportedResumeFormat(ValueError):
    """上传简历的扩展名、声明类型或文件头不符合接收规则。"""


class ResumeTooLarge(ValueError):
    """上传的简历超过系统配置的最大字节数。"""


class ResumeModelError(RuntimeError):
    """兼容旧评分流程的模型调用异常。"""

    partial: AgentCandidateSchema | None = None


class ResumeService:
    """在 Web 进程中保存 PDF 简历，并为旧调用方提供解析委托。"""

    def __init__(self, client: httpx.AsyncClient, storage: OssUtil | None = None) -> None:
        self._storage = storage
        self.parser = ResumeParseService(client, storage) if storage is not None else None

    def ensure_storage(self) -> OssUtil:
        """返回应用拥有的 OSS 工具；未配置时抛出明确异常。"""
        if self._storage is None:
            raise OssNotConfiguredError("OSS 尚未配置，请填写后端 .env 中的 OSS 参数并重启 API")
        return self._storage

    @staticmethod
    def _parser(suffix: str) -> type[WordParser] | type[PdfReader]:
        """按扩展名选择文档校验器。"""
        if suffix not in DOCUMENT_TYPES:
            raise DocumentTextError(FORMAT_HINT)
        return PdfReader if suffix == ".pdf" else WordParser

    async def save(
        self,
        filename: str | None,
        content_type: str | None,
        read: Callable[[int], Awaitable[bytes]],
        uploader: UserModel,
        session: AsyncSession,
    ) -> ResumeSchema:
        """校验并保存上传文件。"""
        async with self.upload_resume_transaction(
            filename, content_type, read, uploader, session
        ) as resume:
            return ResumeSchema.model_validate(resume)

    @asynccontextmanager
    async def upload_resume_transaction(
        self,
        filename: str | None,
        content_type: str | None,
        read: Callable[[int], Awaitable[bytes]],
        uploader: UserModel | None,
        session: AsyncSession,
    ) -> AsyncIterator[ResumeModel]:
        """将 Word/PDF 上传转换为仅含 PDF 的 OSS 对象，并登记简历记录。"""
        # 1. 校验格式
        storage = self.ensure_storage()
        suffix = Path(filename or "").suffix.lower()
        file_type = DOCUMENT_TYPES.get(suffix)
        if not file_type or content_type not in (
            file_type[0], None, "", "application/octet-stream"
        ):
            raise UnsupportedResumeFormat(FORMAT_HINT)
        # 2. 分块接收上传文件并写到临时目录
        chunk = await read(_CHUNK_BYTES)
        if not chunk.startswith(file_type[1]):
            raise UnsupportedResumeFormat(f"文件内容与扩展名不符，{FORMAT_HINT}")
        object_name = f"{uuid4()}.pdf"
        uploaded = False
        commit_started = False
        with TemporaryDirectory(prefix="hr-resume-upload-") as temporary:
            source_path = Path(temporary) / f"source{suffix}"
            size = 0
            async with aiofiles.open(source_path, "xb") as target:
                while chunk:
                    size += len(chunk)
                    if size > settings.RESUME_MAX_BYTES:
                        raise ResumeTooLarge("简历文件过大")
                    await target.write(chunk)
                    chunk = await read(_CHUNK_BYTES)
            try:
                # 3. 校验文件格式，如果是word就转换为临时pdf
                await _file_operation(self._parser(suffix).validate, source_path)
                if suffix == ".pdf":
                    pdf_path = source_path
                else:
                    async with WordParser.as_pdf(source_path, settings.DOCX_CONVERSION_TIMEOUT) as converted:
                        pdf_path = converted
                if pdf_path.stat().st_size > settings.RESUME_CONVERTED_PDF_MAX_BYTES:
                    raise ResumeTooLarge("PDF 文件过大")
                # 4. 将统一后的pdf上传到OSS
                uploaded = True
                await storage.upload_file(pdf_path, object_name, "application/pdf")
                # 5. 把简历信息写数据库
                async with session.begin():
                    resume = await ResumeRepo(session).create_resume(
                        object_name, uploader.id if uploader else None
                    )
                    resume.uploader = uploader
                    yield resume
                    commit_started = True
            except DocumentTextError as exc:
                raise UnsupportedResumeFormat(str(exc)) from exc
            except BaseException:
                # 6. 上传或数据库事务失败时，尝试删除已上传的oss对象
                if uploaded and not commit_started:
                    try:
                        await storage.delete(object_name)
                    except (OssStorageError, OSError):
                        logger.warning("未完成的 OSS 简历对象 {} 需人工核对清理", object_name)
                elif commit_started:
                    logger.warning("简历 {} 的数据库提交结果未确认，OSS 对象已保留待核对", object_name)
                raise