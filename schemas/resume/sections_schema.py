"""
@Time : 2026/11/10 14:00
@Author : yuxin
@description : 统一简历正文栏目的纯文本格式。
@highlights : OCR、投递创建和历史记录读取共用一个转换入口，保留原始条目顺序。
@problem : 无明确栏目依据的内容保留在来源字段。
"""

import json
import re

from pydantic import BaseModel, Field, model_validator

_HEADINGS = {
    "工作经历": "work_experience",
    "实习经历": "work_experience",
    "工作经验": "work_experience",
    "项目经历": "project_experience",
    "项目经验": "project_experience",
    "教育经历": "education_experience",
    "教育背景": "education_experience",
    "专业技能": "skills",
    "技能": "skills",
    "自我评价": "self_evaluation",
    "荣誉奖项": "other_information",
    "其他信息": "other_information",
}
_SECTIONS = tuple(dict.fromkeys(_HEADINGS.values()))
_DECODER = json.JSONDecoder()


def _legacy_entries(text: str) -> list | None:
    """读取连续的 OCR 对象或数组；普通正文、代码示例和损坏的片段保留原文。"""
    if not text.startswith(("{", "[")):
        return None
    entries = []
    pos = 0
    try:
        while pos < len(text):
            chunk, pos = _DECODER.raw_decode(text, pos)
            entries.extend(chunk if isinstance(chunk, list) else [chunk])
            while pos < len(text) and text[pos].isspace():
                pos += 1
    except (ValueError, RecursionError):
        return None
    if any(isinstance(item, dict) and ("经历标题" in item or "详情" in item) for item in entries):
        return entries
    return None


def _plain(value: object) -> str:
    """把 OCR 条目的值转为文本；未知键保留名称，避免遗漏学校、公司或时间等信息。"""
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            body = _plain(item)
            if body:
                lines.append(body if key in ("经历标题", "详情") else f"{key}：{body}")
        return "\n".join(dict.fromkeys(lines))
    if isinstance(value, list):
        return "\n".join(filter(None, map(_plain, value)))
    return "" if value is None else str(value).strip()


def _entries(value: object) -> list:
    """解开 OCR 列表和历史序列化文本，同时保留手工填写的段落和换行。"""
    if isinstance(value, list):
        entries = []
        for item in value:
            records = _legacy_entries(item.strip()) if isinstance(item, str) else None
            entries.extend(records or [item])
        return entries
    if isinstance(value, str):
        records = _legacy_entries(value.strip())
        if records is not None:
            return records
        # 旧版也可能把普通文本和对象混排，每个列表元素占一行。
        if '"经历标题"' in value or '"详情"' in value:
            rows = [_legacy_entries(line.strip()) for line in value.splitlines()]
            if any(rows):
                return [
                    item for line, row in zip(value.splitlines(), rows) for item in (row or [line])
                ]
    return [value]


class ResumeSectionsSchema(BaseModel):
    """表示候选人正文各栏目的统一接口结构。"""

    highest_education: str | None = Field(
        None, max_length=100, description="简历中明确记载的最高学历，缺失时留空"
    )
    work_experience: str | None = Field(None, description="候选人的任职与实习经历")
    project_experience: str | None = Field(None, description="候选人项目经历")
    education_experience: str | None = Field(None, description="候选人教育经历")
    skills: str | None = Field(None, description="候选人技能")
    self_evaluation: str | None = Field(None, description="候选人自我评价")
    other_information: str | None = Field(None, description="候选人其他信息")

    @model_validator(mode="before")
    @classmethod
    def normalize_sections(cls, data: object) -> object:
        """按明确的栏目标题整理 OCR 条目；只在读取结果中修整旧数据，不修改 ORM 对象。"""
        get = data.get if isinstance(data, dict) else lambda key: getattr(data, key, None)
        sections = {key: get(key) for key in _SECTIONS}
        blocks: dict[str, list[str]] = {key: [] for key in sections}
        changed = False
        for source, value in sections.items():
            target = source
            entries = _entries(value)
            if isinstance(value, (str, type(None))) and entries == [value]:
                if value:
                    blocks[source].append(value)
                continue
            changed = True
            for index, item in enumerate(entries):
                if isinstance(item, dict):
                    title = _plain(item.get("经历标题")).rstrip("：:").strip()
                    detail = _plain(item.get("详情"))
                    if title in _HEADINGS:
                        target = _HEADINGS[title]
                        if title != "荣誉奖项":
                            item = {k: v for k, v in item.items() if k != "经历标题"}
                    elif source == "work_experience" and re.search(
                        r"(大学|学院).*(本科|学士|硕士|博士|大专)", title
                    ):
                        if re.fullmatch(r"\d{4}\s*[-—–至]\s*(?:\d{4}|至今)", detail):
                            text = _plain(item)
                            if text:
                                blocks["education_experience"].append(text)
                            continue
                    elif (
                        source == "work_experience"
                        and index == 0
                        and "@" in detail
                        and re.match(r"1\d{10}\b", detail)
                    ):
                        # 带完整联系方式的求职抬头保留在其他信息，不覆盖已校验的邮箱和电话。
                        blocks["other_information"].append(_plain(item))
                        continue
                text = _plain(item)
                if text:
                    blocks[target].append(text)
        if not changed:
            return data
        result = (
            dict(data)
            if isinstance(data, dict)
            else {key: getattr(data, key) for key in cls.model_fields if hasattr(data, key)}
        )
        for key, parts in blocks.items():
            separator = "\n" if key == "skills" else "\n\n"
            result[key] = separator.join(parts) or None
        return result
