"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义钉钉应用授权凭据。
@highlights : 保留 DINGTALK_APP_KEY 和 DINGTALK_APP_SECRET 的部署参数别名。
@problem : 两项凭据均须在部署配置中显式填写。
"""

from pydantic import BaseModel, Field


class DingTalkSettings(BaseModel):
    """钉钉应用授权使用的标识、密钥与环境参数别名。"""

    DINGTALK_CANCEL_TIMEOUT: int = Field(30, ge=1, description="单次取消日程的整体时限，单位秒")
    DINGTALK_TOKEN_TIMEOUT: int = Field(
        15, ge=1, description="绑定或刷新凭据的锁等待及操作时限，单位秒"
    )
    DINGTALK_CLIENT_ID: str = Field(
        ...,
        validation_alias="DINGTALK_APP_KEY",
        description="钉钉应用 AppKey，用于员工授权；.env 参数名为 DINGTALK_APP_KEY",
    )
    DINGTALK_CLIENT_SECRET: str = Field(
        ...,
        validation_alias="DINGTALK_APP_SECRET",
        description="钉钉应用 AppSecret，用于获取与刷新访问令牌；.env 参数名为 DINGTALK_APP_SECRET",
    )
