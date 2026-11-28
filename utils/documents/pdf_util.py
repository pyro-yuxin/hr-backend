"""
@Time        : 2026/11/4 14:17
@Author      : yuxin
@description : 校验 PDF 并为简历字段识别渲染页面图像。
@highlights  : 逐页渲染并限制总像素，原生文字仅用于识别失败时恢复联系方式。
@problem     : 加密 PDF 需要先解除密码保护。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from math import ceil, sqrt
from pathlib import Path

import pymupdf

from utils.documents.formats_util import MAX_TEXT_CHARS, DocumentTextError, has_readable_text

_OCR_MAX_PIXELS = 4_000_000
_JPEG_MAX_SIDE = 65_500


class PdfReader:
    """校验 PDF，为视觉识别生成整份页面图像。"""

    @staticmethod
    @contextmanager
    def _open(path: Path) -> Iterator[pymupdf.Document]:
        """打开有效、未加密的 PDF，并在正常或异常退出时关闭。"""
        try:
            with pymupdf.open(path) as document:
                if not document.is_pdf or not document.page_count:
                    raise DocumentTextError("文件不是有效的 PDF。")
                if document.needs_pass:
                    raise DocumentTextError("PDF 已加密，请解除密码保护后重新上传。")
                yield document
        except DocumentTextError:
            raise
        except (pymupdf.FileDataError, ValueError, RuntimeError) as exc:
            raise DocumentTextError("无法读取 PDF，请确认文件可以打开，或重新导出 PDF。") from exc

    @classmethod
    def validate(cls, path: Path) -> None:
        """校验待保存文件的 PDF 结构；损坏或加密时抛出 DocumentTextError。"""
        with cls._open(path):
            pass

    @classmethod
    def read_text(cls, path: Path) -> str | None:
        """提取全部页面的原生文字；任一页需要 OCR 时返回 None。"""
        with cls._open(path) as document:
            pages: list[str] = []
            length = 0
            for page in document:
                text = page.get_text("text", sort=True).strip()
                if not has_readable_text(text):
                    return None
                # 即使页眉可选中，覆盖主体的扫描图仍需要 OCR。
                area = page.rect.get_area()
                if any(
                    pymupdf.Rect(image["bbox"]).get_area() >= area * 0.45
                    for image in page.get_image_info()
                ):
                    return None
                length += len(text)
                if length > MAX_TEXT_CHARS:
                    raise DocumentTextError("简历正文过长，请只保留与应聘相关的页面。")
                pages.append(text)
            return "\n\n".join(pages)

    @classmethod
    def render_ocr_image(cls, path: Path) -> BytesIO:
        """为字段识别生成按页拼接的 JPEG；预先限制画布像素，逐页渲染并释放。"""
        from PIL import Image

        with cls._open(path) as document:
            sizes = [(page.rect.width, page.rect.height) for page in document]
            width = max(w for w, _ in sizes)
            height = sum(h for _, h in sizes)
            if width <= 0 or height <= 0:
                raise DocumentTextError("PDF 页面尺寸无效。")
            scale = min(
                150 / 72,
                sqrt(_OCR_MAX_PIXELS / (width * height)),
                _JPEG_MAX_SIDE / max(width, height),
            )
            # 逐页像素高度要向上取整，用最终画布尺寸检查累计误差。
            dimensions = [(max(1, ceil(w * scale)), max(1, ceil(h * scale))) for w, h in sizes]
            pixels_w = max(w for w, _ in dimensions)
            pixels_h = sum(h for _, h in dimensions)
            if (
                max(pixels_w, pixels_h) > _JPEG_MAX_SIDE
                or pixels_w * pixels_h > _OCR_MAX_PIXELS * 1.05
            ):
                raise DocumentTextError("PDF 页面过多或过大，请精简后重新上传。")
            with Image.new("RGB", (pixels_w, pixels_h), "white") as canvas:
                offset = 0
                for page, (_, h) in zip(document, dimensions, strict=True):
                    pix = page.get_pixmap(
                        matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB
                    )
                    with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as img:
                        canvas.paste(img, (0, offset))
                    offset += h
                if all(low == high for low, high in canvas.getextrema()):
                    raise DocumentTextError("简历页面为空，请检查文件后重新上传。")
                result = BytesIO()
                canvas.save(result, format="JPEG", quality=85, optimize=True)
                result.seek(0)
                return result
