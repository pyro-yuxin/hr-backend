"""
@Time : 2026/11/06 11:00
@Author : yuxin
@description : 职位列表与招聘条件维护接口。
@highlights : 用人负责人提交需求及指定面试官，HR 确认发布维护，部门权限统一校验。
@problem : 无。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import (
    get_current_user,
    get_hiring_manager_or_super_user,
    get_hr_or_super_user,
)
from models.organization.position import RecruitmentStatusEnum
from models.user.model import UserModel
from repositories.organization.position import PositionRepo
from repositories.user.repository import UserRepo
from schemas.common.response_schema import ResponseSchema
from schemas.organization.position_schema import (
    PositionCreateSchema,
    PositionListRespSchema,
    PositionRespSchema,
    PositionSchema,
    PositionStaffingSchema,
    PositionStatusSchema,
    PositionUpdateSchema,
    RecruitmentMemberSchema,
)
from services.organization.positions import PositionService

router = APIRouter(prefix="/position", tags=["position"])


@router.post("/create", summary="创建职位", response_model=PositionRespSchema)
async def create_position(
    position_data: PositionCreateSchema,
    current_user: UserModel = Depends(get_hiring_manager_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """用人负责人提交本部门需求，HR 后续确认发布。"""
    return {"position": await PositionService.create(session, current_user, position_data)}


@router.get("/members", summary="选择部门面试官")
async def recruitment_members(
    department_id: str,
    query: str = Query("", max_length=100),
    page: int = Query(1, ge=1),
    size: int = Query(30, ge=1, le=100),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> dict:
    """按授权部门分页返回已绑定钉钉的可登录面试官的最小选择信息，不暴露邮箱或电话。"""
    if not (
        PositionService.can_manage(current_user, department_id)
        or PositionService.can_submit(current_user, department_id)
    ):
        from fastapi import HTTPException

        raise HTTPException(403, "无权查询该部门人员")
    async with session.begin():
        members, total = await UserRepo(session).list_interviewers(department_id, query, page, size)
        return {
            "members": [RecruitmentMemberSchema.model_validate(member) for member in members],
            "total": total,
        }


@router.get("/list", summary="获取职位列表", response_model=PositionListRespSchema)
async def list_position(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    position_id: str | None = None,
    department_id: str | None = Query(None, max_length=100),
    recruitment_status: RecruitmentStatusEnum | None = None,
    keyword: str = Query("", max_length=100),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """按当前用户部门范围分页返回职位。"""
    async with session.begin():
        position_repo = PositionRepo(session)
        positions, total = await position_repo.get_position_list(
            current_user,
            page,
            size,
            position_id,
            department_id=department_id,
            recruitment_status=recruitment_status,
            keyword=keyword,
        )

    return {
        "positions": [
            {
                **PositionSchema.model_validate(row).model_dump(),
                "recruitment_status": row.recruitment_status,
                "can_edit": PositionService.can_edit(current_user, row),
                "can_assign": PositionService.can_assign(current_user, row),
                "can_manage": PositionService.can_manage(current_user, row.department_id),
            }
            for row in positions
        ],
        "total": total,
    }


@router.put("/{position_id}", summary="修改职位", response_model=PositionRespSchema)
async def update_position(
    position_id: str,
    data: PositionUpdateSchema,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """修改职位资料或开放状态，所属部门和发布人保持不变。"""
    return {"position": await PositionService.update(session, current_user, position_id, data)}


@router.post(
    "/{position_id}/publish", summary="HR 确认发布招聘需求", response_model=PositionRespSchema
)
async def publish_position(
    position_id: str,
    current_user: UserModel = Depends(get_hr_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """发布已指定面试官的需求，开放候选人投递。"""
    return {"position": await PositionService.publish(session, current_user, position_id)}


@router.put(
    "/{position_id}/staffing", summary="用人负责人指定面试官", response_model=PositionRespSchema
)
async def assign_position_staffing(
    position_id: str,
    data: PositionStaffingSchema,
    current_user: UserModel = Depends(get_hiring_manager_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """调整后续默认面试官；管理员可明确补齐历史岗位的负责人。"""
    return {
        "position": await PositionService.assign_staffing(session, current_user, position_id, data)
    }


@router.patch(
    "/{position_id}/status", summary="切换职位招聘状态", response_model=PositionRespSchema
)
async def update_position_status(
    position_id: str,
    data: PositionStatusSchema,
    current_user: UserModel = Depends(get_hr_or_super_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """只开放或关闭职位，不覆盖招聘资料，也不要求先补全历史职位的其他字段。"""
    return {
        "position": await PositionService.update_status(
            session, current_user, position_id, data.is_open
        )
    }


@router.delete("/delete/{position_id}", summary="根据职位ID删除职位", response_model=ResponseSchema)
async def delete_position(
    position_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
):
    """删除无关联投递的职位。"""
    await PositionService.delete(session, current_user, position_id)
    return ResponseSchema()
