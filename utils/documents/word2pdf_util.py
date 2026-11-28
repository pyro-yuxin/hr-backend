"""
@Time : 2026/11/03 16:59
@Author : yuxin
@module : 将上传的 Word 简历转换为 PDF。
@description : 将上传的 Word 简历转换为 PDF。
@highlights : 后台转换独占原件副本，超时或取消后不再发布 PDF，线程退出时清理自己的临时目录。
@problem : 需要安装 Word 和 pywin32 或 LibreOffice；COM 超时后无法中止线程，副本保留到线程退出。
"""

import asyncio
import platform
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from loguru import logger


class WordToPdfError(RuntimeError):
    """表示文档转换或输出 PDF 不可用的错误。"""


@dataclass(frozen=True)
class WordToPdfResult:
    """表示文档导出路径和实际使用的转换后端。"""

    pdf_path: str
    backend: str


class WordToPdf:
    """将单个 Word 文件导出为 PDF，并验证输出文件存在且非空。"""

    def __init__(
        self,
        word_path: str,
        *,
        output_pdf_path: str | None = None,
        prefer_backend: str = "auto",
        soffice_path: str | None = None,
        timeout_seconds: int = 300,
    ) -> None:
        self.word_path = str(word_path)
        self.output_pdf_path = str(output_pdf_path) if output_pdf_path else None
        self.prefer_backend = prefer_backend
        self.soffice_path = soffice_path
        self.timeout_seconds = int(timeout_seconds)

    async def convert(self) -> WordToPdfResult:
        """转换构造时指定的源文档，返回输出位置和后端；输入无效或导出失败时抛出 WordToPdfError。"""
        word = Path(self.word_path)
        if not word.exists() or not word.is_file():
            raise WordToPdfError(f"Word file not found: {self.word_path}")

        suffix = word.suffix.lower()
        if suffix not in {".doc", ".docx"}:
            raise WordToPdfError(f"Unsupported file type: {suffix}")

        out_pdf = Path(self.output_pdf_path) if self.output_pdf_path else word.with_suffix(".pdf")
        out_pdf.parent.mkdir(parents=True, exist_ok=True)

        backend = self._select_backend()
        if backend == "office_com":
            await self._convert_via_office_com(word, out_pdf)
        else:
            await self._convert_via_libreoffice(word, out_pdf)

        if not out_pdf.exists() or out_pdf.stat().st_size == 0:
            raise WordToPdfError("Conversion finished but output PDF is missing/empty")

        return WordToPdfResult(pdf_path=str(out_pdf), backend=backend)

    def _select_backend(self) -> str:
        """按显式配置或本机能力选择后端，无可用后端时抛出 WordToPdfError。"""
        prefer = (self.prefer_backend or "auto").lower()
        if prefer not in {"auto", "office_com", "libreoffice"}:
            raise WordToPdfError("prefer_backend must be one of: auto, office_com, libreoffice")

        if prefer != "auto":
            if prefer == "office_com" and not self._is_windows():
                raise WordToPdfError("office_com backend requires Windows")
            return prefer

        if self._is_windows() and self._has_office_com():
            return "office_com"

        if self._find_soffice() is not None:
            return "libreoffice"

        if self._is_windows():
            raise WordToPdfError(
                "No available backend. Install pywin32 + Microsoft Word, "
                "or install LibreOffice and ensure soffice is in PATH."
            )

        raise WordToPdfError(
            "No available backend. Install LibreOffice and ensure soffice is in PATH."
        )

    @staticmethod
    def _is_windows() -> bool:
        return platform.system().lower() == "windows"

    @staticmethod
    def _has_office_com() -> bool:
        try:
            __import__("win32com.client")
            import winreg

            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID"):
                return True
        except (ImportError, OSError):
            return False

    def _find_soffice(self) -> str | None:
        if self.soffice_path:
            p = Path(self.soffice_path)
            return str(p) if p.exists() else None

        which = shutil.which("soffice") or shutil.which("soffice.exe")
        return which

    async def _convert_via_libreoffice(self, word: Path, out_pdf: Path) -> None:
        """在临时目录转换输入文档，将生成的 PDF 移到 out_pdf。"""
        soffice = self._find_soffice()
        if not soffice:
            raise WordToPdfError("LibreOffice backend selected but soffice was not found")

        def export(source: Path, staged: Path) -> None:
            cmd = [
                soffice,
                f"-env:UserInstallation={(staged.parent / 'profile').as_uri()}",
                "--headless",
                "--nologo",
                "--nolockcheck",
                "--nodefault",
                "--norestore",
                "--invisible",
                "--convert-to",
                "pdf",
                "--outdir",
                str(staged.parent),
                str(source),
            ]
            # Windows API 使用 SelectorEventLoop，在线程内启动子进程，超时时由 run 终止并等待退出。
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=self.timeout_seconds,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise WordToPdfError("LibreOffice 导出 PDF 失败或超时") from exc

        await self._export_pdf(word, out_pdf, export)

    async def _convert_via_office_com(self, word: Path, out_pdf: Path) -> None:
        """在工作线程导出 Word 文档，避免 COM 阻塞事件循环。"""
        if not self._is_windows():
            raise WordToPdfError("Office COM conversion requires Windows")
        if not self._has_office_com():
            raise WordToPdfError("pywin32 (win32com) is required for Office COM backend")

        await self._export_pdf(word, out_pdf, self._office_com_export_pdf_sync)

    @staticmethod
    async def _stage_source(word: Path) -> tempfile.TemporaryDirectory:
        """在线程中复制原件到独立目录；复制阶段取消时先释放源文件句柄再清理副本。"""

        def copy_source() -> tempfile.TemporaryDirectory:
            workspace = tempfile.TemporaryDirectory(prefix=".word-")
            try:
                shutil.copyfile(word, Path(workspace.name) / word.name)
            except BaseException:
                workspace.cleanup()
                raise
            return workspace

        copying = asyncio.get_running_loop().run_in_executor(None, copy_source)
        try:
            return await asyncio.shield(copying)
        except asyncio.CancelledError:
            try:
                workspace = await asyncio.shield(copying)
            except Exception:
                pass  # 复制失败已由 copy_source 清理，继续传递请求取消。
            else:
                await asyncio.to_thread(workspace.cleanup)
            raise

    async def _export_pdf(
        self, word: Path, out_pdf: Path, convert: Callable[[Path, Path], None]
    ) -> None:
        """转换独立副本，正常结束时发布 PDF；超时或取消后由后台线程完成自身清理。"""
        workspace = await self._stage_source(word)
        publish_lock = Lock()
        publish = True

        def export() -> None:
            # COM 可在请求超时后继续运行，只持有自己的副本，不能占用调用方待清理的原件。
            with workspace as directory:
                with publish_lock:
                    if not publish:
                        return  # 在线程池中排队时已取消，不再启动文档应用，但仍清理副本。
                source = Path(directory).resolve() / word.name
                staged = Path(directory).resolve() / word.with_suffix(".pdf").name
                convert(source, staged)
                if not staged.is_file() or not staged.stat().st_size:
                    raise WordToPdfError("文档转换器没有生成有效 PDF")
                with publish_lock:
                    if publish:
                        staged.replace(out_pdf)

        def observe_result(future: asyncio.Future[None]) -> None:
            """读取后台结果，超时后发生的错误只记类型，避免未取异常或泄露文档内容。"""
            if future.cancelled():
                return
            error = future.exception()
            if error is not None and not publish:
                logger.warning("已结束的 Word 后台转换失败（{}）", type(error).__name__)

        # 直接提交 executor 作业，避免中间 asyncio Task 在启动前取消而丢失副本的清理责任。
        try:
            exporting = asyncio.get_running_loop().run_in_executor(None, export)
        except BaseException:
            await asyncio.to_thread(workspace.cleanup)
            raise
        exporting.add_done_callback(observe_result)
        try:
            await asyncio.wait_for(asyncio.shield(exporting), timeout=self.timeout_seconds)
        except TimeoutError as exc:
            raise WordToPdfError("Word 导出 PDF 超时") from exc
        finally:
            with publish_lock:
                publish = False

    @staticmethod
    def _office_com_export_pdf_sync(word: Path, out_pdf: Path) -> None:
        """在当前线程初始化 COM，完成导出后关闭独占的文档与 Word 实例。"""
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        word_app = None
        doc = None
        try:
            word_app = win32com.client.DispatchEx("Word.Application")
            word_app.Visible = False
            word_app.DisplayAlerts = 0
            # 简历来自上传者，转换时禁止执行文档宏和自动刷新外部链接。
            word_app.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
            word_app.Options.UpdateLinksAtOpen = False

            doc = word_app.Documents.Open(str(word), ReadOnly=True)

            # wdExportFormatPDF = 17
            doc.ExportAsFixedFormat(
                OutputFileName=str(out_pdf),
                ExportFormat=17,
                OpenAfterExport=False,
                OptimizeFor=0,
                CreateBookmarks=1,
            )
        except Exception as e:
            raise WordToPdfError(f"Office COM conversion failed: {e}") from e
        finally:
            try:
                if doc is not None:
                    doc.Close(False)
            except Exception:
                pass
            try:
                if word_app is not None:
                    word_app.Quit()
            except Exception:
                pass
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
