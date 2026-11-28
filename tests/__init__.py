"""
@Time : 2026/11/04 10:00
@Author : yuxin
@description : 为离线测试装载合成配置。
@highlights : 在首次导入业务模块前用测试文件初始化配置，不接触真实部署凭据。
@problem : 无
"""

from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values

TEST_ENV_FILE = Path(__file__).with_name(".env.test")


def load_test_settings() -> None:
    """以测试用 .env.test 初始化共享配置，业务模块随后沿用该实例。"""
    values = dotenv_values(TEST_ENV_FILE, interpolate=False)
    with patch("dotenv.dotenv_values", return_value=values):
        from settings import settings  # noqa: F401
