"""
@Time : 2026/11/06 11:00
@Author : yuxin
@description : 提供部门目录查询及超级管理员的部门维护入口。
@highlights : 复用当前会话与统一权限依赖，组织关联规则由部门服务处理。
@problem : 无。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_session_instance
from dependencies.user.auth import get_organization_user, get_super_user
from schemas.common.response_schema import ResponseSchema
from schemas.organization.department_schema import DepartmentPageSchema, DepartmentWriteSchema
from schemas.user.user_schema import DepartmentSchema
from services.organization.departments import DepartmentService

router = APIRouter(prefix="/department", tags=["department"])


@router.get(
    "/list", response_model=DepartmentPageSchema, dependencies=[Depends(get_organization_user)]
)
async def list_departments(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    session: AsyncSession = Depends(get_session_instance),
):
    """分页读取部门资料。"""
    return await DepartmentService.list_departments(session, page, size)


@router.post("", response_model=DepartmentSchema, dependencies=[Depends(get_super_user)])
async def create_department(
    data: DepartmentWriteSchema, session: AsyncSession = Depends(get_session_instance)
):
    """创建名称唯一的新部门。"""
    return await DepartmentService.save(session, data)


@router.patch(
    "/{department_id}", response_model=DepartmentSchema, dependencies=[Depends(get_super_user)]
)
async def update_department(
    department_id: str,
    data: DepartmentWriteSchema,
    session: AsyncSession = Depends(get_session_instance),
):
    """更新部门名称和说明，不改动部门关联。"""
    return await DepartmentService.save(session, data, department_id)


@router.delete(
    "/{department_id}", response_model=ResponseSchema, dependencies=[Depends(get_super_user)]
)
async def delete_department(
    department_id: str, session: AsyncSession = Depends(get_session_instance)
):
    """删除未被任何业务记录使用的部门。"""
    await DepartmentService.delete(session, department_id)
    return ResponseSchema()
