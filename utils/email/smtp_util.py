"""
@Time : 2026/11/03 17:20
@Author : yuxin
@description : 异步包装 SMTP 连接、认证、投递与退出操作。
@highlights : 单个调用方串行使用一个连接，传输或认证异常传回调用方。
@problem : 邮件提交后若连接中断，服务端可能已经接收邮件。
"""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage


class SmtpClient:
    """管理一个 SMTP 会话，并在退出时释放连接。"""

    def __init__(
        self,
        host: str,
        port: int = 587,
        *,
        starttls: bool = True,
    ) -> None:
        self._host = host
        self._port = port
        self._starttls = starttls
        self._conn: smtplib.SMTP | None = None

    async def connect(self) -> None:
        """连接服务器并按配置启用 STARTTLS，握手失败时释放连接。"""

        def _connect():
            conn = smtplib.SMTP(self._host, self._port, timeout=30)
            try:
                conn.ehlo()
                if self._starttls:
                    conn.starttls()
                    conn.ehlo()
            except BaseException:
                conn.close()
                raise
            return conn

        self._conn = await asyncio.to_thread(_connect)

    async def login(self, username: str, password: str) -> None:
        """认证当前 SMTP 会话，未连接时抛出 RuntimeError。"""
        if not self._conn:
            raise RuntimeError("SMTP not connected")
        await asyncio.to_thread(self._conn.login, username, password)

    async def send_message(self, msg: EmailMessage) -> None:
        """在当前会话提交邮件，将服务器拒绝或连接错误传给调用方。"""
        if not self._conn:
            raise RuntimeError("SMTP not connected")
        await asyncio.to_thread(self._conn.send_message, msg)

    async def quit(self) -> None:
        """发送退出命令并关闭套接字，未连接时直接返回。"""
        if not self._conn:
            return
        try:
            await asyncio.to_thread(self._conn.quit)
        finally:
            self._conn.close()
            self._conn = None
