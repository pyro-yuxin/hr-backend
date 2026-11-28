"""
@Time : 2026/11/06 16:00
@Author : yuxin
@description : 在校验员工权限后代理私有 OSS 简历文件。
@highlights : 仅代理 Word/PDF，按请求范围持有上游流，完成或断连后归还连接。
@problem : 返回响应头后的网络故障会中断下载，客户端可重新发起已鉴权请求。
"""

from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user
from models import AsyncSession
from models.user.model import UserModel
from repositories.candidate.repository import ResumeRepo
from settings import settings
from utils.documents.formats_util import DOCUMENT_TYPES
from utils.storage.oss_util import OssObject, OssObjectNotFoundError, OssStorageError

router = APIRouter(prefix="/media", tags=["简历文件"])


async def _authorized_name(
    file_path: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> str:
    """只接受数据库中当前用户可见的原件；预览副本名不能绕过原件授权。"""
    if any(char in file_path for char in "/\\:\0") or file_path in {".", ".."}:
        raise HTTPException(404, "简历不存在")
    extension = Path(file_path).suffix.lower()
    if extension not in DOCUMENT_TYPES:
        raise HTTPException(404, "简历不存在")
    async with session.begin():
        resume = await ResumeRepo(session).get_visible(current_user, file_path=file_path)
        if not resume:
            raise HTTPException(404, "简历不存在")
    return resume.file_path


async def _authorized_object(
    request: Request,
    file_path: str = Depends(_authorized_name),
) -> AsyncIterator[OssObject]:
    """获取通过权限校验的简历原件响应，并在响应结束时归还 OSS 连接。"""
    storage = request.app.state.oss
    if storage is None:
        raise HTTPException(503, "OSS 尚未配置，请填写后端 .env 中的 OSS 参数并重启 API")
    try:
        async with storage.open_read(file_path, max_bytes=settings.RESUME_MAX_BYTES) as obj:
            yield obj
    except OssObjectNotFoundError as exc:
        raise HTTPException(404, "简历文件不存在，请重新上传") from exc
    except OssStorageError as exc:
        raise HTTPException(503, str(exc)) from exc


async def _preview_object(
    request: Request,
    file_path: str = Depends(_authorized_name),
) -> AsyncIterator[OssObject]:
    """读取已统一保存为 PDF 的简历文件。"""
    storage = request.app.state.oss
    if storage is None:
        raise HTTPException(503, "OSS 尚未配置，请填写后端 .env 中的 OSS 参数并重启 API")
    try:
        async with storage.open_read(
            file_path, max_bytes=settings.RESUME_CONVERTED_PDF_MAX_BYTES
        ) as obj:
            yield obj
    except OssObjectNotFoundError as exc:
        raise HTTPException(404, "简历文件不存在，请重新上传") from exc
    except OssStorageError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/{file_path}/preview", summary="预览 PDF 简历")
async def preview_media_file(
    file_path: str,
    obj: OssObject = Depends(_preview_object, scope="request"),
) -> StreamingResponse:
    """统一流式返回 PDF，身份、可见范围及原件均由依赖检查。"""
    filename = f"{Path(file_path).stem}.pdf"
    return StreamingResponse(
        obj.chunks(),
        media_type="application/pdf",
        headers={
            "Content-Length": str(obj.size),
            "Content-Disposition": f"inline; filename*=utf-8''{quote(filename, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{file_path}")
async def get_media_file(
    file_path: str, obj: OssObject = Depends(_authorized_object, scope="request")
) -> StreamingResponse:
    """流式返回有权限的原件；内容类型由支持的扩展名决定，不信任对象元数据。"""
    extension = Path(file_path).suffix.lower()
    disposition = "attachment" if extension in {".doc", ".docx"} else "inline"
    return StreamingResponse(
        obj.chunks(),
        media_type=DOCUMENT_TYPES[extension][0],
        headers={
            "Content-Length": str(obj.size),
            "Content-Disposition": f"{disposition}; filename*=utf-8''{quote(file_path, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
