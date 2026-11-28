"""
@Time : 2026/11/03 16:59
@Author : yuxin
@description : 提供招聘简历上传、OCR 任务提交和解析结果查询接口。
@highlights : 按员工可见范围读取简历，解析任务使用进程现有的 OCR 客户端和缓存。
@problem : Word 转换依赖本机文档转换工具。
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_current_user, get_hr_or_super_user, reserve_recruiting_slot
from models.user.model import UserModel
from repositories.candidate.repository import ResumeRepo
from repositories.resume.parse import ResumeParseTaskRepo
from router.resume.upload_form import resume_upload_form
from schemas.candidate.candidate_schema import (
    ResumeParseSchema,
    ResumeSchema,
    ResumeUploadRespSchema,
)
from schemas.resume.parse_schema import ResumeParseTaskSchema
from services.resume.service import ResumeService, ResumeTooLarge, UnsupportedResumeFormat
from settings import settings
from utils.documents.formats_util import FORMAT_HINT
from utils.storage.oss_util import OssStorageError

router = APIRouter(prefix="/resume")


def _resume_service(request: Request) -> ResumeService:
    """取出本进程在启动时创建的简历服务。"""
    return request.app.state.resumes


@router.post(
    "/upload",
    summary="上传候选人简历",
    response_model=ResumeUploadRespSchema,
    dependencies=[Depends(reserve_recruiting_slot, scope="request")],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
)
async def resume_upload(
    request: Request,
    current_user: UserModel = Depends(get_hr_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
    service: ResumeService = Depends(_resume_service),
) -> dict[str, ResumeSchema]:
    """校验并上传简历；提交前失败时清理对象，提交结果不明时保留原件待核对。"""
    try:
        async with resume_upload_form(request, max_fields=0) as (file, _):
            resume = await service.save(
                file.filename, file.content_type, file.read, current_user, session
            )
    except UnsupportedResumeFormat as exc:
        raise HTTPException(400, str(exc)) from exc
    except ResumeTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    except OssStorageError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"resume": resume}


@router.post(
    "/parse",
    summary="OCR解析候选人简历",
    response_model=None,
    dependencies=[Depends(reserve_recruiting_slot, scope="request")],
)
async def parse_resume(
    resume_data: ResumeParseSchema,
    current_user: UserModel = Depends(get_hr_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
) -> dict[str, str]:
    """为可见简历创建 Kafka 解析任务，返回任务编号。"""
    async with session.begin():
        resume = await ResumeRepo(session).get_visible(
            current_user, resume_id=resume_data.resume_id
        )
        if resume is None:
            raise HTTPException(404, "简历不存在")
        if Path(resume.file_path).suffix.lower() != ".pdf":
            raise HTTPException(400, FORMAT_HINT)
        task_id = str(uuid4())
        deadline = (datetime.now(UTC) + timedelta(seconds=settings.RESUME_PARSE_TIMEOUT)).replace(
            tzinfo=None
        )
        await ResumeParseTaskRepo(session).create(task_id, resume.id, resume.file_path, deadline)
    return {"task_id": task_id}


@router.get("/parse/{task_id}", summary="获取解析任务状态", response_model=ResumeParseTaskSchema)
async def get_parse_resume_status(
    task_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> ResumeParseTaskSchema:
    """按编号返回解析状态与结果；任务所属简历不可见时返回 404。"""
    async with session.begin():
        task = await ResumeParseTaskRepo(session).get(task_id)
        if task is None or not await ResumeRepo(session).get_visible(
            current_user, resume_id=task.resume_id
        ):
            raise HTTPException(404, "解析任务不存在")
        return ResumeParseTaskSchema(
            task_id=task.id,
            resume_id=task.resume_id,
            status=task.status.value,
            deadline=task.deadline,
            attempt=task.attempt,
            error=task.error,
            result=task.result,
        )
