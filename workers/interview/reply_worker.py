"""
@Time : 2026/11/03 16:26
@Author : yuxin
@module : 面试回信 Worker 进程入口与资源生命周期管理。
@description : 独占邮箱收件身份，轮询新回信并调度独立的面试回信处理任务。
@highlights : 通过 PostgreSQL 会话锁保证单邮箱单消费者，复用 Agent 资源并在断线后重连。
@problem : 每个邮箱同一时间只允许运行一个消费者；外部操作结果不确定时需要人工核对。
"""

import asyncio
import imaplib
import sys
from hashlib import sha256
from pathlib import Path

# 直接按文件启动时，先将后端根目录加入模块搜索路径。
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection

from models import AsyncSessionFactory, engine
from repositories.interview.mail_reply import mailbox_lock, verify_mailbox_lock
from services.common.cache import HRCache, redis_lifespan
from settings import settings
from utils.cache.redis_util import RedisUtil
from utils.email.imap_util import ImapClient, ImapLoginError
from utils.email.interview_mail_util import application_mailbox_settings
from utils.email.mailbox_util import EmailBotSettings
from workers.interview.agents.reply_agent import InterviewReplyAgent
from workers.interview.services.replies import EmailReplyService
from workers.interview.services.reply_queue import MailReplyQueue

POLL_INTERVAL = 15


class InterviewReplyWorker:
    """管理面试回信邮箱、Agent 和并发任务的独立 Worker。"""

    def __init__(self, config: EmailBotSettings) -> None:
        self._config = config

    async def _poll_inbox(
        self,
        redis: RedisUtil,
        lock: AsyncConnection,
        connection_pid: int,
        reply_service: EmailReplyService,
        wake: asyncio.Event,
    ) -> None:
        """轮询邮箱并登记回信；连接中断后重连，认证失败或锁丢失时退出。"""
        while True:
            await verify_mailbox_lock(lock, connection_pid)
            imap = ImapClient(
                self._config.imap_host,
                self._config.imap_port,
                ssl=self._config.imap_ssl,
            )
            stage = "连接服务器"
            try:
                await imap.connect()
                stage = "登录邮箱"
                await imap.login(self._config.email, self._config.password)
                stage = "选择收件箱"
                await imap.select(self._config.imap_mailbox)
                logger.info("IMAP 收件箱已就绪，开始处理面试回信")
                stage = "轮询收件箱"
                while True:
                    await verify_mailbox_lock(lock, connection_pid)
                    backlog = await reply_service.poll_email(imap, redis)
                    wake.set()
                    await asyncio.sleep(0 if backlog else POLL_INTERVAL)
            except ImapLoginError:
                # 配置在进程启动时读取；认证失败不重复提交授权信息。
                raise
            except (OSError, EOFError, imaplib.IMAP4.error) as exc:
                logger.warning(
                    "IMAP {}失败（{}，{}:{}），{} 秒后重连",
                    stage,
                    type(exc).__name__,
                    self._config.imap_host,
                    self._config.imap_port,
                    POLL_INTERVAL,
                )
            finally:
                try:
                    await imap.logout()
                except (OSError, EOFError, imaplib.IMAP4.error):
                    logger.debug("IMAP 会话关闭时服务器已断开")
            await asyncio.sleep(POLL_INTERVAL)

    async def run(self) -> None:
        """获取邮箱独占锁并启动收件、回信调度和资源清理。"""
        mailbox = sha256(
            f"{self._config.imap_host}/{self._config.email.casefold()}/{self._config.imap_mailbox}".encode()
        ).hexdigest()
        try:
            async with (
                redis_lifespan() as redis,
                engine.connect() as lock,
                mailbox_lock(lock, mailbox) as connection_pid,
            ):
                if connection_pid is None:
                    logger.warning("同一邮箱已有轮询进程，本进程退出")
                    return
                cache = HRCache(redis)
                async with InterviewReplyAgent(cache) as agent:
                    queue = MailReplyQueue(mailbox, AsyncSessionFactory)
                    await queue.recover()
                    reply_service = EmailReplyService(
                        queue,
                        agent.handle_verified_reply,
                        settings.EMAIL_REPLY_CONCURRENCY,
                    )
                    wake = asyncio.Event()
                    reader = asyncio.create_task(
                        self._poll_inbox(redis, lock, connection_pid, reply_service, wake)
                    )
                    dispatcher = asyncio.create_task(reply_service.dispatch_emails(wake))
                    try:
                        await asyncio.gather(reader, dispatcher)
                    finally:
                        reader.cancel()
                        dispatcher.cancel()
                        await asyncio.gather(reader, dispatcher, return_exceptions=True)
        finally:
            await engine.dispose()


async def main() -> None:
    """创建配置并启动面试回信 Worker。"""
    await InterviewReplyWorker(application_mailbox_settings(settings)).run()


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        asyncio.run(main(), loop_factory=loop_factory)
    except ImapLoginError:
        logger.error(
            "IMAP 登录被拒（AUTHENTICATIONFAILED），已停止重试。请核对 .env 中的邮箱账号和客户端授权码、确认已开启 IMAP，再重启邮件进程。"
        )
        sys.exit(78)
