"""
@Time : 2026/11/19 18:05
@Author : yuxin
@description : 定义招聘权限变化时作废旧会话的数据库触发器。
@highlights : 业务表写入、会话软删除和清单失效共享事务，成员行锁串行化撤权与会话创建。
@problem : 生产使用 PostgreSQL，SQLite 测试使用相同的可见范围条件和单写事务。
"""

from collections.abc import Iterator
from dataclasses import dataclass


def _department_access(department: str) -> str:
    """返回成员 u 通过负责人角色或 HR 授权可见指定部门的 SQL 条件。"""
    return f"""(
        (u.is_hiring_manager AND COALESCE(u.department_id = {department}, FALSE))
        OR (u.is_hr AND EXISTS (
            SELECT 1 FROM hr_managed_departments m
            WHERE m.user_id = u.id AND m.department_id = {department}
        ))
    )"""


def _position_department(position: str) -> str:
    """返回由岗位编号确定所属部门的 SQL 表达式。"""
    return f"(SELECT department_id FROM positions WHERE id = {position})"


def _valid_interview(candidate: str) -> str:
    """判断成员 u 是否仍可凭指定投递的实际面试安排查看投递。"""
    return f"""EXISTS (SELECT 1 FROM interviews i
        WHERE i.candidate_id = {candidate} AND i.interviewer_id = u.id
          AND i.automation_state IS DISTINCT FROM 'calendar_failed')"""


@dataclass(frozen=True)
class _Change:
    """描述一次授权来源变化、需要同步的成员和实际失去或获得访问权的条件。"""

    table: str
    event: str
    when: str
    members: str
    affected: str = "TRUE"

    @property
    def name(self) -> str:
        """返回在升级和降级时使用的稳定触发器名。"""
        return f"assistant_{self.table}_{self.event.lower()}"


def _changes() -> Iterator[_Change]:
    """列出账号、管辖部门、实际面试归属和投递所属部门的权限变更条件。"""
    yield _Change(
        "users",
        "UPDATE",
        """
        OLD.status IS DISTINCT FROM NEW.status OR OLD.is_hr <> NEW.is_hr
        OR OLD.is_superuser <> NEW.is_superuser OR OLD.is_hiring_manager <> NEW.is_hiring_manager
        OR (NEW.is_hiring_manager AND OLD.department_id IS DISTINCT FROM NEW.department_id)
    """,
        "u.id = NEW.id",
    )
    for event, members, when in (
        ("INSERT", "u.id = NEW.user_id", "TRUE"),
        ("DELETE", "u.id = OLD.user_id", "TRUE"),
        (
            "UPDATE",
            "u.id IN (OLD.user_id, NEW.user_id)",
            "OLD.user_id <> NEW.user_id OR OLD.department_id <> NEW.department_id",
        ),
    ):
        yield _Change("hr_managed_departments", event, when, members)

    # 同一投递只有一条面试记录。排期失败不授予权限，有部门权限的人不受改派影响。
    for event, sides in (("INSERT", ["NEW"]), ("DELETE", ["OLD"]), ("UPDATE", ["OLD", "NEW"])):
        grants = []
        for side in sides:
            dept = f"""(SELECT p.department_id FROM candidates c JOIN positions p
                        ON p.id = c.position_id WHERE c.id = {side}.candidate_id)"""
            grants.append(f"""(u.id = {side}.interviewer_id
                AND {side}.automation_state IS DISTINCT FROM 'calendar_failed'
                AND NOT {_department_access(dept)})""")
        when = (
            "TRUE"
            if event != "UPDATE"
            else """
            OLD.interviewer_id <> NEW.interviewer_id OR OLD.candidate_id <> NEW.candidate_id
            OR (OLD.automation_state IS DISTINCT FROM 'calendar_failed')
                <> (NEW.automation_state IS DISTINCT FROM 'calendar_failed')
        """
        )
        members = " OR ".join(f"u.id = {side}.interviewer_id" for side in sides)
        yield _Change(
            "interviews",
            event,
            when,
            members,
            "NOT u.is_superuser AND (" + " OR ".join(grants) + ")",
        )

    eligible = "u.status = 'ACTIVE' AND u.is_hr AND NOT u.is_superuser"
    before = _department_access(_position_department("OLD.position_id"))
    after = _department_access(_position_department("NEW.position_id"))
    yield _Change(
        "candidates",
        "UPDATE",
        "OLD.position_id <> NEW.position_id",
        f"{eligible} AND ({before} OR {after})",
        f"({before} <> {after}) AND NOT {_valid_interview('NEW.id')}",
    )

    # 岗位本身也能被助手检索。即使暂时没有投递，HR 失去或获得此岗位时也须换新会话。
    before, after = _department_access("OLD.department_id"), _department_access("NEW.department_id")
    managed_changed = """(EXISTS (SELECT 1 FROM hr_managed_departments m
        WHERE m.user_id = u.id AND m.department_id = OLD.department_id)) <>
        (EXISTS (SELECT 1 FROM hr_managed_departments m
        WHERE m.user_id = u.id AND m.department_id = NEW.department_id))"""
    candidate_changed = f"""({before} <> {after}) AND EXISTS (SELECT 1 FROM candidates c
        WHERE c.position_id = NEW.id AND NOT {_valid_interview("c.id")})"""
    yield _Change(
        "positions",
        "UPDATE",
        "OLD.department_id <> NEW.department_id",
        f"{eligible} AND ({before} OR {after})",
        f"({managed_changed}) OR ({candidate_changed})",
    )

    # 删除投递后，原本可见该投递的成员也不能再从聊天历史读到其资料。
    dept = _department_access(_position_department("OLD.position_id"))
    yield _Change(
        "candidates",
        "DELETE",
        "TRUE",
        f"u.is_superuser OR ({eligible} AND ({dept} OR {_valid_interview('OLD.id')}))",
    )


def visibility_ddl(dialect: str) -> Iterator[str]:
    """生成适用于指定数据库的授权变更和清单失效触发器建表语句。

    Args:
        dialect: postgresql 或 sqlite。

    Yields:
        按创建顺序排列的单条 DDL。
    """
    postgres = dialect == "postgresql"
    now = (
        "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')"
        if postgres
        else "datetime('now','+8 hours')"
    )
    for rule in _changes():
        # 先锁可能受影响的成员，再读取其他授权来源。独立语句在等锁后能看到新提交的会话。
        lock = (
            f"""PERFORM u.id FROM users u WHERE {rule.members}
                   ORDER BY u.id FOR NO KEY UPDATE OF u;"""
            if postgres
            else ""
        )
        owners = f"SELECT u.id FROM users u WHERE ({rule.members}) AND ({rule.affected})"
        body = f"""{lock}
            UPDATE assistant_conversations SET deleted_at = {now}, updated_at = {now},
                run_token = NULL, run_until = NULL, memory_checkpoint_id = NULL
            WHERE deleted_at IS NULL AND owner_id IN ({owners});"""
        yield from _trigger(dialect, rule.name, rule.table, rule.event, rule.when, body)

    # 已派发的动作可能已有外部副作用。保留执行令牌供原工作任务登记回执，崩溃时留待核对。
    yield from _trigger(
        dialect,
        "assistant_cancel_deleted_plans",
        "assistant_conversations",
        "UPDATE",
        "OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL",
        f"""
        UPDATE assistant_action_plans SET status = CASE WHEN status = 'pending' THEN 'cancelled'
            ELSE 'needs_review' END, updated_at = {now}
        WHERE conversation_id = NEW.id AND status IN ('pending', 'executing');""",
    )


def _trigger(
    dialect: str, name: str, table: str, event: str, when: str, body: str
) -> Iterator[str]:
    """生成行级触发器，条件未改变时数据库直接跳过失效处理。"""
    if dialect == "postgresql":
        yield f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN {body} RETURN NULL; END; $$"""
        yield f"""CREATE TRIGGER {name} AFTER {event} ON {table}
                  FOR EACH ROW WHEN ({when}) EXECUTE FUNCTION {name}()"""
    elif dialect == "sqlite":
        yield f"CREATE TRIGGER {name} AFTER {event} ON {table} WHEN {when} BEGIN {body} END"
    else:
        raise ValueError(f"不支持的数据库类型 {dialect}")


def drop_visibility_ddl() -> Iterator[str]:
    """按依赖顺序生成 PostgreSQL 撤销本版授权触发器的 DDL。"""
    triggers = [(rule.name, rule.table) for rule in _changes()]
    triggers.append(("assistant_cancel_deleted_plans", "assistant_conversations"))
    for name, table in triggers:
        yield f"DROP TRIGGER {name} ON {table}"
        yield f"DROP FUNCTION {name}()"
