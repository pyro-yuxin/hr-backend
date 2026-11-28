"""
@Time : 2026/11/19 17:35
@Author : yuxin
@description : 批量查询投递的面试和回信进度。
@highlights : 按投递编号投影所需字段，汇总最新邀约、日程和所有未结案回信。
@problem : 调用方负责事务提交或回滚。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Row, case, func, select

from models.candidate.model import CandidateModel, CandidateStatusEnum
from models.email.reply import MailReply, ReplyStatus
from models.interview.model import (
    InterviewModel,
    InterviewProposal,
    InterviewSchedulingStatusEnum,
)
from models.user.model import UserModel
from repositories import BaseRepo
from repositories.candidate.repository import candidate_scope


class InterviewProgressRepo(BaseRepo):
    """批量读取面试进度所需的字段和回信计数。"""

    async def visible_candidates(
        self, actor: UserModel, ids: list[str]
    ) -> Sequence[Row[tuple[str, CandidateStatusEnum]]]:
        """读取授权投递编号及阶段。

        Args:
            actor: 当前员工。
            ids: 待核对的投递 ID。

        Returns:
            用户有权查看的投递及阶段。
        """
        return (
            await self.session.execute(
                select(CandidateModel.id, CandidateModel.status).where(
                    CandidateModel.id.in_(ids),
                    candidate_scope(actor),
                )
            )
        ).all()

    async def latest_proposals(
        self, ids: list[str]
    ) -> Sequence[Row[tuple[str, int, str, datetime]]]:
        """查询每笔投递最新版本的邀约。

        Args:
            ids: 已授权的投递 ID。

        Returns:
            每笔有邀约投递的最新版本、送达状态和时间。
        """
        # 每笔投递只返回最新一次尝试，明确保留 rejected/uncertain，不伪装为发送成功。
        latest = (
            select(
                InterviewProposal.candidate_id, func.max(InterviewProposal.version).label("version")
            )
            .where(
                InterviewProposal.candidate_id.in_(ids),
            )
            .group_by(InterviewProposal.candidate_id)
            .subquery()
        )
        return (
            await self.session.execute(
                select(
                    InterviewProposal.candidate_id,
                    InterviewProposal.version,
                    InterviewProposal.delivery,
                    InterviewProposal.proposed_time,
                ).join(
                    latest,
                    (InterviewProposal.candidate_id == latest.c.candidate_id)
                    & (InterviewProposal.version == latest.c.version),
                )
            )
        ).all()

    async def appointments(
        self, ids: list[str]
    ) -> Sequence[Row[tuple[str, datetime | None, InterviewSchedulingStatusEnum | None]]]:
        """读取指定投递的预约时间和处理阶段。

        Args:
            ids: 已授权的投递 ID。

        Returns:
            投递对应的预约记录。
        """
        return (
            await self.session.execute(
                select(
                    InterviewModel.candidate_id,
                    InterviewModel.scheduled_time,
                    InterviewModel.scheduling_status,
                ).where(InterviewModel.candidate_id.in_(ids))
            )
        ).all()

    async def reply_counts(self, ids: list[str]) -> Sequence[Row[tuple[str, int, int, int, str]]]:
        """查询每笔投递最新回信状态和未结案数量。

        Args:
            ids: 已授权的投递 ID。

        Returns:
            按投递分组的待处理、处理中、需核对数量和最新状态。
        """
        # 聚合全部未结案回信，再关联最新一封状态；旧的 review 不会被新来的 pending 掩盖。
        summary = (
            select(
                MailReply.application_id,
                func.max(MailReply.id).label("latest_id"),
                func.sum(case((MailReply.status == ReplyStatus.PENDING, 1), else_=0)).label(
                    "pending_count"
                ),
                func.sum(
                    case(
                        (MailReply.status.in_((ReplyStatus.RUNNING, ReplyStatus.ACTING)), 1),
                        else_=0,
                    )
                ).label("processing_count"),
                func.sum(case((MailReply.status == ReplyStatus.REVIEW, 1), else_=0)).label(
                    "review_count"
                ),
            )
            .where(MailReply.application_id.in_(ids))
            .group_by(MailReply.application_id)
            .subquery()
        )
        return (
            await self.session.execute(
                select(
                    summary.c.application_id,
                    summary.c.pending_count,
                    summary.c.processing_count,
                    summary.c.review_count,
                    MailReply.status,
                ).join(MailReply, MailReply.id == summary.c.latest_id)
            )
        ).all()
