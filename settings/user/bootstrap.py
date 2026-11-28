"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义初始化脚本使用的管理员和 HR 账号配置。
@highlights : 初始账号凭据独立于运行期认证参数，密码使用 SecretStr 保存。
@problem : 账号创建及密码规则由初始化脚本执行，本模块不写数据库。
"""

from pydantic import BaseModel, Field, SecretStr


class BootstrapSettings(BaseModel):
    """初始管理员及可选 HR 账号的邮箱、密码配置。"""

    HR_SEED_ADMIN_EMAIL: str | None = Field(
        None, description="初始化脚本创建或重置的管理员登录邮箱"
    )
    HR_SEED_ADMIN_PASSWORD: SecretStr | None = Field(
        None,
        description="初始管理员密码，需与邮箱一起配置；初始化脚本要求至少十二位",
    )
    HR_SEED_HR_EMAIL: str | None = Field(
        None, description="可选的初始 HR 登录邮箱；不创建初始 HR 时与密码一起留空"
    )
    HR_SEED_HR_PASSWORD: SecretStr | None = Field(
        None,
        description="可选的初始 HR 密码，需与邮箱一起配置；初始化脚本要求至少十二位",
    )
