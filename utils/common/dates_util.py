"""
@Time : 2026/11/03 17:10
@Author : yuxin
@description : 在 ISO 8601 字符串和北京时间之间转换。
@highlights : 带偏移的时间按同一时刻换算，无偏移的输入视为北京时间。
@problem : 无
"""

from datetime import datetime, timedelta, timezone

_BEIJING = timezone(timedelta(hours=8))


def datetime_to_iso8601_beijing(value: datetime) -> str:
    """将时间转换为北京时间 ISO 字符串，省略微秒；无时区输入视为北京时间。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=_BEIJING)
    return value.astimezone(_BEIJING).isoformat(timespec="seconds")


def iso8601_to_datetime_beijing(value: str) -> datetime:
    """解析 ISO 字符串并返回北京时间；无时区输入按北京时间处理，非法格式抛出 ValueError。"""
    # 项目使用 Python 3.13，标准库已支持 Z、时区偏移和不同精度的小数秒。
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_BEIJING)
    return parsed.astimezone(_BEIJING)
