"""
@Time : 2026/11/03 17:20
@Author : yuxin
@description : 解码面试回信的主题和正文。
@highlights : 优先读取纯文本正文，兼容 HTML 和未知字符集。
@problem : HTML 转纯文本只用于读取正文。
"""

from __future__ import annotations

import re
from email.header import decode_header
from email.message import Message


def decode_header_value(value: str | None) -> str:
    """按邮件头声明的字符集解码；未知编码回退以保留原始字节信息。"""
    if not value:
        return ""

    parts = decode_header(value)
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            cs = charset.lower() if isinstance(charset, str) and charset else "utf-8"

            # 部分服务端用占位编码代替实际字符集。
            if cs in {"unknown-8bit", "x-unknown"}:
                cs = "utf-8"

            try:
                out.append(chunk.decode(cs, errors="replace"))
            except LookupError:
                # 无法识别的编码使用 latin-1 保留逐字节映射。
                out.append(chunk.decode("latin-1", errors="replace"))
        else:
            out.append(chunk)
    return "".join(out)


def _strip_html(html: str) -> str:
    html = re.sub(r"<\s*br\s*/?>", "\n", html, flags=re.I)
    html = re.sub(r"</p\s*>", "\n", html, flags=re.I)
    html = re.sub(r"<[^>]+>", "", html)
    return re.sub(r"\n{3,}", "\n\n", html).strip()


def extract_body(msg: Message) -> str:
    """提取非附件的邮件正文，优先使用纯文本，只有 HTML 时转换为文本。"""
    text_parts: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        content_type = part.get_content_type()
        if content_type not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        try:
            value = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            value = payload.decode("utf-8", errors="replace")
        if content_type == "text/html":
            html_parts.append(value)
        else:
            text_parts.append(value.strip("\ufeff"))

    text = "\n".join(text_parts).strip()
    return text or _strip_html("\n".join(html_parts))
