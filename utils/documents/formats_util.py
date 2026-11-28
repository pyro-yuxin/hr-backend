"""
@Time        : 2026/11/4 14:16
@Author      : yuxin
@description : 定义简历解析器共用的文件格式和解析错误。
@highlights  : 接收范围仅包括 PDF、Word DOC 和 DOCX。
@problem     : 无
"""

# 支持的简历文档类型
DOCUMENT_TYPES = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".doc": ("application/msword", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        b"PK\x03\x04",
    ),
}
FORMAT_HINT = "仅支持 Word（.doc、.docx）和 PDF（.pdf）简历"
MAX_TEXT_CHARS = 100_000


class DocumentTextError(ValueError):
    """表示上传文件格式或正文读取失败的错误。"""


def has_readable_text(text: str) -> bool:
    """判断文字能否代表页面主体，排除页码、乱码和缺字占位符。"""
    return (
        sum(char.isalnum() for char in text) >= 20
        and text.count("\ufffd") <= len(text.strip()) // 100
        and "(cid:" not in text.lower()
    )
