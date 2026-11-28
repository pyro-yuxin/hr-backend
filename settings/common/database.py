"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义业务数据库、投递检查点数据库及其连接地址。
@highlights : 统一编码连接凭据与数据库名，并处理 IPv6 主机地址。
@problem : 仅生成连接地址，不创建或管理数据库连接池。
"""

from urllib.parse import quote

from pydantic import BaseModel, Field, computed_field


class DatabaseSettings(BaseModel):
    """配置数据库连接以及业务库和检查点库地址。"""

    DB_USERNAME: str = Field(
        description="PostgreSQL 登录用户名，供业务数据库和投递检查点数据库共用"
    )
    DB_PASSWORD: str = Field(description="PostgreSQL 登录密码，供业务数据库和投递检查点数据库共用")
    DB_HOST: str = Field(description="PostgreSQL 主机名或 IP 地址，支持 IPv4 与 IPv6")
    DB_PORT: int = Field(description="PostgreSQL 服务监听端口")
    DB_NAME: str = Field(
        "hr_system", description="保存员工、岗位、候选人和面试等业务数据的数据库名称"
    )
    DB_AGENT_NAME: str = Field(
        "hr_system_agent", description="保存投递工作流会话和 LangGraph 检查点的数据库名称"
    )

    def _database_uri(self, scheme: str, name: str) -> str:
        """接收驱动协议与库名，返回编码后的连接地址；IPv6 主机补齐方括号。"""
        # 用户名、口令和数据库名可包含 @、/、% 等保留字符。
        user = quote(self.DB_USERNAME, safe="")
        password = quote(self.DB_PASSWORD, safe="")
        host = self.DB_HOST
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{scheme}://{user}:{password}@{host}:{self.DB_PORT}/{quote(name, safe='')}"

    @computed_field(
        description="由数据库参数派生的 SQLAlchemy 连接地址，使用 postgresql+psycopg 驱动，不单独配置"
    )
    @property
    def DATABASE_URL(self) -> str:
        """返回 SQLAlchemy 应用数据库连接地址。"""
        return self._database_uri("postgresql+psycopg", self.DB_NAME)

    @computed_field(
        description="由数据库参数派生的投递工作流检查点连接地址，使用 postgresql 协议，不单独配置"
    )
    @property
    def DATABASE_AGENT_URL(self) -> str:
        """返回招聘工作流检查点数据库的连接地址。"""
        return self._database_uri("postgresql", self.DB_AGENT_NAME)
