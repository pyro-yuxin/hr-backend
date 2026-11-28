"""
@Time : 2026/11/11 21:48
@Author : yuxin
@description : 为内部录入和公开投递解析受限的简历上传表单。
@highlights : 解析前限制请求流，在暂存前检查文件分片，并在断连或取消时关闭临时文件。
@problem : 每份表单只接受一份简历。
"""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

from anyio import CancelScope
from fastapi import HTTPException, Request
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from settings import settings


class _UploadTooLarge(MultiPartException):
    """中止超限上传，并让表单解析器释放已经暂存的文件。"""


class _ResumeParser(MultiPartParser):
    """在 Starlette 暂存分片前限制简历字节数，并跟踪不完整表单的临时文件。"""

    upload: UploadFile | None = None
    file_bytes: int = 0
    finished: bool = False

    def on_headers_finished(self) -> None:
        """记录本次表单包含的文件，供异常退出时清理资源。"""
        super().on_headers_finished()
        if self._current_part.file is not None:
            self.upload = self._current_part.file

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        """在该文件分片进入临时文件写队列前检查上限，超限抛出 _UploadTooLarge。"""
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > settings.RESUME_MAX_BYTES:
                raise _UploadTooLarge("简历文件过大")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        """处理 multipart 表单结束边界并拒绝截断请求。"""
        self.finished = True


async def _bounded_body(request: Request) -> AsyncGenerator[bytes]:
    """计入实际接收的全部字节，给表单字段和边界留出 64 KiB，超限抛出 _UploadTooLarge。"""
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > settings.RESUME_MAX_BYTES + 65536:
            raise _UploadTooLarge("简历文件过大")
        yield chunk


@asynccontextmanager
async def resume_upload_form(
    request: Request, *, max_fields: int
) -> AsyncIterator[tuple[UploadFile, FormData]]:
    """从请求接收一份简历及至多 max_fields 个文本字段，提供文件和表单供调用方借用。

    请求体超限返回 413，类型不支持返回 415，表单损坏或文件缺失分别返回 400、422。
    离开上下文时释放暂存文件，包括解析中断尚未产生 FormData 的情况。
    """
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(415, "请上传 Word 或 PDF 简历")
    parser = _ResumeParser(
        request.headers,
        _bounded_body(request),
        max_files=1,
        max_fields=max_fields,
        max_part_size=20000,
    )
    try:
        try:
            form = await parser.parse()
        except _UploadTooLarge as exc:
            raise HTTPException(413, exc.message) from exc
        except (MultiPartException, ValueError) as exc:
            raise HTTPException(400, "简历表单格式不正确") from exc
        if not parser.finished:
            raise HTTPException(400, "简历表单不完整")
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "请选择简历文件")
        yield file, form
    finally:
        if parser.upload is not None and not parser.upload.file.closed:
            with CancelScope(shield=True):
                await parser.upload.close()
