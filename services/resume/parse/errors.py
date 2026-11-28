"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 简历解析异常。
@description : 定义 PDF 内容提取、OCR 和结构化解析使用的异常类型。
@highlights : Worker 可根据异常类型决定重试或直接结束任务。
@problem : 不在异常中携带原始简历内容或供应商私密响应。
"""


class ResumeParseError(ValueError):
    """表示简历文件或解析结果无法继续处理。"""


class ResumeParseModelError(RuntimeError):
    """表示 OCR 或结构化模型调用失败。"""
