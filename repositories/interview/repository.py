"""
@Time : 2026/11/17 11:00
@Author : yuxin
@description : 查询和保存面试日程及反馈。
@highlights : 仓储借用业务事务的会话，返回数据库查询结果，不管理资源生命周期。
@problem : 调用方负责事务提交或回滚。
"""

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import Select, and_, or_, select, update

from models.candidate.model import CandidateModel, CandidateStatusEnum
from models.interview.model import (
    OPEN_CANCELLATION_STATES,
    InterviewModel,
    InterviewProposal,
    InterviewProposalDeliveryEnum,
    InterviewResultEnum,
    InterviewSchedulingStatusEnum,
)
from models.organization.position import PositionModel
from models.user.model import UserModel, UserStatus
from repositories import BaseRepo

INTERVIEW_LENGTH = timedelta(hours=1)


class InterviewRepo(BaseRepo):
    """读写面试记录，锁定面试官并检查日程冲突。"""

    async def latest_proposal(
        self, candidate_id: str, *, include_rejected: bool = False
    ) -> InterviewProposal | None:
        """读取投递最新邀约。明确未发出的版本不覆盖此前候选人收到的邀约。"""
        stmt = select(InterviewProposal).where(InterviewProposal.candidate_id == candidate_id)
        if not include_rejected:
            stmt = stmt.where(InterviewProposal.delivery != InterviewProposalDeliveryEnum.REJECTED)
        return await self.session.scalar(stmt.order_by(InterviewProposal.version.desc()).limit(1))

    async def lock_position_interviewer(self, candidate_id: str) -> str | None:
        """先共享锁定投递所属岗位，返回当前默认面试官；与岗位改派串行，允许并发读取。"""
        return await self.session.scalar(
            select(PositionModel.interviewer_id)
            .join(CandidateModel, CandidateModel.position_id == PositionModel.id)
            .where(CandidateModel.id == candidate_id)
            .with_for_update(read=True, of=PositionModel)
        )

    async def lock_interviewer(self, user_id: str) -> None:
        """串行化同一面试官的预约，调用方必须先锁面试官再锁投递。"""
        status = await self.session.scalar(
            select(UserModel.status).where(UserModel.id == user_id).with_for_update()
        )
        if status != UserStatus.ACTIVE:
            raise HTTPException(409, "面试官不存在或已离职停用，请由用人负责人重新指定")

    @staticmethod
    def occupied_times(interviewer_id: str) -> Select[tuple[datetime | None]]:
        """手工拒面立即释放时段，已建的外部日程在确认取消后释放，保留面试历史。"""
        return (
            select(InterviewModel.scheduled_time)
            .join(CandidateModel, CandidateModel.id == InterviewModel.candidate_id)
            .where(
                InterviewModel.interviewer_id == interviewer_id,
                or_(
                    InterviewModel.scheduling_status.in_(OPEN_CANCELLATION_STATES),
                    CandidateModel.status.not_in(
                        (CandidateStatusEnum.REFUSED_INTERVIEW, CandidateStatusEnum.REJECTED)
                    ),
                    and_(
                        CandidateModel.status == CandidateStatusEnum.REJECTED,
                        InterviewModel.result.in_(
                            (InterviewResultEnum.PASSED, InterviewResultEnum.FAILED)
                        ),
                    ),
                ),
                or_(
                    InterviewModel.scheduling_status.is_(None),
                    InterviewModel.scheduling_status
                    != InterviewSchedulingStatusEnum.CALENDAR_FAILED,
                ),
            )
        )

    async def has_overlap(
        self, interviewer_id: str, candidate_id: str, scheduled_time: datetime
    ) -> bool:
        """持有面试官锁时，用与空闲查询一致的占用条件检查预约冲突。"""
        stmt = (
            self.occupied_times(interviewer_id)
            .where(
                InterviewModel.candidate_id != candidate_id,
                InterviewModel.scheduled_time > scheduled_time - INTERVIEW_LENGTH,
                InterviewModel.scheduled_time < scheduled_time + INTERVIEW_LENGTH,
            )
            .limit(1)
        )
        return await self.session.scalar(stmt) is not None

    async def create_interview(self, interview_data: dict[str, str]) -> InterviewModel:
        """保存投递与面试官的关联，返回待提交的面试记录。"""
        interview = InterviewModel(**interview_data)
        self.session.add(interview)
        return interview

    async def get_by_candidate_id(self, candidate_id: str) -> InterviewModel | None:
        """返回指定投递关联的记录；不存在时返回 None。"""
        return await self.session.scalar(
            select(InterviewModel).where(InterviewModel.candidate_id == candidate_id)
        )

    async def set_proposal_delivery(
        self, proposal_id: str, delivery: InterviewProposalDeliveryEnum
    ) -> None:
        """更新指定面试邀约的送达状态。

        Args:
            proposal_id: 邀约 ID。
            delivery: 邮件提交结果。
        """
        await self.session.execute(
            update(InterviewProposal)
            .where(InterviewProposal.id == proposal_id)
            .values(delivery=delivery)
        )

    async def list_occupied_times(
        self, interviewer_id: str, start: datetime, end: datetime
    ) -> list[datetime]:
        """读取时间区间内占用面试官日历的预约开始时间。

        Args:
            interviewer_id: 面试官 ID。
            start: 开区间起点。
            end: 开区间终点。

        Returns:
            命中区间的本地预约时间。
        """
        stmt = self.occupied_times(interviewer_id).where(
            InterviewModel.scheduled_time > start, InterviewModel.scheduled_time < end
        )
        return list(await self.session.scalars(stmt))

    async def advance_state(
        self,
        candidate_id: str,
        expected: InterviewSchedulingStatusEnum,
        target: InterviewSchedulingStatusEnum,
        *,
        claim_version: datetime | None,
        created_event: tuple[str, str] | None,
    ) -> datetime | None:
        """按当前阶段和领取版本更新面试记录。

        Args:
            candidate_id: 投递 ID。
            expected: 预期阶段。
            target: 更新后的阶段。
            claim_version: 需要匹配的领取版本。
            created_event: 新建日历所属人和事件 ID。

        Returns:
            成功后的记录版本，无匹配记录时为 None。
        """
        # 发信后的回写还须匹配本次认领，防止旧执行者覆盖人工核对或后续重发。
        stmt = update(InterviewModel).where(
            InterviewModel.candidate_id == candidate_id,
            InterviewModel.scheduling_status == expected,
        )
        if claim_version is not None:
            stmt = stmt.where(InterviewModel.updated_at == claim_version)
        if created_event is not None:
            owner_id, event_id = created_event
            stmt = stmt.values(calendar_owner_id=owner_id, calendar_event_id=event_id)
        return await self.session.scalar(
            stmt.values(scheduling_status=target).returning(InterviewModel.updated_at)
        )
