"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义简历上传、Word 预览及 OCR 识别的模型与资源约束。
@highlights : 集中管理文件大小、预览并发、转换等待及识别超时。
@problem : Word 转换仍需本机安装项目支持的转换器。
"""

from pydantic import BaseModel, Field

from settings.common.llm import LLMProvider


class ResumeSettings(BaseModel):
    """简历处理的模型选择、文件容量与执行时限。"""

    RESUME_PARSE_TIMEOUT: float = Field(
        300,
        gt=0,
        le=1800,
        description="简历解析完整任务的总时限，单位：秒；中断或超时允许手动重新解析",
    )

    RESUME_MAX_BYTES: int = Field(
        20 * 1024 * 1024, gt=0, description="简历原件上传、下载与解析的文件大小上限，单位：字节"
    )
    DOCX_CONVERSION_TIMEOUT: int = Field(
        30, ge=0, description="Word（.doc/.docx）上传时转换为 PDF 的等待上限，单位：秒；0 表示禁用"
    )
    RESUME_CONVERTED_PDF_MAX_BYTES: int = Field(
        40 * 1024 * 1024, gt=0, description="Word 转换后统一保存的 PDF 文件大小上限，单位：字节"
    )
    RESUME_OCR_MODEL: str = Field(
        "qwen3.5-ocr", description="从扫描简历页面提取文字的百炼 OCR 模型名称"
    )
    RESUME_OCR_MODEL_PROVIDER: LLMProvider = Field("dashscope", description="简历 OCR 模型供应商")
    RESUME_OCR_TIMEOUT: float = Field(
        180, gt=0, description="单次扫描页面 OCR 的超时，单位：秒"
    )
    RESUME_FIELD_MODEL: str = Field(
        "qwen3.6-plus", description="根据简历文字提取结构化候选人字段的模型名称"
    )
    RESUME_FIELD_MODEL_PROVIDER: LLMProvider = Field(
        "dashscope", description="结构化简历字段模型供应商"
    )
    RESUME_FIELD_TIMEOUT: float = Field(
        120, gt=0, description="整份简历结构化字段提取的超时，单位：秒"
    )
