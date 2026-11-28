"""
@Time : 2026/11/03 16:22
@Author : yuxin
@description : 管理 API 或邮件进程的 Redis 连接及招聘业务缓存。
@highlights : 短期业务操作借用本进程的连接池，授权状态使用原子操作消费。
@problem : 每个事件循环应独立进入一次上下文。
"""

import secrets
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime

from schemas.common.cache_schema import DingTalkTokenInfoSchema, InviteInfoSchema, TaskInfoSchema
from settings import settings
from utils.cache.redis_util import RedisUtil


def redis_lifespan() -> RedisUtil:
    """提供使用当前部署配置的 Redis 上下文。

    Returns:
        由 Web 或邮件进程通过 async with 管理的 Redis 工具实例。
    """
    return RedisUtil(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        username=settings.REDIS_USERNAME,
        password=settings.REDIS_PASSWORD.get_secret_value() if settings.REDIS_PASSWORD else None,
        db=settings.REDIS_DB,
        max_connections=settings.REDIS_POOL_SIZE,
        connect_timeout=settings.REDIS_CONNECT_TIMEOUT,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
    )


class HRCache:
    """管理注册邀请、钉钉凭据、简历解析任务和面试发送预留信息。"""

    # 旧邀请没有消费记录，无法判定是否曾用来注册已删除的账号。
    invite_prefix = "registration:invite:"
    dingtalk_prefix = "dingtalk:"
    task_prefix = "resume:parse:"

    def __init__(self, redis: RedisUtil) -> None:
        self._redis = redis

    async def allow_public_application(self, source: str) -> bool:
        """按服务端识别的来源限制公开上传次数，窗口从第一次请求起持续一小时。"""
        count = await self._redis.increment_with_expiry(f"careers:submit:{source}", 3600)
        return count <= settings.PUBLIC_APPLICATIONS_PER_HOUR

    @staticmethod
    def _proposal_key(candidate_id: str, proposed_iso: str) -> str:
        return f"interview:proposal:{candidate_id}:{proposed_iso}"

    async def reserve_proposal(self, candidate_id: str, proposed_iso: str) -> bool:
        """按投递与建议时段原子预留七天发送窗口，重复邀请返回 False。"""
        return await self._redis.set_if_absent(
            self._proposal_key(candidate_id, proposed_iso), "sending", ex=7 * 86400
        )

    async def release_proposal(self, candidate_id: str, proposed_iso: str) -> None:
        """在邮件明确未投递时释放相应时段，使该投递可再次发送邀请。"""
        await self._redis.delete(self._proposal_key(candidate_id, proposed_iso))

    async def set_invite_info(self, invite_info: InviteInfoSchema) -> None:
        """按被邀请人邮箱保存注册邀请，在配置的时间后过期。"""
        await self._redis.set(
            f"{self.invite_prefix}{invite_info.email}",
            invite_info.model_dump_json(),
            ex=settings.INVITE_CODE_EXPIRE,
        )

    async def get_invite_info(self, email: str) -> InviteInfoSchema | None:
        """读取指定邮箱的注册邀请；邀请无效或过期时返回 None。"""
        data = await self._redis.get(f"{self.invite_prefix}{email}")
        return InviteInfoSchema.model_validate_json(data) if data else None

    async def consume_invite(self, invitation: InviteInfoSchema) -> bool:
        """只消费注册请求已校验的邀请，保留管理员刚为同一邮箱签发的新邀请。"""
        return await self._redis.delete_if_value(
            f"{self.invite_prefix}{invitation.email}", invitation.model_dump_json()
        )

    async def issue_oauth_state(self, user_id: str) -> str:
        """为当前员工生成短期钉钉授权凭据，返回供回调使用的随机值。"""
        state = secrets.token_urlsafe(32)
        await self._redis.set(f"dingtalk:state:{state}", user_id, ex=600)
        return state

    async def consume_oauth_state(self, state: str) -> str | None:
        """原子取出并删除凭据对应的员工 ID，过期或重复回调返回 None。"""
        return await self._redis.get_delete(f"dingtalk:state:{state}")

    async def set_dingtalk_info(self, dingtalk_info: DingTalkTokenInfoSchema) -> None:
        """将指定员工的钉钉令牌缓存 29 天。"""
        await self._redis.set(
            f"{self.dingtalk_prefix}{dingtalk_info.user_id}",
            dingtalk_info.model_dump_json(),
            ex=60 * 60 * 24 * 29,
        )

    def dingtalk_token_lock(self, user_id: str) -> AbstractAsyncContextManager[None]:
        """串行化同一员工的授权绑定和刷新，Web 和邮件进程共用同一把锁。"""
        return self._redis.lock(
            f"dingtalk:token-lock:{user_id}", timeout=settings.DINGTALK_TOKEN_TIMEOUT
        )

    async def get_dingtalk_info(self, user_id: str) -> DingTalkTokenInfoSchema | None:
        """按员工 ID 读取钉钉令牌；未绑定或已过期时返回 None。"""
        data = await self._redis.get(f"{self.dingtalk_prefix}{user_id}")
        return DingTalkTokenInfoSchema.model_validate_json(data) if data else None

    async def set_task_info(self, task_info: TaskInfoSchema) -> None:
        """将指定简历解析任务的状态和结果保留一小时。"""
        await self._redis.set(
            f"{self.task_prefix}{task_info.task_id}", task_info.model_dump_json(), ex=60 * 60
        )

    async def get_task_info(self, task_id: str) -> TaskInfoSchema | None:
        """按任务 ID 读取解析进度；过期或不存在时返回 None。"""
        data = await self._redis.get(f"{self.task_prefix}{task_id}")
        if not data:
            return None
        task = TaskInfoSchema.model_validate_json(data)
        # 只在读取时推导超时，避免查询请求把刚完成的结果覆盖成失败。
        if task.status == "running" and task.deadline <= datetime.now(UTC):
            task.status = "failed"
            task.error = "解析任务已中断或超时，请重新解析"
        return task
