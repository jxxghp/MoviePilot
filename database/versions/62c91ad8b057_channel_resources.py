"""
将正式版本的渠道数据一次升级为连接、通知规则、交互策略和账号归属的最终结构。

保留最终 revision，使已经使用该结构的手测库无需改写版本号。
"""

import hashlib
import json
import logging
import os

import sqlalchemy as sa
from alembic import op
from dotenv import dotenv_values

from app.foundation.environment import get_env_path

from database.legacy.channel_resources_v1 import read_channel_resources
from database.legacy.channel_resources_v1_schema import AdmissionRule, ChannelSettings, InteractionMatch

revision = "62c91ad8b057"
down_revision = "c4e8f1a29b03"
branch_labels = None
depends_on = None

_DOWNLOAD_OWNER_INDEX = "ix_downloadhistory_owner_date_id"
_DOWNLOAD_REFERENCE_INDEX = "ix_downloadhistory_task_reference"
_OWNERSHIP_TABLES = ("subscribe", "subscribehistory")


def upgrade() -> None:
    """
    在一次迁移中建立最终表结构、隔离含糊群授权并导入正式版本通知配置。
    """
    _normalize_vocechat_authorizations()
    _migrate_channel_configuration(_quarantine_group_authorizations())
    _create_browser_devices()
    _add_notification_progress()
    _add_download_ownership()
    _add_subscription_ownership()
    _restore_legacy_owners()
    _create_inbound_receipts()
    _create_rule_task_grants()



def _normalize_vocechat_authorizations() -> None:
    """
    合并同一连接的两种私聊 UID，保留已生效的审批或拒绝。
    """
    bind = op.get_bind()
    metadata = sa.MetaData()
    members = sa.Table("channelauthorization", metadata, autoload_with=bind)
    accounts = sa.Table("user", metadata, autoload_with=bind)
    rows = list(bind.execute(sa.select(members).where(members.c.channel == "VoceChat")).mappings())
    canonical = {(row["notification_id"], row["sender_id"]): row for row in rows
                 if row["sender_id"].startswith("UID#")}
    for bare in rows:
        sender = bare["sender_id"]
        if not sender.isascii() or not sender.isdecimal():
            continue
        uid = "UID#" + sender
        existing = canonical.get((bare["notification_id"], uid))
        if existing and _has_conflicting_vocechat_links(bare, existing, accounts):
            logging.getLogger("alembic.runtime.migration").warning(
                "VoceChat 渠道授权关联了不同账号，需人工复核：连接 %s，记录 %s / %s",
                bare["notification_id"], bare["id"], existing["id"],
            )
            continue
        # 裸数字的映射从未收到过旧入站事件，不能因此激活管理员权限。
        keep = existing if existing and (existing["status"] != "pending" or bare["status"] == "pending") else bare
        aliases = set(bare["aliases"] or []) | {sender}
        if existing:
            aliases.update(existing["aliases"] or [])
            discard = bare if keep is existing else existing
            bind.execute(members.delete().where(members.c.id == discard["id"]))
        values = {"sender_id": uid, "aliases": sorted(aliases - {uid})}
        if keep is bare and bare["role"] == "admin":
            values["role"] = "member"
        bind.execute(members.update().where(members.c.id == keep["id"]).values(**values))


def _has_conflicting_vocechat_links(bare, canonical, users) -> bool:
    """
    有真实本地账号的不同记录须人工核对，避免合并到错误的账号。
    """
    ids = {bare["user_id"], canonical["user_id"], bare["linked_user_id"], canonical["linked_user_id"]} - {None}
    local = set(op.get_bind().execute(sa.select(users.c.id).where(
        users.c.account_type == "local", users.c.id.in_(ids),
    )).scalars())
    return len(local) > 1 or (bool(local) and bare["user_id"] != canonical["user_id"])


def _group_address(channel: str, value: str) -> bool:
    """
    按冻结的历史平台格式判断群地址，不依赖未来宿主代码。

    :param channel: 历史平台显示值
    :param value: 旧发送者、别名或任务归属
    :return: QQ/VoceChat 的群地址时为 True
    """
    return (channel == "QQ" and value.strip().lower().startswith("group:")) or (
        channel == "VoceChat" and value.strip().upper().startswith("GID#")
    )


def _quarantine_group_authorizations() -> dict[str, list[AdmissionRule]]:
    """
    原子隔离群授权、清理群别名和暂停任务，只输出计数诊断。

    不改变用户、订阅和下载数据；重复升级不会恢复停用或拒绝记录。
    """
    bind = op.get_bind()
    metadata = sa.MetaData()
    members = sa.Table("channelauthorization", metadata, autoload_with=bind)
    quarantined = set()
    group_rules: dict[str, list[AdmissionRule]] = {}
    alias_count = 0
    for row in bind.execute(sa.select(members)).mappings():
        aliases = [alias for alias in (row["aliases"] or []) if not _group_address(row["channel"], alias)]
        values = {}
        if aliases != (row["aliases"] or []):
            values["aliases"] = aliases
            alias_count += 1
        if _group_address(row["channel"], row["sender_id"]):
            quarantined.add(row["id"])
            target = row["sender_id"].strip().split(":" if row["channel"] == "QQ" else "#", maxsplit=1)[1]
            scopes = tuple(scope for scope in ("search", "subscribe", "download", "schedule")
                           if scope in (row["scopes"] or []))
            if target and scopes and row["status"] == "approved":
                group_rules.setdefault(row["notification_id"], []).append(
                    AdmissionRule(kind="group", target=target, scopes=scopes),
                )
            values.update(role="member", scopes=[], origin="quarantine")
            if row["status"] not in {"disabled", "rejected"}:
                values["status"] = "pending"
        if values:
            bind.execute(members.update().where(members.c.id == row["id"]).values(**values))
    paused = 0
    if "agenttask" in sa.inspect(bind).get_table_names():
        tasks = sa.Table("agenttask", metadata, autoload_with=bind)
        for row in bind.execute(sa.select(tasks)).mappings():
            if row["execution_authorization_id"] in quarantined or _group_address(
                row["channel"] or "", row["user_id"] or ""
            ):
                if row["enabled"]:
                    paused += 1
                bind.execute(tasks.update().where(tasks.c.id == row["id"]).values(enabled=False))
    logging.getLogger("alembic.runtime.migration").info(
        "渠道身份隔离：待处理群记录=%d，清理群别名记录=%d，暂停任务=%d；请按真实发送者重新配置",
        len(quarantined), alias_count, paused,
    )
    return group_rules


def _create_browser_devices() -> None:
    """
    幂等创建带账号外键、不可变 owner 和版本的设备表，不推断旧订阅归属。
    """
    if "webpushsubscription" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "webpushsubscription",
            sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
            sa.Column("endpoint_digest", sa.String(64), unique=True, nullable=False),
            sa.Column("endpoint", sa.Text(), nullable=False),
            sa.Column("p256dh", sa.String(256), nullable=False),
            sa.Column("auth", sa.String(256), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
            sa.Column("owner", sa.String(32), nullable=False),
            sa.Column("revision", sa.String(32), nullable=False),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("webpushsubscription")}
    if "ix_webpushsubscription_owner" not in indexes:
        op.create_index("ix_webpushsubscription_owner", "webpushsubscription", ["owner"])


def _add_notification_progress() -> None:
    """
    增加独立列，业务快照和已有意图保持原格式。
    """
    columns = sa.inspect(op.get_bind()).get_columns("outboxmessage")
    if any(column["name"] == "notification_progress" for column in columns):
        return
    with op.batch_alter_table("outboxmessage") as batch:
        batch.add_column(sa.Column("notification_progress", sa.JSON(), nullable=True))


def _add_download_ownership() -> None:
    """
    新增账号字段与分页索引。
    """
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("downloadhistory")}
    indexes = {index["name"] for index in inspector.get_indexes("downloadhistory")}
    if "owner_identity" not in columns:
        op.add_column("downloadhistory", sa.Column("owner_identity", sa.String(32), nullable=True))
    if "task_reference" not in columns:
        op.add_column("downloadhistory", sa.Column("task_reference", sa.String(64), nullable=True))
    if _DOWNLOAD_OWNER_INDEX not in indexes:
        op.create_index(_DOWNLOAD_OWNER_INDEX, "downloadhistory", ["owner_identity", "date", "id"])
    if _DOWNLOAD_REFERENCE_INDEX not in indexes:
        op.create_index(_DOWNLOAD_REFERENCE_INDEX, "downloadhistory", ["task_reference"], unique=True)


def _add_subscription_ownership() -> None:
    """
    新增账号归属字段与索引。
    """
    for table in _OWNERSHIP_TABLES:
        inspector = sa.inspect(op.get_bind())
        if "owner_identity" not in {column["name"] for column in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("owner_identity", sa.String(32), nullable=True))
        index = f"ix_{table}_owner_identity"
        if index not in {item["name"] for item in inspector.get_indexes(table)}:
            op.create_index(index, table, ["owner_identity"])


def _restore_legacy_owners() -> None:
    """
    将可唯一对应到本地账户的旧业务记录归到该账号，保留待人工处理的其余记录。
    """
    bind = op.get_bind()
    metadata = sa.MetaData()
    users = sa.Table("user", metadata, autoload_with=bind)
    owners = (
        sa.select(
            users.c.name.label("username"),
            sa.func.min(users.c.notification_identity).label("identity"),
        )
        .where(users.c.account_type == "local", users.c.name != "")
        .group_by(users.c.name)
        .having(sa.func.count() == 1)
        .subquery()
    )
    for name in (*_OWNERSHIP_TABLES, "downloadhistory"):
        records = sa.Table(name, metadata, autoload_with=bind)
        matches = sa.select(records, owners.c.identity.label("restored_owner")).join(
            owners, owners.c.username == records.c.username,
        ).where(records.c.owner_identity.is_(None), owners.c.identity != "").order_by(records.c.id)
        assigned = set(bind.execute(sa.select(records.c.identity_key).where(
            records.c.identity_key.is_not(None),
        )).scalars()) if "identity_key" in records.c else set()
        for row in bind.execute(matches).mappings():
            values = {"owner_identity": row["restored_owner"]}
            if "identity_key" in records.c:
                key = _subscription_owner_key(row, row["restored_owner"])
                values["identity_key"] = key if key not in assigned else None
                if key:
                    assigned.add(key)
            bind.execute(records.update().where(records.c.id == row["id"]).values(**values))


def _subscription_owner_key(row, owner: str) -> str | None:
    """
    使用冻结的稳定归属算法重建活动订阅的唯一键。
    """
    if not row["media_source"] or not row["media_id"] or not row["type"]:
        return None
    identity = [{"account": owner}, *(row[field] for field in (
        "type", "media_source", "media_id", "season", "episode_group", "music_type",
    ))]
    if identity[1] == "音乐" and not identity[-1]:
        identity[-1] = "recording"
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _create_inbound_receipts() -> None:
    """
    创建入站短时认领记录及过期查询索引。
    """
    if not sa.inspect(op.get_bind()).has_table("channelinboundreceipt"):
        op.create_table(
            "channelinboundreceipt",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("expires_at", sa.Float(), nullable=False),
        )
        op.create_index("ix_channelinboundreceipt_expires_at", "channelinboundreceipt", ["expires_at"])


def _create_rule_task_grants() -> None:
    """
    登记成员和规则版本并建立按成员查询的索引。
    """
    if not sa.inspect(op.get_bind()).has_table("channelruletaskgrant"):
        op.create_table(
            "channelruletaskgrant",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("member_id", sa.String(32), nullable=False),
            sa.Column("member_version", sa.Float(), nullable=False),
            sa.Column("policy_revision", sa.Integer(), nullable=False),
            sa.Column("scopes", sa.JSON(), nullable=False),
        )
        op.create_index("ix_channelruletaskgrant_member_id", "channelruletaskgrant", ["member_id"])


def _migrate_channel_configuration(group_rules: dict[str, list[AdmissionRule]]) -> None:
    """
    直接导入正式版本通知配置，持久化最终资源而不写入过渡占位或中间策略。
    """
    bind = op.get_bind()
    table = sa.Table("systemconfig", sa.MetaData(), autoload_with=bind)
    existing = bind.execute(sa.select(table.c.value).where(table.c.key == "ChannelSettings")).first()
    legacy = bind.execute(sa.select(table.c.value).where(table.c.key == "Notifications")).scalar_one_or_none()
    stored = existing[0] if existing is not None else None
    settings = read_channel_resources(stored, legacy)
    _restore_group_rules(settings, group_rules)
    _restore_auto_download(settings)
    updated = settings.model_dump(mode="json")
    if existing is None:
        bind.execute(table.insert().values(key="ChannelSettings", value=updated))
    elif stored != updated:
        bind.execute(table.update().where(table.c.key == "ChannelSettings").values(value=updated))



def _restore_group_rules(settings: ChannelSettings, rules: dict[str, list[AdmissionRule]]) -> None:
    """
    旧群权限仅作为连接内的群规则继续使用，不授予个人管理员身份。
    """
    for connection_id, group_rules in rules.items():
        policy = settings.interactions.get(connection_id)
        if policy is None or policy.admission != "manual":
            continue
        settings.interactions[connection_id] = policy.model_copy(update={
            "admission": "manual_rules", "admission_rules": tuple(group_rules),
        })


def _restore_auto_download(settings: ChannelSettings) -> None:
    """
    将进程环境或原配置文件中的旧搜索偏好一次写入各交互连接。
    """
    setting = os.environ.get("AUTO_DOWNLOAD_USER")
    if setting is None:
        setting = dotenv_values(get_env_path()).get("AUTO_DOWNLOAD_USER")
    if not setting:
        return
    targets = tuple(dict.fromkeys(target.strip() for target in setting.split(",") if target.strip()))
    if len(targets) > 100:
        raise ValueError("旧自动下载名单超过每个连接的 100 条规则限制，请在升级前拆分名单")
    for key, policy in settings.interactions.items():
        if policy.auto_download != "off" or policy.revision != 1:
            continue
        if targets == ("all",):
            settings.interactions[key] = policy.model_copy(update={"auto_download": "all"})
        elif targets:
            rules = tuple(InteractionMatch(kind="user", target=target) for target in targets)
            settings.interactions[key] = policy.model_copy(update={
                "auto_download": "specified", "auto_download_rules": rules,
            })


def downgrade() -> None:
    """
    账号归属与群授权隔离不可逆，回退必须恢复升级前完整数据库备份。

    :raises RuntimeError: 所有自动降级请求
    """
    raise RuntimeError("消息渠道与账号归属不可自动降级，请使用升级前完整数据库备份回退")
