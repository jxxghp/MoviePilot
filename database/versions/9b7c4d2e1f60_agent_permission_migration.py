"""
为存量账号和渠道授权补齐独立智能助手权限。

仅补齐升级时缺失的能力，保留已明确关闭、撤销、拒绝和停用的记录；一次性标记保证
迁移重复执行时不会重新授予管理员后来撤销的权限。
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "9b7c4d2e1f60"
down_revision = "f3a7c1d9e2b4"
branch_labels = None
depends_on = None

_MARKER_KEY = "AgentPermissionMigration"
_SCHEDULE = "schedule"
_AGENT_CHAT = "agent_chat"
_LEGACY_SCOPE_KEY = "agent_chat"


def _parse_json(value: Any) -> Any:
    """兼容 SQLite 以文本行读取 JSON 列时的情况。"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _normalize_policy(raw: Any) -> tuple[Any, bool]:
    """为存量开放连接保留公共助手，并补齐规则中的定时任务依赖。"""
    policy = _parse_json(raw)
    if not isinstance(policy, dict):
        return raw, False
    updated = dict(policy)
    changed = False
    if updated.get("admission") == "open" and "allow_public_agent" not in updated:
        updated["allow_public_agent"] = True
        changed = True
    rules = updated.get("admission_rules")
    if isinstance(rules, list):
        normalized_rules = []
        for item in rules:
            if not isinstance(item, dict):
                normalized_rules.append(item)
                continue
            rule = dict(item)
            scopes = rule.get("scopes")
            if isinstance(scopes, list) and _SCHEDULE in scopes and _AGENT_CHAT not in scopes:
                rule["scopes"] = [*scopes, _AGENT_CHAT]
                changed = True
            normalized_rules.append(rule)
        updated["admission_rules"] = normalized_rules
    return (updated if changed else raw), changed


def _add_agent_chat(scopes: Any, *, require_schedule: bool = False) -> tuple[Any, bool]:
    """在能力列表缺失助手对话时追加，不改变已有其他能力顺序。"""
    values = _parse_json(scopes)
    if not isinstance(values, list) or _AGENT_CHAT in values:
        return scopes, False
    if require_schedule and _SCHEDULE not in values:
        return scopes, False
    return [*values, _AGENT_CHAT], True


def _migrate_users(connection: sa.Connection) -> None:
    """存量本地网页账号默认保留升级前已具备的助手访问能力。"""
    if "user" not in sa.inspect(connection).get_table_names():
        return
    user = sa.Table("user", sa.MetaData(), autoload_with=connection)
    columns = set(user.c.keys())
    if "permissions" not in columns:
        return
    selected = (user.c.id, user.c.permissions)
    if "account_type" in columns:
        selected = (*selected, user.c.account_type)
    rows = connection.execute(sa.select(*selected)).all()
    for row in rows:
        if "account_type" in columns and row.account_type != "local":
            continue
        raw = _parse_json(row.permissions)
        if raw is None:
            permissions = {"agent": True}
        elif isinstance(raw, dict):
            if "agent" in raw:
                continue
            permissions = {**raw, "agent": True}
        else:
            continue
        connection.execute(user.update().where(user.c.id == row.id).values(permissions=permissions))


def _migrate_members(connection: sa.Connection) -> None:
    """存量已批准成员保留聊天能力，停用、拒绝和待审批记录保持原状。"""
    if "channelauthorization" not in sa.inspect(connection).get_table_names():
        return
    members = sa.Table("channelauthorization", sa.MetaData(), autoload_with=connection)
    rows = connection.execute(sa.select(members.c.id, members.c.status, members.c.scopes)).all()
    for row in rows:
        if row.status != "approved":
            continue
        scopes, changed = _add_agent_chat(row.scopes)
        if changed:
            connection.execute(members.update().where(members.c.id == row.id).values(scopes=scopes))


def _migrate_rule_task_grants(connection: sa.Connection) -> None:
    """旧规则任务快照补齐助手能力，避免升级后被运行时复核拒绝。"""
    if "channelruletaskgrant" not in sa.inspect(connection).get_table_names():
        return
    grants = sa.Table("channelruletaskgrant", sa.MetaData(), autoload_with=connection)
    rows = connection.execute(sa.select(grants.c.id, grants.c.scopes)).all()
    for row in rows:
        scopes, changed = _add_agent_chat(row.scopes, require_schedule=True)
        if changed:
            connection.execute(grants.update().where(grants.c.id == row.id).values(scopes=scopes))


def _migrate_system_config(connection: sa.Connection) -> None:
    """迁移渠道设置及旧通知配置中保存的交互策略。"""
    if "systemconfig" not in sa.inspect(connection).get_table_names():
        return
    table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
    rows = connection.execute(
        sa.select(table.c.id, table.c.key, table.c.value).where(
            table.c.key.in_(("ChannelSettings", "Notifications"))
        )
    ).all()
    for row in rows:
        value = _parse_json(row.value)
        updated = value
        changed = False
        if row.key == "ChannelSettings" and isinstance(value, dict):
            settings = dict(value)
            interactions = settings.get("interactions")
            if isinstance(interactions, dict):
                normalized = {}
                for connection_id, policy in interactions.items():
                    new_policy, policy_changed = _normalize_policy(policy)
                    normalized[connection_id] = new_policy
                    changed = changed or policy_changed
                settings["interactions"] = normalized
            updated = settings
        elif row.key == "Notifications" and isinstance(value, list):
            records = []
            for item in value:
                if not isinstance(item, dict):
                    records.append(item)
                    continue
                record = dict(item)
                policy = record.get("interaction_policy")
                if policy is not None:
                    new_policy, policy_changed = _normalize_policy(policy)
                    if policy_changed:
                        record["interaction_policy"] = new_policy
                        changed = True
                records.append(record)
            updated = records
        if changed:
            connection.execute(table.update().where(table.c.id == row.id).values(value=updated))


def upgrade() -> None:
    """执行一次性的存量权限兼容迁移。"""
    connection = op.get_bind()
    if "systemconfig" in sa.inspect(connection).get_table_names():
        table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
        marker = connection.execute(
            sa.select(table.c.value).where(table.c.key == _MARKER_KEY)
        ).scalar_one_or_none()
        if marker is not None:
            return
    _migrate_users(connection)
    _migrate_members(connection)
    _migrate_rule_task_grants(connection)
    _migrate_system_config(connection)
    if "systemconfig" in sa.inspect(connection).get_table_names():
        table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
        connection.execute(table.insert().values(key=_MARKER_KEY, value={"version": 1}))


def downgrade() -> None:
    """保留已授予的权限与迁移标记；回退数据需使用升级前备份。"""
