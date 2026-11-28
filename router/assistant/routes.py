"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 招聘助手接口
@description : 提供 HR 招聘助手会话、消息和操作清单执行接口。
@highlights : 当前用户来自鉴权依赖；执行入口独立于模型和 MCP 工具。
@problem : 模型回复及批量执行受配置的整体时限限制。
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from loguru import logger

from dependencies.assistant.services import get_assistant_service
from dependencies.user.auth import get_hr_or_super_user
from models.user.model import UserModel
from schemas.assistant.assistant_schema import (
    AssistantMessageInput,
    PlanVersion,
    RenameConversation,
)
from services.assistant.service import AssistantService

router = APIRouter(prefix="/assistant", tags=["招聘助手"])




@router.get("/conversations",description="查询当前用户会话列表")
async def conversations(
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """返回当前 HR 自己的会话列表。"""
    return {"conversations": await service.list_conversations(user.id)}


@router.post("/conversations",description="创建新会话")
async def create_conversation(
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """创建当前 HR 的独立对话。"""
    return {"conversation": await service.create_conversation(user.id)}


@router.get("/conversations/{conversation_id}",description="获取本人单条会话记录")
async def conversation(
    conversation_id: str,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """读取本人会话及清单。"""
    return {"conversation": await service.get_conversation(user.id, conversation_id)}


@router.patch("/conversations/{conversation_id}", summary="重命名本人的对话")
async def rename_conversation(
    conversation_id: str,
    data: RenameConversation,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
) -> dict:
    """按当前账号与可见范围修改标题，返回更新后的会话摘要。"""
    return {"conversation": await service.rename_conversation(user.id, conversation_id, data.title)}


@router.delete("/conversations/{conversation_id}", summary="删除本人的单条对话")
async def delete_conversation(
    conversation_id: str,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
) -> dict[str, str]:
    """删除本人会话，重复请求安全；处理中的会话由服务返回冲突提示。"""
    await service.delete_conversation(user.id, conversation_id)
    return {"result": "success"}


async def _stream_message(
    service: AssistantService, actor_id: str, conversation_id: str, content: str
) -> AsyncIterator[str]:
    """发送本轮 SSE 事件；断开连接时取消生产任务并等待会话租约释放。"""
    # step1 : 每个请求独享一个单槽队列，慢客户端会让本轮生产任务等待。
    events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=1)

    async def send_text(text: str) -> None:
        if text:
            await events.put(("delta", {"text": text}))

    async def send_progress(stage: str) -> None:
        await events.put(("progress", {"stage": stage}))

    async def produce() -> None:
        """ 生产消息：调用大模型流式输出内容，并在内部把输出块放入异步队列，前端fetch拉取内容 """
        try:
            detail = await service.message(
                actor_id, conversation_id, content, on_text=send_text, on_progress=send_progress
            )
            await events.put(("done", {"conversation": detail}))
        except HTTPException as exc:
            await events.put(("error", {"status": exc.status_code, "detail": exc.detail}))
        except Exception as exc:
            logger.warning("助手回复流异常（{}）", type(exc).__name__)
            await events.put(
                ("error", {"status": 500, "detail": "未能读取完整对话，请刷新核对。"})
            )

    # step2 : 用空行结束每个 SSE 事件，空闲期间发送注释心跳。
    task = asyncio.create_task(produce())
    try:
        while True:
            try:
                event, data = await asyncio.wait_for(events.get(), timeout=10)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            if event in ("done", "error"):
                break
    finally:
        # step3 : 由同一个生产任务退出 MCP 上下文并清理租约。
        task.cancel()
        with CancelScope(shield=True), suppress(asyncio.CancelledError):
            await task


@router.post(
    "/conversations/{conversation_id}/messages",
    description="招聘助手单轮问答；Accept: text/event-stream 时逐事件返回。",
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def message(
    request: Request,
    conversation_id: str,
    data: AssistantMessageInput,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """调用招聘助手生成回复和建议，绝不直接执行清单。"""
    if "text/event-stream" in request.headers.get("accept", ""):
        return StreamingResponse(
            _stream_message(service, user.id, conversation_id, data.content),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    return {"conversation": await service.message(user.id, conversation_id, data.content)}



@router.post("/plans/{plan_id}/execute")
async def execute(
    plan_id: str,
    data: PlanVersion,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """执行指定版本的服务端快照，不允许在请求中替换操作内容。"""
    return {"plan": await service.execute_plan(user.id, plan_id, data.version)}


@router.post("/plans/{plan_id}/cancel",description="取消操作清单计划执行")
async def cancel(
    plan_id: str,
    data: PlanVersion,
    service: AssistantService = Depends(get_assistant_service),
    user: UserModel = Depends(get_hr_or_super_user),
):
    """取消尚未执行的指定清单。"""
    return {"plan": await service.cancel_plan(user.id, plan_id, data.version)}
