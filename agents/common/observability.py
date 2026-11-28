"""
@Time : 2026/11/14 10:00
@Author : yuxin
@description : 为招聘对话与邮件协商提供统一的运行日志。
@highlights : 按业务标识记录耗时和退出原因，不记录简历、邮件正文或模型内容。
@problem : 日志中的完成只表示调用结束，业务结果应读取数据库。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter

from loguru import logger


@contextmanager
def agent_run(agent: str, reference: str) -> Iterator[None]:
    """记录一次 Agent 调用的完整生命周期，并原样传播异常和取消。"""
    started = perf_counter()
    logger.info("Agent {} 开始，业务标识 {}", agent, reference)
    try:
        yield
    except BaseException as exc:
        logger.warning(
            "Agent {} 中断，业务标识 {}，原因 {}，耗时 {:.3f}s",
            agent,
            reference,
            type(exc).__name__,
            perf_counter() - started,
        )
        raise
    else:
        logger.info(
            "Agent {} 调用完成，业务标识 {}，耗时 {:.3f}s",
            agent,
            reference,
            perf_counter() - started,
        )
