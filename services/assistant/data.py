"""
@Time : 2026/11/06 14:00
@Author : yuxin
@module : 招聘助手数据服务
@description : 为 MCP 提供当前 HR 授权范围内的招聘数据与操作建议。
@highlights : 校验候选人分页游标和投递权限，Redis 仅缓存同轮忙闲结果。
@problem : 分页不是跨请求的一致性快照；单轮仍受工具预算约束，部分结果不能宣称为全库排名。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from base64 import b64decode, urlsafe_b64encode
from datetime import datetime
from typing import TYPE_CHECKING

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from models.candidate.model import CandidateModel, CandidateStatusEnum
from models.organization.position import PositionModel
from models.user.model import UserModel, UserStatus
from repositories.candidate.repository import CandidateRepo
from repositories.organization.position import PositionRepo
from repositories.user.repository import UserRepo
from schemas.assistant.assistant_schema import ActionDraft
from services.interview.progress import get_interview_progress
from settings import settings

if TYPE_CHECKING:
    from services.assistant.service import AssistantService


class _CandidateSearchCursor(BaseModel):
    """保存候选人查询的末行位置和查询指纹。"""

    model_config = ConfigDict(extra="forbid")
    created_at: datetime
    candidate_id: str = Field(min_length=1, max_length=100)
    query_key: str


async def assistant_actor(
    session: AsyncSession, actor_id: str, *, for_share: bool = False
) -> UserModel:
    """读取在职 HR 或管理员及其管辖部门。

    Args:
        session: 当前业务事务。
        actor_id: 成员 ID。
        for_share: 是否持有成员共享锁直至事务结束。

    Returns:
        有权使用招聘助手的成员。

    Raises:
        HTTPException: 成员已停用或没有助手权限。
    """
    actor = await UserRepo(session).get_by_id(actor_id, for_share=for_share)
    if not actor or actor.status != UserStatus.ACTIVE or not (actor.is_hr or actor.is_superuser):
        raise HTTPException(403, "招聘助手仅限在职 HR 和管理员使用")
    return actor


def assistant_user_key(actor: UserModel) -> str:
    """生成投递分页游标绑定的部门范围指纹。"""
    scope = (
        "admin" if actor.is_superuser else ",".join(sorted(d.id for d in actor.managed_departments))
    )
    return hashlib.sha256(scope.encode()).hexdigest()


class AssistantDataService:
    """为招聘助手工具提供当前用户可访问的岗位、候选人和面试数据。"""

    def __init__(
        self, service: AssistantService, actor_id: str, conversation_id: str, run_token: str
    ):
        self.service = service
        self.actor_id = actor_id
        self.conversation_id = conversation_id
        self.run_token = run_token
        self.cards: dict[str, dict] = {}
        self.candidate_searches: dict[str, dict[str, object]] = {}
        self.plan_id: str | None = None
        self.calls = 0
        self._preparing_plan = asyncio.Lock()
        self.handlers = {
            "find_positions": self.find_positions,
            "search_candidates": self.search_candidates,
            "get_candidates": self.get_candidates,
            "get_interview_slots": self.get_interview_slots,
            "make_action_plan": self.make_action_plan,
        }

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        """按 MCP 后端契约执行白名单业务工具。

        Args:
            name: 已注册的招聘业务工具名称。
            arguments: 工具业务参数，操作者身份固定来自本轮上下文。

        Returns:
            工具结果；预算耗尽、工具未知或参数无效时返回安全的 error 信息。
        """
        self.calls += 1
        if self.calls > settings.ASSISTANT_MAX_TOOL_CALLS:
            return {"error": "本轮工具调用已达到上限，请汇总已取得的信息"}

        handler = self.handlers.get(name)
        if handler is None:
            return {"error": "不支持该工具"}
        try:
            return await handler(**arguments)
        except HTTPException as exc:
            return {"error": str(exc.detail)}
        except (ValidationError, ValueError, TypeError):
            return {
                "error": "参数无效，请检查投递编号、状态、分页大小、原查询游标、动作类型和含时区的具体时间"
            }

    @staticmethod
    def _read_candidate_cursor(cursor: str, query_key: str) -> _CandidateSearchCursor:
        """解析有长度上限的游标；格式、查询范围或无时区排序时间不符时抛出 ValueError。"""
        # 检查输入类型和长度
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
            raise ValueError("候选人游标无效")
        # 解码并校验字段
        result = _CandidateSearchCursor.model_validate_json(
            b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True),
        )
        if result.query_key != query_key or result.created_at.tzinfo is not None:
            raise ValueError("候选人游标与查询范围不符")
        return result

    @staticmethod
    def _position(position: PositionModel) -> dict:
        """按配置裁剪岗位要求，并明确告知工具调用方是否省略了内容。"""
        requirements = position.requirements or ""
        limit = settings.ASSISTANT_POSITION_REQUIREMENTS_MAX_CHARS
        return {
            "id": position.id,
            "title": position.title,
            "requirements": requirements[:limit],
            "content_truncated": len(requirements) > limit,
            "department_id": position.department_id,
        }

    def _candidate(self, candidate: CandidateModel, *, need_details: bool = False) -> dict:
        """整理候选人摘要，按需附加限长履历和岗位详情，并记录简要卡片。"""
        card = {
            "id": candidate.id,
            "name": candidate.name,
            "position_title": candidate.position.title,
            "status": candidate.status.value,
        }
        self.cards[candidate.id] = card
        result = {**card, "position_id": candidate.position_id}
        if need_details:
            fields = ("skills", "work_experience", "project_experience", "education_experience")
            limit = settings.ASSISTANT_CANDIDATE_FIELD_MAX_CHARS
            result.update({key: (getattr(candidate, key) or "")[:limit] for key in fields})
            result["content_truncated"] = any(
                len(getattr(candidate, key) or "") > limit for key in fields
            )
            result["position"] = self._position(candidate.position)
        return result

    async def find_positions(self, query: str = "") -> dict:
        """返回当前部门范围内匹配岗位的有限列表。"""
        limit = settings.ASSISTANT_POSITION_SEARCH_LIMIT
        async with self.service.sessions.begin() as session:
            actor = await assistant_actor(session, self.actor_id)
            positions = await PositionRepo(session).search_managed(actor, query[:200], limit)
            return {"positions": [self._position(p) for p in positions], "limit": limit}

    async def search_candidates(
        self,
        position_id: str | None = None,
        status: CandidateStatusEnum | str | None = None,
        keyword: str = "",
        cursor: str | None = None,
        page_size: int | None = None,
    ) -> dict:
        """按授权条件读取一页候选人及总数，返回续查游标；无效分页参数抛出 ValueError。"""
        limit = settings.ASSISTANT_CANDIDATE_PAGE_SIZE if page_size is None else page_size
        if type(limit) is not int or not 1 <= limit <= settings.ASSISTANT_CANDIDATE_PAGE_SIZE:
            raise ValueError("候选人分页大小无效")
        keyword = keyword[:100].lower()
        async with self.service.sessions.begin() as session:
            actor = await assistant_actor(session, self.actor_id)
            filters = {"position_id": position_id, "status": status, "keyword": keyword}
            query_key = hashlib.sha256(
                json.dumps(
                    [self.actor_id, assistant_user_key(actor), filters],
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            after = self._read_candidate_cursor(cursor, query_key) if cursor is not None else None
            rows, total = await CandidateRepo(session).search_after(
                actor,
                position_id=position_id,
                status=CandidateStatusEnum(status) if status else None,
                keyword=keyword,
                after=(after.created_at, after.candidate_id) if after else None,
                limit=limit + 1,
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = None
            if has_more:
                last = rows[-1]
                next_cursor = urlsafe_b64encode(
                    _CandidateSearchCursor(
                        created_at=last.created_at,
                        candidate_id=last.id,
                        query_key=query_key,
                    )
                    .model_dump_json()
                    .encode("utf-8")
                ).decode("ascii")
            # 每种筛选条件只保存最近一次续查位置，支持下一轮“继续查看”，不保存整份履历。
            self.candidate_searches[query_key] = {
                **filters,
                "cursor": cursor,
                "page_size": limit,
                "total": total,
                "returned": len(rows),
                "has_more": has_more,
                "next_cursor": next_cursor,
            }
            return {
                "candidates": [self._candidate(c) for c in rows],
                "total": total,
                "limit": limit,
                "returned": len(rows),
                "has_more": has_more,
                "next_cursor": next_cursor,
                "truncated": cursor is not None or has_more,
            }

    async def get_candidates(self, candidate_ids: list[str]) -> dict:
        """批量读取有权限的投递；任一对象不存在或无权限时不返回部分详情。"""
        ids = list(dict.fromkeys(candidate_ids))
        if not ids or len(ids) > settings.ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE:
            raise ValueError("候选人详情批次超限，请分批读取")
        async with self.service.sessions.begin() as session:
            actor = await assistant_actor(session, self.actor_id)
            rows = await CandidateRepo(session).get_visible_by_ids(actor, ids)
            if len(rows) != len(ids):
                raise HTTPException(404, "部分投递不存在或不在授权范围内")
            progress = await get_interview_progress(session, actor, ids)
            return {
                "candidates": [
                    {
                        **self._candidate(c, need_details=True),
                        "interview_progress": progress[c.id].model_dump(mode="json"),
                    }
                    for c in rows
                ]
            }

    async def get_interview_slots(self, candidate_id: str) -> dict:
        """查询已授权投递对应面试官的忙闲，并登记可用时间。"""
        async with self.service.sessions.begin() as session:
            actor = await assistant_actor(session, self.actor_id)
            interviewer_id = await CandidateRepo(session).get_visible_interviewer_id(
                actor, candidate_id
            )
            if not interviewer_id:
                raise HTTPException(404, "投递不存在")
        key = f"assistant:slots:{self.actor_id}:{self.run_token}:{interviewer_id}"
        try:
            cached = await self.service.redis.get(key)
            if cached:
                return {**json.loads(cached), "candidate_id": candidate_id}
        except (RedisError, ValueError):
            pass  # 缓存不可用时直接读日历，权限检查仍在缓存之前。
        slots = await self.service.interviews.available_times(interviewer_id)
        result = {
            "candidate_id": candidate_id,
            "timezone": "Asia/Shanghai",
            "slots": slots,
            "note": "仅为当前空闲快照，发送邀请不代表占用时段；确认日程时重新检查",
        }
        try:
            await self.service.redis.set(
                key, json.dumps(result, ensure_ascii=False), ex=settings.ASSISTANT_CACHE_TTL
            )
        except RedisError:
            pass
        return result

    async def make_action_plan(self, actions: list[dict]) -> dict:
        """校验并保存待执行清单，始终不执行发信、预约或状态变更。"""
        # 同轮多个专家可能同时调用；检查与保存需串行，防止互相取消已返回的清单。
        async with self._preparing_plan:
            if self.plan_id:
                return {"plan_id": self.plan_id, "note": "本轮已经生成清单，请用户查看后确认或取消"}
            if not actions or len(actions) > settings.ASSISTANT_MAX_ACTIONS:
                raise ValueError("动作数量超限")
            drafts = [ActionDraft.model_validate(action) for action in actions]
            plan = await self.service.create_plan(
                self.actor_id, self.conversation_id, drafts, run_token=self.run_token
            )
            self.plan_id = plan["id"]
            return {"plan": plan, "note": "仅已生成待执行清单，尚未执行；必须由 HR 点击执行按钮"}
