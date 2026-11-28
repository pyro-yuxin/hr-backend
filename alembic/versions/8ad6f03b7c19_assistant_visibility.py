"""
@Time : 2026/11/19 18:10
@Author : yuxin
@module : 将招聘会话的权限失效时机从历史读取移至权限变更事务。
@description : 将招聘会话的权限失效时机从历史读取移至权限变更事务。
@highlights : 一次性核对旧会话的部门范围、消息和清单引用，保留可读历史。
@problem : 升级前须停止旧版写入进程；降级不会恢复已软删除的会话。
"""

import sqlalchemy as sa

from alembic import op
from repositories.assistant.visibility import drop_visibility_ddl, visibility_ddl

revision = "8ad6f03b7c19"
down_revision = "ce39d180a457"
branch_labels = None
depends_on = None

# 对应旧版 assistant_user_key 的 UTF-8 编码和排序，空部门范围也有确定指纹。
_SCOPE = """encode(sha256(convert_to(CASE WHEN u.is_superuser THEN 'admin' ELSE
    COALESCE((SELECT string_agg(m.department_id, ',' ORDER BY m.department_id COLLATE "C")
              FROM hr_managed_departments m WHERE m.user_id = u.id), '') END, 'UTF8')), 'hex')"""


def upgrade() -> None:
    """保留旧权限下仍可读的会话，隔离缺少完整引用或已有越权内容的会话。"""
    for statement in visibility_ddl("postgresql"):
        op.execute(statement)
    op.execute(f"""
        UPDATE assistant_conversations h SET deleted_at = timezone('Asia/Shanghai', now()),
            updated_at = timezone('Asia/Shanghai', now()), run_token = NULL,
            run_until = NULL, memory_checkpoint_id = NULL
        FROM users u WHERE u.id = h.owner_id AND h.deleted_at IS NULL AND (
            u.status <> 'ACTIVE' OR NOT (u.is_hr OR u.is_superuser) OR h.scope_key <> {_SCOPE}
            OR (NOT u.is_superuser AND (
                EXISTS (SELECT 1 FROM jsonb_array_elements(h.messages) msg
                    WHERE msg->>'role' = 'assistant' AND NOT (
                        COALESCE(jsonb_typeof(msg->'accessed_candidate_ids') = 'array', FALSE)
                        OR (NOT (msg ? 'accessed_candidate_ids')
                            AND COALESCE(jsonb_typeof(msg->'candidate_refs') = 'array', FALSE))))
                OR EXISTS (
                    WITH refs AS (
                        SELECT ref #>> '{{}}' AS id FROM jsonb_array_elements(h.messages) msg
                        CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN
                            jsonb_typeof(msg->'accessed_candidate_ids') = 'array'
                            THEN msg->'accessed_candidate_ids' ELSE '[]' END) ref
                        WHERE msg->>'role' = 'assistant'
                        UNION ALL
                        SELECT ref->>'id' FROM jsonb_array_elements(h.messages) msg
                        CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN
                            jsonb_typeof(msg->'candidate_refs') = 'array'
                            THEN msg->'candidate_refs' ELSE '[]' END) ref
                        WHERE msg->>'role' = 'assistant' AND NOT (msg ? 'accessed_candidate_ids')
                        UNION ALL
                        SELECT action->>'candidate_id' FROM assistant_action_plans p
                        CROSS JOIN LATERAL jsonb_array_elements(p.actions) action
                        WHERE p.conversation_id = h.id
                    ) SELECT 1 FROM refs WHERE NOT EXISTS (
                        SELECT 1 FROM candidates c JOIN positions p ON p.id = c.position_id
                        WHERE c.id = refs.id AND (
                            (u.is_hiring_manager AND u.department_id = p.department_id)
                            OR EXISTS (SELECT 1 FROM hr_managed_departments m
                                WHERE m.user_id = u.id AND m.department_id = p.department_id)
                            OR EXISTS (SELECT 1 FROM interviews i WHERE i.candidate_id = c.id
                                AND i.interviewer_id = u.id
                                AND i.automation_state IS DISTINCT FROM 'calendar_failed')))
                )
            )))
    """)
    op.drop_column("assistant_conversations", "scope_key")


def downgrade() -> None:
    """恢复旧版本所需的指纹列，保留会话删除状态和执行记录。"""
    op.add_column("assistant_conversations", sa.Column("scope_key", sa.String(64)))
    op.execute(
        f"UPDATE assistant_conversations h SET scope_key = {_SCOPE} "
        "FROM users u WHERE u.id = h.owner_id"
    )
    op.alter_column("assistant_conversations", "scope_key", nullable=False)
    for statement in drop_visibility_ddl():
        op.execute(statement)
