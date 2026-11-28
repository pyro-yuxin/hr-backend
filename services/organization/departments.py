"""
@Time : 2026/11/06 11:00
@Author : yuxin
@module : 部门相关接口实现。
@description : 部门相关接口实现。
@highlights : 修改及删除持有部门行锁，数据库外键兜底防止并发引用被删除。
@problem : 部门写操作由路由限制为超级管理员，部门目录另按组织查看权限授权。
"""

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.user.model import DepartmentModel
from repositories.user.repository import DepartmentRepo
from schemas.organization.department_schema import DepartmentWriteSchema


class DepartmentService:
    """在调用方提供的会话内管理部门；事务由各操作独立持有。"""

    @staticmethod
    async def list_departments(
        session: AsyncSession,
        page: int,
        size: int,
    ) -> dict[str, list[DepartmentModel] | int]:
        """读取一页部门及总数，按名称和 ID 稳定排序。"""
        async with session.begin():
            rows, total = await DepartmentRepo(session).list_page(page, size)
            return {"departments": rows, "total": total}

    @staticmethod
    async def save(
        session: AsyncSession,
        data: DepartmentWriteSchema,
        department_id: str | None = None,
    ) -> DepartmentModel:
        """新建或修改部门；不存在返回 404，重名返回 409。"""
        try:
            async with session.begin():
                if department_id is None:
                    department = await DepartmentRepo(session).create_department(data.model_dump())
                else:
                    department = await DepartmentRepo(session).get_by_id(
                        department_id, for_update=True
                    )
                    if not department:
                        raise HTTPException(404, "部门不存在")
                    department.name = data.name
                    department.description = data.description
            return department
        except IntegrityError as exc:
            raise HTTPException(409, "部门名称已存在，请使用其他名称") from exc

    @staticmethod
    async def delete(session: AsyncSession, department_id: str) -> None:
        """删除没有员工、职位或 HR 管辖关联的部门。"""
        try:
            async with session.begin():
                repo = DepartmentRepo(session)
                department = await repo.get_by_id(department_id, for_update=True)
                if not department:
                    raise HTTPException(404, "部门不存在")
                if await repo.has_references(department_id):
                    raise HTTPException(
                        409, "该部门仍有关联的员工、职位或 HR 管辖配置，请先调整关联"
                    )
                await repo.delete(department_id)
        except IntegrityError as exc:
            raise HTTPException(409, "部门已被其他记录关联，请刷新后重试") from exc
