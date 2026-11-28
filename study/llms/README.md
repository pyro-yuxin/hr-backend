# 多供应商结构化输出

这套代码只负责最终结构化输出，业务调用方不需要读取 OpenAI、Claude 或百炼的原始响应字段。

```python
from pydantic import BaseModel

from study.llms import StructuredLLMClient, StructuredModelConfig


class CandidateScore(BaseModel):
    overall_score: int
    summary: str


async with StructuredLLMClient(
    StructuredModelConfig(
        provider="openai",
        model="gpt-4.1-mini",
        base_url="https://api.openai.com/v1",
        api_key="your-api-key",
        system_prompt="你只能返回符合 CandidateScore 的结构化结果。",
    )
) as client:
    result = await client.ainvoke(CandidateScore, "请输出候选人评分")
    assert isinstance(result, CandidateScore)
```

同一个 `StructuredLLMClient` 可以多次调用，也可以缓存多个 Schema 对应的结构化模型。切换百炼或 Claude 时，只需更换 `provider`、`model`、`base_url` 和 `api_key`。配置了 `system_prompt` 后，`ainvoke` 会自动把它和用户消息一起传给模型。

百炼使用 OpenAI 兼容接口，结构化模式使用 JSON。OpenAI 使用 JSON Schema。Claude 使用工具调用承载结构化 Schema。
