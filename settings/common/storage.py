"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义 OSS 文件存储凭据、对象前缀、连接容量和传输时限。
@highlights : 配置缺失时允许应用启动，是否可创建客户端由 oss_configured 判断。
@problem : 客户端及连接池由应用生命周期管理，本模块不读写 OSS 对象。
"""

from pydantic import BaseModel, Field, SecretStr


class OSSSettings(BaseModel):
    """OSS 存储参数、调用约束及配置完整性判断。"""

    OSS_REGION: str = Field("", description="OSS Bucket 所属地域，例如 cn-hangzhou")
    OSS_ENDPOINT: str = Field(
        "", description="OSS 地域访问端点，例如 https://oss-cn-hangzhou.aliyuncs.com"
    )
    OSS_BUCKET_NAME: str = Field(
        "", description="保存简历原件与 PDF 预览副本的私有 OSS Bucket 名称"
    )
    OSS_ACCESS_KEY_ID: str = Field(
        "", description="具备指定 Bucket 对象前缀读写、删除权限的 RAM AccessKey ID"
    )
    OSS_ACCESS_KEY_SECRET: SecretStr = Field(
        SecretStr(""), description="与 OSS AccessKey ID 对应的 AccessKey Secret"
    )
    OSS_OBJECT_PREFIX: str = Field(
        "resumes/", description="简历对象在 OSS Bucket 内使用的统一键前缀"
    )
    OSS_CONNECT_TIMEOUT: float = Field(
        5, gt=0, description="OSS 建立连接及等待空闲连接的超时，单位：秒"
    )
    OSS_READ_TIMEOUT: float = Field(30, gt=0, description="OSS 单次读取等待超时，单位：秒")
    OSS_MAX_CONNECTIONS: int = Field(
        8, ge=1, le=64, description="每个 API 进程复用的 OSS 客户端最大连接数"
    )
    OSS_MAX_ATTEMPTS: int = Field(2, ge=1, le=3, description="OSS 请求最大尝试次数，包含首次请求")
    OSS_OPERATION_TIMEOUT: float = Field(
        90, gt=0, description="单次 OSS 文件传输的总超时，包含重试与读取，单位：秒"
    )

    @property
    def oss_configured(self) -> bool:
        """判断 OSS 配置是否完整并决定是否创建客户端。"""
        return all(
            (
                self.OSS_REGION,
                self.OSS_ENDPOINT,
                self.OSS_BUCKET_NAME,
                self.OSS_ACCESS_KEY_ID,
                self.OSS_ACCESS_KEY_SECRET.get_secret_value(),
            )
        )
