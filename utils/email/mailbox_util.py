"""
@Time : 2026/11/03 17:20
@Author : yuxin
@description : 定义招聘邮箱参数并发送面试邮件。
@highlights : 每次投递独占有超时的 SMTP 会话，区分连接失败与投递结果未知。
@problem : 发送结果不确定时不能自动重发。
"""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from loguru import logger
from pydantic import BaseModel, Field

from utils.email.smtp_util import SmtpClient


class EmailBotSettings(BaseModel):
    """保存一个邮箱的 IMAP、SMTP 协议参数和凭据。"""

    imap_host: str = Field(description="IMAP协议邮件服务器的主机")
    imap_port: int = Field(993, description="IMAP协议邮件服务器的端口号")
    imap_ssl: bool = Field(True, description="使用SSL协议")
    imap_mailbox: str = Field("INBOX", description="标准默认收件箱名称")
    smtp_host: str = Field(description="SMTP协议邮件服务器的主机")
    smtp_port: int = Field(587, description="SMTP协议邮件服务器的端口号")
    smtp_starttls: bool = Field(True, description="使用TLS协议")
    email: str = Field(description="邮箱账号")
    password: str = Field(repr=False, description="邮箱密码")


class MailNotSubmitted(RuntimeError):
    """SMTP 连接或认证未完成，邮件尚未提交，可安全重试。"""


class SmtpSender:
    """在一个进程内复用 SMTP 连接，并串行发送邮件。"""

    def __init__(self, settings: EmailBotSettings) -> None:
        self._settings = settings
        self._smtp = SmtpClient(
            settings.smtp_host, settings.smtp_port, starttls=settings.smtp_starttls
        )
        self._connected = False
        self._lock = asyncio.Lock()

    async def send(self, message: EmailMessage) -> None:
        """连接未建立时先登录；发送阶段出错时关闭连接且不自动重发。"""
        async with self._lock:
            if not self._connected:
                try:
                    await self._smtp.connect()
                    await self._smtp.login(self._settings.email, self._settings.password)
                except (OSError, smtplib.SMTPException) as exc:
                    await self._close_silently()
                    raise MailNotSubmitted("未能建立 SMTP 会话") from exc
                self._connected = True
            try:
                await self._smtp.send_message(message)
            except BaseException:
                await self._close_silently()
                raise

    async def close(self) -> None:
        """关闭复用的 SMTP 连接。"""
        async with self._lock:
            await self._close_silently()

    async def _close_silently(self) -> None:
        self._connected = False
        try:
            await self._smtp.quit()
        except (OSError, smtplib.SMTPException):
            logger.warning("SMTP 会话在关闭阶段已断开")


async def send_email(
    settings: EmailBotSettings,
    *,
    to: str,
    subject: str,
    text: str,
    message_id: str | None = None,
    sender: SmtpSender | None = None,
) -> None:
    """发送通知；传入 Sender 时复用连接，否则使用一次性 SMTP 会话。"""
    message = EmailMessage()
    message["From"] = settings.email
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = message_id or make_msgid()
    message.set_content(text)

    smtp = SmtpClient(settings.smtp_host, settings.smtp_port, starttls=settings.smtp_starttls)
    try:
        try:
            await smtp.connect()
            await smtp.login(settings.email, settings.password)
        except (OSError, smtplib.SMTPException) as exc:
            raise MailNotSubmitted("未能建立 SMTP 会话") from exc
        await smtp.send_message(message)
    finally:
        try:
            await smtp.quit()
        except (OSError, smtplib.SMTPException):
            # DATA 已提交后，QUIT 断线不改变投递结果。
            logger.warning("SMTP 会话在关闭阶段已断开")
