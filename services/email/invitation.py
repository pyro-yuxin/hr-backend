"""
@Time : 2026/11/03 17:20
@Author : yuxin
@description : 使用员工邀请邮箱发送注册邀请码。
@highlights : 独占短 SMTP 会话，限制总时限，报告提交结果并确保连接关闭；不自动重试。
@problem : 已提交邮件如果投递结果不明确，需人工核对。
"""

import asyncio
from email.message import EmailMessage
from email.utils import formataddr

from aiosmtplib import SMTP, SMTPException, SMTPRecipientsRefused, SMTPResponseException
from fastapi import HTTPException
from loguru import logger

from settings import settings


async def send_invitation(email: str, invite_code: str) -> None:
    """发送邀请码；明确未发送返回 502，提交结果不确定返回 504，SMTP 接受后正常返回。"""
    message = EmailMessage()
    message["Subject"] = "知序平台 · 注册邀请"
    message["From"] = formataddr((settings.MAIL_FROM_NAME, settings.MAIL_FROM))
    message["To"] = email
    message.set_content(
        f"您好，您的注册邀请码是：{invite_code}。有效期为 {settings.INVITE_CODE_EXPIRE // 3600} 小时。"
    )
    # 邀请频率低且账号独立，每次使用短 SMTP 会话；请求并发由招聘任务名额限制。
    client = SMTP(
        hostname=settings.MAIL_SERVER,
        port=settings.MAIL_PORT,
        use_tls=settings.MAIL_SSL_TLS,
        start_tls=settings.MAIL_STARTTLS,
        timeout=settings.MAIL_TIMEOUT,
        validate_certs=True,
    )
    submitted = False
    accepted = False
    try:
        async with asyncio.timeout(settings.MAIL_TIMEOUT):
            await client.connect()
            await client.login(settings.MAIL_USERNAME, settings.MAIL_PASSWORD)
            submitted = True
            await client.send_message(message)
            accepted = True
            await client.quit()
    except (SMTPException, OSError, TimeoutError) as exc:
        # DATA 已获接受后，QUIT 失败不改变发送结果，也不能导致用户重复发送。
        if accepted:
            logger.warning("邀请已被 SMTP 接受，退出会话失败（{}）", type(exc).__name__)
            return
        rejected = (
            isinstance(exc, SMTPRecipientsRefused)
            or isinstance(exc, SMTPResponseException)
            and 400 <= exc.code <= 599
        )
        logger.warning(
            "注册邀请发送失败（{}），已提交={}，明确拒绝={}",
            type(exc).__name__,
            submitted,
            rejected,
        )
        if not submitted or rejected:
            raise HTTPException(502, "邀请邮件未发送成功，请核对邮箱配置或收件地址后重试") from exc
        raise HTTPException(
            504, "邀请邮件提交结果不确定，请先核对收件箱，避免重复发送；已发出的邀请码仍可使用"
        ) from exc
    finally:
        client.close()
