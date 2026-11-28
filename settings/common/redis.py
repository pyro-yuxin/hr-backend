"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义 Redis 连接、认证、连接池及超时配置。
@highlights : 保留端口、数据库编号、连接池容量与超时的既有约束。
@problem : 连接池由应用或 Worker 管理，本模块不创建客户端。
"""

from pydantic import BaseModel, Field, SecretStr


class RedisSettings(BaseModel):
    """Redis 客户端使用的连接参数与资源上限。"""

    # 本机开发通过 redis-local 的宿主机映射端口连接。
    REDIS_HOST: str = Field(
        "127.0.0.1", description="Redis 主机名或 IP 地址；容器部署时填写进程可访问的服务地址"
    )
    REDIS_PORT: int = Field(
        6379, ge=1, le=65535, description="Redis 连接端口；宿主机连接容器时使用映射端口"
    )
    REDIS_DB: int = Field(0, ge=0, description="Redis 逻辑数据库编号，API 与邮件进程应使用一致配置")
    REDIS_USERNAME: str | None = Field(None, description="Redis ACL 用户名，使用默认用户时可留空")
    REDIS_PASSWORD: SecretStr | None = Field(
        None, description="Redis 认证密码，未启用密码认证时可留空"
    )
    REDIS_POOL_SIZE: int = Field(
        32, ge=1, description="每个 API 或邮件进程的 Redis 连接池最大连接数"
    )
    REDIS_CONNECT_TIMEOUT: float = Field(3, gt=0, description="Redis 建立连接的超时，单位：秒")
    REDIS_SOCKET_TIMEOUT: float = Field(5, gt=0, description="Redis 套接字读写等待超时，单位：秒")
