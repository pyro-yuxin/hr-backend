"""
@Time : 2026/11/17 11:38
@Author : yuxin
@description : 初始化部门和管理员账号。
@highlights : 按配置补充初始数据，显式选项控制已有账号改密。
@problem : 无。
"""

import argparse
import asyncio
import sys

from loguru import logger

from models import AsyncSessionFactory, engine
from repositories.user.repository import DepartmentRepo, UserRepo
from settings import settings


async def init_department() -> None:
    """创建缺少的示例部门，保留已存在的组织记录。"""
    async with AsyncSessionFactory() as session:
        async with session.begin():
            department_dict_list = [
                {"name": "人事部", "description": "人事部门"},
                {"name": "技术部", "description": "负责产品和技术部"},
                {"name": "运营部", "description": "负责产品和用户运营"},
                {"name": "市场部", "description": "负责市场推广和品牌建设"},
                {"name": "财务部", "description": "负责财务管理和审计"},
                {"name": "法务部", "description": "负责法律事务和合规管理"},
                {"name": "行政部", "description": "负责行政管理和后勤保障"},
                {"name": "客服部", "description": "负责客户服务和投诉处理"},
            ]
            department_repo = DepartmentRepo(session)

            for department in department_dict_list:
                is_personnel = department["name"] == "人事部"
                if is_personnel and await department_repo.get_personnel():
                    continue
                existing = await department_repo.get_by_name(department["name"])
                if existing is None:
                    await department_repo.create_department(
                        {**department, "is_personnel": is_personnel}
                    )
                elif is_personnel:
                    existing.is_personnel = True

        logger.info("部门初始化完成")


async def init_user(*, rotate_existing: bool = False) -> None:
    """按配置创建初始账户，仅显式轮换时更新同邮箱同角色的口令，否则保留原口令。"""
    async with AsyncSessionFactory() as session:
        async with session.begin():
            department_repo = DepartmentRepo(session)
            user_repo = UserRepo(session)
            hr_department = await department_repo.get_personnel()
            # 初始管理员和可选 HR 均由部署方指定；轮换前校验账户角色，防止误改普通员工。
            for role, email, secret in (
                ("ADMIN", settings.HR_SEED_ADMIN_EMAIL, settings.HR_SEED_ADMIN_PASSWORD),
                ("HR", settings.HR_SEED_HR_EMAIL, settings.HR_SEED_HR_PASSWORD),
            ):
                password = secret.get_secret_value() if secret else None
                if role == "HR" and not email and not password:
                    continue
                if not email or not password or len(password) < 12:
                    raise ValueError(
                        f"请配置 HR_SEED_{role}_EMAIL 和至少 12 位的 HR_SEED_{role}_PASSWORD"
                    )
                existing = await user_repo.get_by_email(email)
                if existing:
                    if existing.is_superuser != (role == "ADMIN") or (
                        role == "HR" and not existing.is_hr
                    ):
                        raise ValueError(
                            f"HR_SEED_{role}_EMAIL 对应账户角色不符，请检查邮箱或联系管理员"
                        )
                    if rotate_existing:
                        existing.password = password
                    continue
                await user_repo.create_user(
                    {
                        "email": email,
                        "username": email.split("@")[0],
                        "password": password,
                        "realname": "初始管理员" if role == "ADMIN" else "初始 HR",
                        "is_superuser": role == "ADMIN",
                        "is_hr": role == "HR",
                        "department_id": hr_department.id,
                    }
                )
        logger.info("初始账户已就绪")


async def main(*, rotate_existing: bool = False) -> None:
    """初始化部门和账户，命令行参数决定是否轮换已有初始账户的口令。"""
    try:
        await init_department()
        await init_user(rotate_existing=rotate_existing)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description="初始化示例部门和部署指定的初始账户")
    parser.add_argument(
        "--rotate-existing",
        action="store_true",
        help="轮换配置邮箱中已存在且角色匹配的初始账户口令",
    )
    asyncio.run(main(rotate_existing=parser.parse_args().rotate_existing))
