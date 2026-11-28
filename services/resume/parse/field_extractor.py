"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历字段结构化提取。
@description : 将 PDF 文本和 OCR 转写结果交给 LLM，提取候选人结构化字段。
@highlights : OCR 与字段提取分离，解析阶段保留模型识别出的候选人信息。
@problem : 模型无法理解模糊或缺失的原文时，字段可能为空，需要人工核对。
"""

import httpx
from langchain_core.language_models import LanguageModelInput
from langchain_core.runnables import Runnable

from agents.common.chat_models import create_structured_model
from schemas.candidate.assessment_schema import AgentCandidateSchema
from settings import settings

from .errors import ResumeParseModelError

_FIELD_PROMPT = """请根据下面的简历原文提取候选人信息。
姓名、邮箱、电话、教育经历这些必须严谨，不能猜测，必须使用简历中的信息，不清楚的填null。
工作经历、项目经历、技能、自我评价和其他信息这些可以适当根据简历内容填充，多个经历按原文顺序整理成纯文本，无法确定的字段填写 null。
"""


class FieldExtractor:
    """使用结构化 LLM 从简历文本中提取候选人字段。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._model: Runnable[LanguageModelInput, AgentCandidateSchema] = create_structured_model(
            settings.RESUME_FIELD_MODEL,
            client,
            provider=settings.RESUME_FIELD_MODEL_PROVIDER,
            schema=AgentCandidateSchema,
            timeout=settings.RESUME_FIELD_TIMEOUT,
        )

    async def extract(self, text: str) -> AgentCandidateSchema:
        """根据统一简历文本返回结构化候选人字段。"""
        try:
            return await self._model.ainvoke(
                [
                    {"role": "system", "content": _FIELD_PROMPT},
                    {"role": "user", "content": text},
                ]
            )
        except (TimeoutError, httpx.HTTPError, ValueError) as exc:
            raise ResumeParseModelError("简历字段结构化提取失败") from exc
