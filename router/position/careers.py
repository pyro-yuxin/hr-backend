"""
@Time : 2026/11/11 15:00
@Author : yuxin
@description : 向外部候选人提供单个开放职位的公开资料及免登录投递。
@highlights : 按职位链接投递，提交前复核开放状态，简历及投递同事务入库。
@problem : 招聘链接需要在候选人能访问的前端域名下打开。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import UUID4, AfterValidator, BaseModel, Field, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import recruiting_capacity
from repositories.candidate.repository import CandidateRepo
from repositories.organization.position import PositionRepo
from repositories.resume.parse import ResumeParseTaskRepo
from router.resume.upload_form import resume_upload_form
from services.resume.service import ResumeTooLarge, UnsupportedResumeFormat
from settings import settings
from utils.storage.oss_util import OssStorageError
from utils.validation.candidate_validation_util import (
    validate_candidate_email,
    validate_candidate_name,
)

router = APIRouter(prefix="/careers", tags=["公开招聘"])


class PublicPosition(BaseModel):
    """表示候选人可查看的公开招聘条件。"""

    title: str
    department: str
    description: str | None
    requirements: str | None
    min_salary: int | None
    max_salary: int | None
    education: str
    work_year: int
    deadline: datetime | None
    recruitment_count: int


class ApplicationFields(BaseModel):
    """定义候选人自行填写的投递字段及其校验规则。"""

    name: Annotated[str, AfterValidator(validate_candidate_name)]
    email: Annotated[str, AfterValidator(validate_candidate_email)]
    phone_number: str | None = Field(None, max_length=20)
    work_experience: str | None = Field(None, max_length=4000)


@router.get("/{position_id}", response_model=PublicPosition)
async def public_position(
    position_id: str, session: AsyncSession = Depends(get_session_instance)
) -> PublicPosition:
    """读取该链接的公开招聘信息；未开放、已截止及未知职位均返回 404。"""
    async with session.begin():
        row = await PositionRepo(session).get_public_position(position_id)
    if not row:
        raise HTTPException(404, "该职位暂未开放或已截止投递")
    return PublicPosition.model_validate(row)


async def _application_slot(request: Request) -> AsyncIterator[None]:
    """限制匿名简历上传的并发量，上传名额已满时要求稍后提交。"""
    async with recruiting_capacity(request):
        yield


@router.put(
    "/{position_id}/applications/{attempt}",
    dependencies=[Depends(_application_slot, scope="request")],
)
async def apply(
    position_id: str,
    attempt: UUID4,
    request: Request,
    session: AsyncSession = Depends(get_session_instance),
) -> dict[str, bool]:
    """按随机提交编号接收一份 Word/PDF 简历与本人资料；重试返回相同回执，不重复评分。"""
    application_id = f"public-{position_id}-{attempt}"
    candidates = CandidateRepo(session)
    positions = PositionRepo(session)
    async with session.begin():
        if await candidates.has_submission(application_id, position_id):
            return {"received": True}
        if not await positions.is_position_open(position_id):
            raise HTTPException(404, "该职位暂未开放或已截止投递")
    if not await request.app.state.cache.allow_public_application(
        request.client.host if request.client else "unknown"
    ):
        raise HTTPException(429, "提交过于频繁，请稍后再试")
    task_id = str(uuid4())
    deadline = (datetime.now(UTC) + timedelta(seconds=settings.RESUME_PARSE_TIMEOUT)).replace(
        tzinfo=None
    )
    try:
        async with resume_upload_form(request, max_fields=len(ApplicationFields.model_fields)) as (
            file,
            form,
        ):
            try:
                fields = ApplicationFields.model_validate(
                    {key: form.get(key) or None for key in ApplicationFields.model_fields}
                )
            except ValidationError as exc:
                raise HTTPException(422, str(exc.errors(include_input=False)[0]["msg"])) from exc
            async with request.app.state.resumes.upload_resume_transaction(
                file.filename, file.content_type, file.read, None, session
            ) as resume:
                # 上传可能持续数秒，持共享锁再检查一次，和 HR 关闭职位互斥。
                if not await positions.is_position_open(position_id, for_share=True):
                    raise HTTPException(409, "该职位已停止接受投递")
                await candidates.create_candidate(
                    {
                        **fields.model_dump(),
                        "id": application_id,
                        "position_id": position_id,
                        "resume_id": resume.id,
                        "creator_id": None,
                    }
                )
                await ResumeParseTaskRepo(session).create(
                    task_id, resume.id, resume.file_path, deadline
                )
    except UnsupportedResumeFormat as exc:
        raise HTTPException(400, str(exc)) from exc
    except ResumeTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    except OssStorageError as exc:
        raise HTTPException(503, str(exc)) from exc
    except IntegrityError:
        async with session.begin():
            if await candidates.has_submission(application_id, position_id):
                return {"received": True}
        raise
    return {"received": True}
