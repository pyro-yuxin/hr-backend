"""
@Time : 2026/11/19 11:16
@Author : yuxin
@description : 提取招聘主助手与专家图的最终公开答复。
@highlights : 只读取最后一条 AI 消息的正文，空答复使用统一提示。
@problem : 无
"""
from langchain_core.messages import AIMessage


def final_agent_text(result: dict[str, object]) -> str:
    """提取助手图最终答复中可向用户展示的正文。

    Args:
        result: 含 messages 消息列表的图运行结果。

    Returns:
        最后一条 AI 消息的正文。缺少有效答复时返回引导用户补充信息的提示。
    """
    messages = result.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[-1], AIMessage):
        text = messages[-1].text.strip()
        if text:
            return text
    return "本次未形成完整结论，请补充信息或缩小处理范围后重试。"
