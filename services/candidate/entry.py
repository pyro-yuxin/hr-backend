"""
@Time : 2026/11/11 21:53
@Author : yuxin
@description : 验证 HR 录入投递的岗位及简历权限，并幂等保存候选人资料。
@highlights : 操作者与提交编号确定投递主键，使用原始表单摘要区分重试与内容冲突。
@problem : 旧客户端未提供提交编号时，以同一员工选择的岗位与上传简历确定一次录入。
"""

import hashlib
import json
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.organization.position import PositionModel, RecruitmentStatusEnum
from models.user.model import UserModel, UserStatus
from repositories.candidate.repository import CandidateRepo, ResumeRepo
from repositories.organization.position import PositionRepo
from repositories.user.repository import UserRepo
from schemas.candidate.candidate_schema import CandidateCreateSchema
from services.organization.positions import PositionService


async def _get_accessible_position(
    session: AsyncSession, actor_id: str, position_id: str
) -> tuple[UserModel, PositionModel]:
    """重新读取并锁定操作者和岗位，确认在职 HR 有权管理该岗位。"""
    # 与职位维护操作采用相同锁序，权限撤销与本次提交或回执读取互斥。
    position = await PositionRepo(session).get_by_id(position_id, for_share=True)
    actor = await UserRepo(session).get_by_id(actor_id, for_share=True)
    if (
        actor is None
        or actor.status != UserStatus.ACTIVE
        or not (actor.is_superuser or actor.is_hr)
    ):
        raise HTTPException(403, "录入投递需要在职 HR 或管理员权限")
    if not position or not PositionService.can_manage(actor, position.department_id):
        raise HTTPException(404, "职位不存在")
    return actor, position


async def _has_submission(session: AsyncSession, candidate_id: str, fingerprint: str) -> bool:
    """核对已入库投递的初始表单，完全相同返回 True，编号重用于其他内容时返回 409。"""
    saved = await CandidateRepo(session).get_submission_fingerprint(candidate_id)
    if saved is None:
        return False
    if saved != fingerprint:
        raise HTTPException(409, "该次投递已保存，内容与本次提交不同，请到候选人列表核对或编辑")
    return True


async def save_internal_application(
    session: AsyncSession,
    user: UserModel,
    data: CandidateCreateSchema,
) -> None:
    """按员工可见范围保存投递及待评分状态，相同请求重试时直接返回。

    使用调用方的会话执行短事务。无权或资源缺失时返回 404，职位已关闭或提交内容冲突时返回 409。
    """
    actor_id = user.id
    identity = (
        [actor_id, str(data.submission_id)]
        if data.submission_id
        else [actor_id, data.position_id, data.resume_id]
    )
    candidate_id = "staff-" + str(uuid5(NAMESPACE_URL, json.dumps(identity, ensure_ascii=False)))
    initial = data.model_dump(mode="json", exclude={"submission_id"}, exclude_defaults=True)
    encoded = json.dumps(
        initial, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    try:
        async with session.begin():
            # step1 : 锁定岗位和操作者，确认 HR 权限及岗位仍在可见范围内。
            actor, position = await _get_accessible_position(session, actor_id, data.position_id)
            # step2 : 先核对幂等回执，响应丢失后即使岗位已关闭也仍可确认此前投递成功。
            if await _has_submission(session, candidate_id, fingerprint):
                return
            if position.recruitment_status != RecruitmentStatusEnum.OPEN:
                raise HTTPException(409, "该职位已关闭招聘或已截止，请选择开放中的职位")
            if not await ResumeRepo(session).get_visible(actor, resume_id=data.resume_id):
                raise HTTPException(404, "简历不存在")
            # step3 : 在同一事务内保存投递和待评分状态，提交后才对后台队列可见。
            await CandidateRepo(session).create_candidate(
                {
                    **data.model_dump(exclude={"submission_id"}),
                    "creator_id": actor_id,
                    "id": candidate_id,
                    "submission_fingerprint": fingerprint,
                }
            )
    except IntegrityError:
        # step4 : 并发提交只有一个主键能成功；回滚后读取赢家回执，其余完整性错误继续抛出。
        async with session.begin():
            await _get_accessible_position(session, actor_id, data.position_id)
            if await _has_submission(session, candidate_id, fingerprint):
                return
        raise
