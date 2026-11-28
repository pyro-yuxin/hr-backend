"""
@Time : 2026/11/06 15:15
@Author : yuxin
@module : 显式验证真实 OSS 简历上传、授权预览和 PDF/Word 图像解析。
@description : 显式验证真实 OSS 简历上传、授权预览和 PDF/Word 图像解析。
@highlights : 使用唯一合成人员与简历，经正式 API 和真实 PostgreSQL、Redis、OSS、OCR 验证后精确清理。
@problem : 需要配置可用的 OSS 和 OCR；会产生少量云端请求费用，Word 解析依赖本机转换器。
"""

import argparse
import asyncio
import sys
from contextlib import AsyncExitStack, nullcontext
from io import BytesIO
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pymupdf
from loguru import logger
from sqlalchemy import delete, func, select

from main import app, lifespan
from models import AsyncSessionFactory
from models.candidate.model import CandidateModel, ResumeModel
from models.user.model import DepartmentModel, UserModel, UserStatus
from schemas.common.cache_schema import TaskInfoSchema
from services.user.auth import AuthHandler
from settings import settings
from tasks.candidate.scoring import CandidateScoreRunner
from utils.documents.word2pdf_util import WordToPdf
from utils.documents.formats_util import DOCUMENT_TYPES
from utils.storage.oss_util import OssObjectNotFoundError, OssUtil

_RESUME_LINES = (
    "合成简历（仅用于系统联调）",
    "姓名：林小测",
    "邮箱：linxiaocetest@example.org",
    "应聘职位：Python 后端开发工程师",
    "技能：Python、FastAPI、PostgreSQL、Redis",
    "工作经历：2022—2025 年，合成科技有限公司，后端开发工程师。",
    "项目经历：开发招聘管理 API，负责权限控制、文件上传和数据库查询优化。",
    "教育经历：2018—2022 年，合成大学，计算机科学与技术本科。",
)


def _documents() -> dict[str, bytes]:
    """在内存中生成一页 PDF 和标准 DOCX，两份文件使用相同的合成履历。"""
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        for index, line in enumerate(_RESUME_LINES):
            page.insert_text((40, 65 + index * 42), line, fontname="china-s", fontsize=12)
        pdf_bytes = pdf.tobytes()
    paragraphs = "".join(
        '<w:p><w:r><w:rPr><w:rFonts w:ascii="Arial" w:eastAsia="宋体"/>'
        '<w:sz w:val="24"/></w:rPr><w:t>' + escape(line) + "</w:t></w:r></w:p>"
        for line in _RESUME_LINES
    )
    docx = BytesIO()
    with ZipFile(docx, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
        )
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            + paragraphs
            + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/>'
            "</w:sectPr></w:body></w:document>",
        )
    return {"pdf": pdf_bytes, "docx": docx.getvalue()}


async def _create_users(user_ids: list[str], department_id: str) -> None:
    """创建同部门的两个合成 HR，无可用登录密码，只测试草稿上传人与访问权限。"""
    async with AsyncSessionFactory.begin() as session:
        session.add(
            DepartmentModel(id=department_id, name=department_id, description="OSS 联调合成部门")
        )
        await session.flush()
        for user_id in user_ids:
            session.add(
                UserModel(
                    id=user_id,
                    username=user_id,
                    realname="OSS 合成测试人员",
                    email=f"{user_id}@example.org",
                    _password="synthetic-no-password-login",
                    status=UserStatus.ACTIVE,
                    is_hr=True,
                    is_superuser=False,
                    department_id=department_id,
                )
            )


def _require_status(response: httpx.Response, expected: int, stage: str) -> None:
    """检查响应状态，仅报告阶段和状态码，不输出原始响应或请求凭据。"""
    if response.status_code != expected:
        raise AssertionError(f"{stage}: HTTP {response.status_code}, expected {expected}")


async def _check_file(
    client: httpx.AsyncClient,
    extension: str,
    content: bytes,
    owner_headers: dict[str, str],
    other_headers: dict[str, str],
) -> None:
    """经真实接口上传、取原件、检查权限并提交 OCR，字段与合成履历不符时抛出断言错误。"""
    started = perf_counter()
    content_type = DOCUMENT_TYPES[f".{extension}"][0]
    uploaded = await client.post(
        "/candidate/resume/upload",
        headers=owner_headers,
        files={"file": (f"synthetic.{extension}", content, content_type)},
    )
    _require_status(uploaded, 200, "upload")
    resume = uploaded.json()["resume"]
    logger.info("{} 上传通过，耗时 {:.2f} 秒", extension.upper(), perf_counter() - started)

    media_url = f"/media/{resume['file_path']}"
    media = await client.get(media_url, headers=owner_headers)
    _require_status(media, 200, "media")
    assert media.content == content, "下载文件与上传原件不一致"
    assert media.headers["content-type"].split(";")[0] == content_type
    assert media.headers["content-length"] == str(len(content))
    assert media.headers["content-disposition"].startswith(
        "inline" if extension == "pdf" else "attachment"
    )
    if extension == "pdf":
        with pymupdf.open(stream=media.content, filetype="pdf") as pdf:
            assert len(pdf) == 1 and pdf[0].get_pixmap().width > 0
    _require_status(await client.get(media_url), 401, "anonymous media")
    _require_status(await client.get(media_url, headers=other_headers), 404, "other HR media")
    logger.info(
        "{} {}通过，原件字节一致，未登录和其他 HR 无权读取",
        extension.upper(),
        "预览接口及 PDF 渲染" if extension == "pdf" else "原件下载",
    )

    preview_url = f"{media_url}/preview"
    _require_status(await client.get(preview_url), 401, "anonymous preview")
    _require_status(await client.get(preview_url, headers=other_headers), 404, "other HR preview")
    preview = await client.get(preview_url, headers=owner_headers)
    _require_status(preview, 200, "PDF preview")
    assert preview.headers["content-type"].split(";")[0] == "application/pdf"
    assert preview.headers["content-disposition"].startswith("inline")
    with pymupdf.open(stream=preview.content, filetype="pdf") as document:
        assert len(document) == 1 and document[0].get_pixmap().width > 0
        assert "林小测" in document[0].get_text(), "PDF 预览未包含合成简历正文"
    logger.info("{} 页面预览接口通过，返回可渲染 PDF，权限隔离正常", extension.upper())

    started = perf_counter()
    # ASGI 测试客户端会等待后台任务完成；仍通过正式任务接口读取最终状态。
    parse_timeout = (
        settings.RESUME_OCR_TIMEOUT
        + settings.OSS_OPERATION_TIMEOUT
        + settings.DOCX_PREVIEW_TIMEOUT
        + 15
    )
    async with asyncio.timeout(parse_timeout):
        parsed = await client.post(
            "/candidate/resume/parse", headers=owner_headers, json={"resume_id": resume["id"]}
        )
    _require_status(parsed, 200, "submit parse")
    status = await client.get(
        f"/candidate/resume/parse/{parsed.json()['task_id']}", headers=owner_headers
    )
    _require_status(status, 200, "parse status")
    result = status.json()
    if result["status"] != "done":
        raise AssertionError(result.get("error") or "解析未完成")
    fields = result["result"]
    assert fields["name"] == "林小测" and fields["email"] == "linxiaocetest@example.org", (
        "姓名或邮箱与原件不符"
    )
    assert "python" in (fields.get("skills") or "").lower(), "未提取出合成简历的 Python 技能"
    assert fields.get("work_experience") and fields.get("education_experience"), (
        "工作或教育经历缺失"
    )
    assert not fields.get("extraction_warnings"), "合成简历姓名或邮箱未通过校验"
    logger.info(
        "{} 真实 OCR 解析通过，姓名、邮箱、技能和经历正确，耗时 {:.2f} 秒",
        extension.upper(),
        perf_counter() - started,
    )
    cached_preview = await client.get(preview_url, headers=owner_headers)
    _require_status(cached_preview, 200, "repeat PDF preview")
    assert cached_preview.content == preview.content, "重复预览没有复用相同 PDF"


async def _check_private_object(filename: str) -> None:
    """对本次合成对象发起一次无签名 GET，确认对象不能匿名读取。"""
    endpoint = settings.OSS_ENDPOINT
    address = urlsplit(endpoint if "://" in endpoint else f"https://{endpoint}")
    path = quote(f"{settings.OSS_OBJECT_PREFIX.rstrip('/')}/{filename}", safe="/")
    url = urlunsplit(
        (address.scheme, f"{settings.OSS_BUCKET_NAME}.{address.netloc}", f"/{path}", "", "")
    )
    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
        response = await client.get(url)
    assert response.status_code in {403, 404}, "OSS 合成对象可以匿名读取，请检查 Bucket 私有权限"
    logger.info("OSS 私有读取检查通过，匿名请求 HTTP {}", response.status_code)


async def _cleanup(
    storage: OssUtil, user_ids: list[str], department_id: str, filenames: set[str], tasks: set[str]
) -> None:
    """只清理本次记录的对象、任务和合成用户，不扫描或删除公共前缀内其他数据。"""
    failures = []
    for filename in filenames:
        try:
            await storage.delete(filename)
            try:
                async with storage.open_read(filename, max_bytes=settings.RESUME_MAX_BYTES):
                    raise AssertionError("删除后对象仍存在")
            except OssObjectNotFoundError:
                pass
        except Exception as exc:
            failures.append(filename)
            logger.error("合成对象清理失败：{}（{}）", filename, type(exc).__name__)
    for task_id in tasks:
        await app.state.cache._redis.delete_position(f"resume:parse:{task_id}")
        assert await app.state.cache._redis.get(f"resume:parse:{task_id}") is None, (
            "合成解析任务未清理"
        )
    async with AsyncSessionFactory.begin() as session:
        resumes = select(ResumeModel.id).where(ResumeModel.uploader_id.in_(user_ids))
        references = await session.scalar(
            select(func.count())
            .select_from(CandidateModel)
            .where(CandidateModel.resume_id.in_(resumes))
        )
        assert references == 0, "合成简历被投递引用，停止清理数据库"
        await session.execute(delete(ResumeModel).where(ResumeModel.uploader_id.in_(user_ids)))
        await session.execute(delete(UserModel).where(UserModel.id.in_(user_ids)))
        await session.execute(delete(DepartmentModel).where(DepartmentModel.id == department_id))
    async with AsyncSessionFactory.begin() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(UserModel).where(UserModel.id.in_(user_ids))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ResumeModel)
                .where(ResumeModel.uploader_id.in_(user_ids))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DepartmentModel)
                .where(DepartmentModel.id == department_id)
            )
            == 0
        )
    assert not failures, "部分合成 OSS 对象未清理，请按日志中的精确文件名核对"
    logger.info("已清理 {} 个 OSS 对象、{} 个解析任务和合成简历/用户", len(filenames), len(tasks))


async def main(formats: list[str]) -> None:
    """复用一次应用生命周期验证指定文档，失败时仍清理明确记录的测试数据。"""
    if not settings.oss_configured:
        raise ValueError("OSS 配置不完整")
    user_ids = [f"osscheck_{uuid4().hex}" for _ in range(2)]
    department_id = f"ossdept_{uuid4().hex}"
    filenames: set[str] = set()
    tasks: set[str] = set()
    failed_formats = []
    conversions: list[str] = []
    async with AsyncExitStack() as scope:
        # 手工 OSS 验证只处理本次合成简历，避免领取部署数据库中其他投递的评分任务。
        scope.enter_context(
            patch.object(CandidateScoreRunner, "workers", return_value=nullcontext())
        )
        await scope.enter_async_context(lifespan(app))
        storage = app.state.oss
        save_upload, save_task = storage.upload_file, app.state.cache.set_task_info
        original_convert = WordToPdf.convert

        async def record_convert(converter: WordToPdf):
            """统计真实转换次数，确认预览与 OCR 只生成一份副本。"""
            conversions.append(Path(converter.word_path).name)
            return await original_convert(converter)

        async def record_upload(path: Path, filename: str, content_type: str) -> None:
            """在请求前记录唯一对象名；请求超时但对象已写入时仍可准确清理。"""
            filenames.add(filename)
            await save_upload(path, filename, content_type)

        async def record_task(task: TaskInfoSchema) -> None:
            """记录后台任务使用的准确 Redis 键，不改变缓存写入行为。"""
            tasks.add(task.task_id)
            await save_task(task)

        try:
            await _create_users(user_ids, department_id)
            headers = [
                {
                    "Authorization": f"Bearer {AuthHandler().encode_login_token(user_id, 'synthetic-no-password-login')['access_token']}"
                }
                for user_id in user_ids
            ]
            with (
                patch.object(storage, "upload_file", record_upload),
                patch.object(app.state.cache, "set_task_info", record_task),
                patch.object(WordToPdf, "convert", record_convert),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://resume-check",
                    trust_env=False,
                ) as client:
                    documents = _documents()
                    for extension in formats:
                        try:
                            before = len(conversions)
                            await _check_file(
                                client, extension, documents[extension], headers[0], headers[1]
                            )
                            assert len(conversions) - before == (0 if extension == "pdf" else 1), (
                                "预览与 OCR 发生重复转换"
                            )
                            logger.info(
                                "{} 转换复用检查通过，Word 转换次数 {}",
                                extension.upper(),
                                len(conversions) - before,
                            )
                        except Exception as exc:
                            failed_formats.append(extension)
                            message = (
                                str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
                            )
                            logger.error("{} 验证失败：{}", extension.upper(), message)
            if filenames and not failed_formats:
                await _check_private_object(next(iter(filenames)))
        finally:
            # 超时或调用方取消时，共享转换仍可能在运行；先收尾，避免清理完又上传副本。
            await app.state.resumes.preview.aclose()
            await _cleanup(storage, user_ids, department_id, filenames, tasks)
    if failed_formats:
        raise AssertionError(f"未通过的格式：{', '.join(failed_formats)}")
    logger.info("{} 上传、读取、权限及真实 OCR 检查全部通过", "、".join(formats).upper())


if __name__ == "__main__":
    logger.add(sys.stderr, format="{time:HH:mm:ss} | {level} | {message}", level="INFO")
    parser = argparse.ArgumentParser(
        description="使用合成简历验证真实 OSS 和 OCR，结束后清理测试数据"
    )
    parser.add_argument(
        "--formats",
        nargs="+",
        choices=("pdf", "docx"),
        default=["pdf", "docx"],
        help="只重测指定格式，默认同时验证 PDF 和 DOCX",
    )
    try:
        asyncio.run(
            main(parser.parse_args().formats),
            loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None,
        )
    except Exception as exc:
        # 云 SDK 原始异常可能包含签名和请求信息，终端只输出类型；业务断言由阶段日志解释。
        logger.error("OSS 实连检查未通过（{}）", type(exc).__name__)
        sys.exit(1)
