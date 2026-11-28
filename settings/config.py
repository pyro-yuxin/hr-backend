"""
@Time : 2026/11/03 16:58
@Author : yuxin
@description : 聚合各模块配置，为后端各进程提供统一的配置加载入口。
@highlights : 只读取后端根目录的 .env，统一校验并保留 settings.参数名 的访问方式。
@problem : 启动前需要在 .env 中填写必需的凭据。
"""

from pathlib import Path

import dotenv
from pydantic import ConfigDict

from settings.assistant.config import AssistantSettings
from settings.candidate.config import CandidateSettings
from settings.common.application import ApplicationSettings
from settings.common.database import DatabaseSettings
from settings.common.kafka import KafkaSettings
from settings.common.llm import LLMSettings
from settings.common.redis import RedisSettings
from settings.common.storage import OSSSettings
from settings.dingtalk.config import DingTalkSettings
from settings.email.config import EmailSettings
from settings.resume.config import ResumeSettings
from settings.user.auth import AuthSettings
from settings.user.bootstrap import BootstrapSettings

BASE_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = BASE_DIR / ".env"


class Settings(
    ApplicationSettings,
    DatabaseSettings,
    RedisSettings,
    OSSSettings,
    LLMSettings,
    KafkaSettings,
    ResumeSettings,
    CandidateSettings,
    AssistantSettings,
    EmailSettings,
    DingTalkSettings,
    AuthSettings,
    BootstrapSettings,
):
    """校验来自 .env 的应用配置，供 API、后台任务、迁移和初始化脚本共用。"""

    model_config = ConfigDict(hide_input_in_errors=True)

    @classmethod
    def from_env_file(cls, path: Path = ENV_FILE) -> "Settings":
        """解析指定 UTF-8 文件。缺少文件或必填项时抛出错误，不从进程环境补值。"""
        values = dotenv.dotenv_values(path, encoding="utf-8-sig", interpolate=False)
        if not values and not path.is_file():
            raise FileNotFoundError(f"缺少后端配置文件 {path}，请按 .env.example 填写。")
        # 空白配置使用字段默认值；禁用插值以保留密码中的美元符。
        return cls.model_validate(
            {key: value for key, value in values.items() if value not in (None, "")}
        )


settings = Settings.from_env_file()
