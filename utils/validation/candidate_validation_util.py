"""
@Time : 2026/11/06 17:00
@Author : yuxin
@description : 校验候选人姓名和邮箱，供简历提取与创建接口共用。
@highlights : 保留国际姓名的常用字符；邮箱只做格式验证，不查询 DNS 或猜测缺失内容。
@problem : 格式正确不代表身份或邮箱归属已经核实。
"""

from unicodedata import category

from pydantic import EmailStr, TypeAdapter

_EMAIL_ADAPTER = TypeAdapter(EmailStr)
_NAME_SEPARATORS = frozenset(" .·・-'’")
_INTRODUCTIONS = ("面试官", "您好", "你好", "大家好", "我叫", "我是", "本人")


def validate_candidate_name(value: str) -> str:
    """返回去除首尾空格的姓名；段落、明显自我介绍或超出数据库长度时抛出 ValueError。"""
    name = value.strip()
    # 不从句子截取姓名；允许中外姓名、组合音标和常用连接符，避免仅按汉字长度判断。
    if not 1 <= len(name) <= 50 or any(char in value for char in "\r\n\t"):
        raise ValueError("姓名应为 1—50 个字符，请填写姓名本身")
    if not any(category(char).startswith("L") for char in name) or any(
        not category(char).startswith(("L", "M")) and char not in _NAME_SEPARATORS for char in name
    ):
        raise ValueError("姓名不能包含段落、数字或句子标点，请核对后填写")
    if len(name) > 3 and name.startswith(_INTRODUCTIONS):
        raise ValueError("请填写候选人姓名，不要填写自我介绍")
    return name


def validate_candidate_email(value: str) -> str:
    """返回格式有效的邮箱；限制现有字段长度，拒绝展示名或多行内容，失败抛出 ValueError。"""
    email = value.strip()
    if not email or len(email) > 100 or any(char in value for char in "<>\r\n"):
        raise ValueError("请填写有效邮箱，长度不能超过 100 个字符")
    try:
        # Pydantic EmailStr 使用现有 email-validator，明确关闭投递地址的 DNS 可达性检查。
        normalized = str(_EMAIL_ADAPTER.validate_python(email))
    except ValueError:
        raise ValueError("邮箱格式不正确，请核对后填写") from None
    if len(normalized) > 100:
        raise ValueError("邮箱长度不能超过 100 个字符")
    return normalized
