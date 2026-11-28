"""
@Time : 2026/11/03 17:20
@Author : yuxin
@module : 通过 IMAP 查询并读取回信。
@description : 通过 IMAP 查询并读取回信。
@highlights : 串行复用一个会话，在线程中执行阻塞协议操作。
@problem : 同一实例不能并发使用；调用方负责关闭，或在断线后重建会话。
"""

from __future__ import annotations

import asyncio
import imaplib
import re
import ssl
from email import message_from_bytes
from email.message import Message


class ImapLoginError(imaplib.IMAP4.error):
    """邮箱服务器明确拒绝登录凭据，需要人工核对后再连接。"""


class ImapClient:
    """异步包装一个 IMAP 会话，连接中断时由轮询进程重建会话。"""

    def __init__(self, host: str, port: int = 993, *, ssl: bool = True):
        self._host = host
        self._port = port
        self._ssl = ssl
        self._conn: imaplib.IMAP4 | imaplib.IMAP4_SSL | None = None
        self._mailbox: str | None = None

    async def connect(self) -> None:
        """按构造参数连接邮箱，连接或读写超时为 30 秒。"""

        def _connect():
            if self._ssl:
                return imaplib.IMAP4_SSL(
                    self._host, self._port, ssl_context=ssl.create_default_context(), timeout=30
                )
            return imaplib.IMAP4(self._host, self._port, timeout=30)

        self._conn = await asyncio.to_thread(_connect)

    async def login(self, username: str, password: str) -> None:
        """用指定账号登录；明确拒绝凭据时抛出 ImapLoginError，断线交由调用方重连。"""
        if not self._conn:
            raise RuntimeError("IMAP not connected")
        try:
            await asyncio.to_thread(self._conn.login, username, password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:
            if "[AUTHENTICATIONFAILED]" in str(exc).upper():
                # 只保留协议状态，不将服务端原文中的账号等信息带入日志。
                raise ImapLoginError("AUTHENTICATIONFAILED") from None
            raise

    async def select(self, mailbox: str = "INBOX") -> None:
        """选定后续查询使用的邮箱，服务器拒绝时抛出 IMAP 协议错误。"""
        if not self._conn:
            raise RuntimeError("IMAP not connected")
        result, _ = await asyncio.to_thread(self._conn.select, mailbox)
        if result != "OK":
            raise imaplib.IMAP4.error("无法选中收件箱")
        self._mailbox = mailbox

    async def mailbox_limits(self) -> tuple[int, int]:
        """返回当前邮箱 UIDVALIDITY 和下一 UID，重建邮箱后重新识别游标。"""
        if not self._conn or not self._mailbox:
            raise RuntimeError("未选中邮箱")
        result, data = await asyncio.to_thread(
            self._conn.status, self._mailbox, "(UIDVALIDITY UIDNEXT)"
        )
        if result != "OK":
            raise RuntimeError("无法读取邮箱游标")
        fields = dict(re.findall(rb"(UIDVALIDITY|UIDNEXT)\s+(\d+)", data[0].upper()))
        return int(fields[b"UIDVALIDITY"]), int(fields[b"UIDNEXT"])

    async def fetch_reply(self, uid: int) -> Message | None:
        """获取至多 1 MiB 的投递回信；超大或已移除邮件返回 None。"""
        if not self._conn:
            raise RuntimeError("未连接邮箱")
        result, data = await asyncio.to_thread(
            self._conn.uid, "FETCH", str(uid), "(RFC822.SIZE BODY.PEEK[]<0.1048576>)"
        )
        if result != "OK":
            raise RuntimeError("获取回信失败")
        # IMAP 服务器可以在正文字面量前或后返回 RFC822.SIZE，正文不参与元数据解析。
        metadata = b" ".join(part[0] if isinstance(part, tuple) else part for part in data if part)
        size = re.search(rb"RFC822.SIZE\s+(\d+)", metadata, re.I)
        for part in data:
            if isinstance(part, tuple) and size and int(size.group(1)) == len(part[1]):
                return message_from_bytes(part[1])
        return None

    async def logout(self) -> None:
        """注销并释放当前连接，未连接时直接返回。"""
        if not self._conn:
            return
        try:
            await asyncio.to_thread(self._conn.logout)
        except (OSError, EOFError, imaplib.IMAP4.error):
            # imaplib 在 LOGOUT 命令失败时可能尚未关闭 socket。
            try:
                await asyncio.to_thread(self._conn.shutdown)
            except OSError:
                pass  # 服务端可能已经关闭了连接。
            raise
        finally:
            self._conn = None

    async def search_uids(self, criteria: str) -> list[str]:
        """查询匹配条件的 UID，协议错误由轮询进程统一重连。"""
        if not self._conn:
            raise RuntimeError("IMAP not connected")
        result, data = await asyncio.to_thread(self._conn.uid, "SEARCH", None, criteria)
        if result != "OK":
            raise imaplib.IMAP4.error("无法查询回信 UID")
        return [uid.decode("ascii") for uid in (data[0] or b"").split()]
