"""
@Time : 2026/11/03 17:20
@Author : yuxin
@module : 面试邮件配置与发送工具。
@description : 提供面试邮箱配置、投递编号主题解析、邀约正文生成和 SMTP 发送。
@highlights : 收发两端共用投递主题规则，并将 SMTP 不确定结果交给上层状态机。
@problem : 邮件主题必须包含唯一投递编号，否则无法安全关联到候选人投递。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from utils.common.dates_util import iso8601_to_datetime_beijing
from utils.email.mailbox_util import EmailBotSettings, send_email

if TYPE_CHECKING:
    from schemas.candidate.candidate_schema import CandidateSchema
    from settings import Settings


APPLICATION_TAG = re.compile(r"\[HR:([A-Za-z0-9_-]{1,100})\]")


def application_mailbox_settings(config: Settings) -> EmailBotSettings:
    """生成面试邮箱的收发配置。"""
    return EmailBotSettings(
        imap_host=config.EMAIL_BOT_IMAP_HOST,
        smtp_host=config.EMAIL_BOT_SMTP_HOST,
        email=config.EMAIL_BOT_EMAIL,
        password=config.EMAIL_BOT_PASSWORD,
    )


def application_subject(title: str, application_id: str) -> str:
    """给指定主题附上投递编号，以便将回复匹配到同一份投递。"""
    return f"{title} [HR:{application_id}]"


def subject_application_id(subject: str) -> str | None:
    """返回主题中唯一的投递编号；缺失或包含不同编号时返回 None。"""
    matches = set(APPLICATION_TAG.findall(subject))
    return matches.pop() if len(matches) == 1 else None


async def send_application_email(
    candidate: CandidateSchema, title: str, body: str, *, message_id: str | None = None
) -> None:
    """向候选人的邮箱发送带本次投递编号的通知，SMTP 投递异常由调用方处理。"""
    from settings import settings

    await send_email(
        application_mailbox_settings(settings),
        to=candidate.email,
        subject=application_subject(title, candidate.id),
        text=body,
        message_id=message_id,
    )


def interview_email_content(
    candidate: CandidateSchema,
    title: str,
    time_string: str,
    *,
    confirmed: bool = False,
) -> tuple[str, str]:
    """按投递、岗位和 ISO 时间生成邮件标题与正文，供预览和实际发送共用。

    时间统一为北京时间；返回标题尚未附加投递编号，非法日期由时间解析器抛出异常。
    """
    time_iso = iso8601_to_datetime_beijing(time_string).isoformat()
    if confirmed:
        return "面试时间确定", f"{candidate.name}，您好！您的{title}面试已确认，时间为{time_iso}。"
    return (
        "面试邀请",
        f"{candidate.name}，您好！恭喜您通过简历筛选！您的{title}面试建议时间为{time_iso}。"
        "请保留邮件主题回复确认，或提供其他方便的时间。",
    )
