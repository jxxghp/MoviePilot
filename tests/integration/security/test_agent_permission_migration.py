"""
验证存量权限迁移只补齐缺失能力，并保留显式关闭、撤销和停用状态。
"""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_MIGRATION = Path(__file__).resolve().parents[3] / "database" / "versions" / "9b7c4d2e1f60_agent_permission_migration.py"


def _load_migration():
    """
    从版本目录加载目标迁移模块。
    """
    spec = importlib.util.spec_from_file_location("agent_permission_migration", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _schema(connection: sa.Connection, metadata: sa.MetaData):
    """
    建立迁移会读取的最小表结构。
    """
    users = sa.Table(
        "user", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("permissions", sa.JSON),
        sa.Column("account_type", sa.String(32)),
    )
    members = sa.Table(
        "channelauthorization", metadata,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("status", sa.String(32)),
        sa.Column("scopes", sa.JSON),
    )
    grants = sa.Table(
        "channelruletaskgrant", metadata,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scopes", sa.JSON),
    )
    configs = sa.Table(
        "systemconfig", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("key", sa.String(64), unique=True),
        sa.Column("value", sa.JSON),
    )
    metadata.create_all(connection)
    return users, members, grants, configs


def _run_upgrade(connection: sa.Connection, migration) -> None:
    """
    在给定连接上以 Alembic 操作上下文执行升级。
    """
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        migration.upgrade()


def test_migration_grants_legacy_access_and_preserves_explicit_revocation():
    """
    存量账号、成员和开放连接升级后保留助手访问；一次标记阻止重复授予。
    """
    migration = _load_migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        users, members, grants, configs = _schema(connection, sa.MetaData())
        connection.execute(users.insert(), [
            {"id": 1, "permissions": None, "account_type": "local"},
            {"id": 2, "permissions": {}, "account_type": "local"},
            {"id": 3, "permissions": {"discovery": True}, "account_type": "local"},
            {"id": 4, "permissions": {"agent": False}, "account_type": "local"},
            {"id": 5, "permissions": {"agent": True}, "account_type": "local"},
            {"id": 6, "permissions": None, "account_type": "github"},
        ])
        connection.execute(members.insert(), [
            {"id": "approved-old", "status": "approved", "scopes": ["search"]},
            {"id": "approved-agent", "status": "approved", "scopes": ["search", "agent_chat"]},
            {"id": "pending", "status": "pending", "scopes": ["search"]},
            {"id": "disabled", "status": "disabled", "scopes": ["search"]},
            {"id": "rejected", "status": "rejected", "scopes": ["search"]},
        ])
        connection.execute(grants.insert(), [
            {"id": "g-schedule", "scopes": ["search", "schedule"]},
            {"id": "g-search", "scopes": ["search", "subscribe"]},
            {"id": "g-agent", "scopes": ["search", "schedule", "agent_chat"]},
        ])
        settings = {
            "interactions": {
                "open-old": {"admission": "open", "revision": 1},
                "open-off": {"admission": "open", "allow_public_agent": False, "revision": 1},
                "rules-old": {
                    "admission": "manual_rules",
                    "revision": 1,
                    "admission_rules": [
                        {"kind": "group", "target": "-100", "scopes": ["search", "schedule"]},
                        {"kind": "user", "target": "alice", "scopes": ["search"]},
                        {"kind": "user", "target": "bob", "scopes": ["search", "agent_chat"]},
                    ],
                },
                "manual-old": {"admission": "manual", "revision": 1},
            }
        }
        notifications = [
            {"id": "old-open", "interaction_policy": {"admission": "open", "revision": 2}},
            {
                "id": "old-rules",
                "interaction_policy": {
                    "admission": "rules",
                    "revision": 2,
                    "admission_rules": [{"kind": "group", "target": "-200", "scopes": ["schedule"]}],
                },
            },
            {"id": "no-policy"},
        ]
        connection.execute(configs.insert(), [
            {"id": 1, "key": "ChannelSettings", "value": settings},
            {"id": 2, "key": "Notifications", "value": notifications},
        ])
        _run_upgrade(connection, migration)
        assert dict(connection.execute(sa.select(users.c.id, users.c.permissions)).all()) == {
            1: {"agent": True},
            2: {"agent": True},
            3: {"discovery": True, "agent": True},
            4: {"agent": False},
            5: {"agent": True},
            6: None,
        }
        assert dict(connection.execute(sa.select(members.c.id, members.c.scopes)).all()) == {
            "approved-old": ["search", "agent_chat"],
            "approved-agent": ["search", "agent_chat"],
            "pending": ["search"],
            "disabled": ["search"],
            "rejected": ["search"],
        }
        assert dict(connection.execute(sa.select(grants.c.id, grants.c.scopes)).all()) == {
            "g-schedule": ["search", "schedule"],
            "g-search": ["search", "subscribe"],
            "g-agent": ["search", "schedule", "agent_chat"],
        }
        migrated = dict(connection.execute(sa.select(configs.c.key, configs.c.value)).all())
        interactions = migrated["ChannelSettings"]["interactions"]
        assert interactions["open-old"]["allow_public_agent"] is True
        assert interactions["open-off"]["allow_public_agent"] is False
        assert interactions["manual-old"] == {"admission": "manual", "revision": 1}
        assert interactions["rules-old"]["admission_rules"] == [
            {"kind": "group", "target": "-100", "scopes": ["search", "schedule", "agent_chat"]},
            {"kind": "user", "target": "alice", "scopes": ["search"]},
            {"kind": "user", "target": "bob", "scopes": ["search", "agent_chat"]},
        ]
        by_id = {item["id"]: item for item in migrated["Notifications"]}
        assert by_id["old-open"]["interaction_policy"]["allow_public_agent"] is True
        assert by_id["old-rules"]["interaction_policy"]["admission_rules"][0]["scopes"] == [
            "schedule", "agent_chat",
        ]
        assert by_id["no-policy"] == {"id": "no-policy"}
        assert migrated["AgentPermissionMigration"] == {"version": 1}

        connection.execute(users.update().where(users.c.id == 1).values(permissions={"agent": False}))
        connection.execute(members.update().where(members.c.id == "approved-old").values(scopes=["search"]))
        connection.execute(grants.update().where(grants.c.id == "g-schedule").values(scopes=["search", "schedule"]))
        connection.execute(
            configs.update().where(configs.c.key == "ChannelSettings").values(
                value={
                    **migrated["ChannelSettings"],
                    "interactions": {
                        **interactions,
                        "open-old": {**interactions["open-old"], "allow_public_agent": False},
                    },
                }
            )
        )
        _run_upgrade(connection, migration)
        assert connection.execute(sa.select(users.c.permissions).where(users.c.id == 1)).scalar_one() == {"agent": False}
        assert connection.execute(
            sa.select(members.c.scopes).where(members.c.id == "approved-old")
        ).scalar_one() == ["search"]
        assert connection.execute(
            sa.select(grants.c.scopes).where(grants.c.id == "g-schedule")
        ).scalar_one() == ["search", "schedule"]
        rerun = connection.execute(sa.select(configs.c.value).where(configs.c.key == "ChannelSettings")).scalar_one()
        assert rerun["interactions"]["open-old"]["allow_public_agent"] is False


def test_library_migration_preserves_explicit_choice_and_new_accounts():
    """
    旧账号补齐媒体库权限，显式关闭、渠道身份和迁移后创建的账号不受影响。
    """
    path = _MIGRATION.with_name("e38ac4b624d1_library_permission.py")
    spec = importlib.util.spec_from_file_location("library_permission", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as connection:
        users, *_ = _schema(connection, sa.MetaData())
        connection.execute(users.insert(), [
            {"id": 1, "permissions": None, "account_type": "local"},
            {"id": 2, "permissions": {"agent": False}, "account_type": "local"},
            {"id": 3, "permissions": {"library": False}, "account_type": "local"},
            {"id": 4, "permissions": {}, "account_type": "channel"},
        ])
        _run_upgrade(connection, migration)
        connection.execute(users.insert().values(id=5, permissions={}, account_type="local"))
        _run_upgrade(connection, migration)
        assert connection.scalars(sa.select(users.c.permissions).order_by(users.c.id)).all() == [
            {"library": True}, {"agent": False, "library": True}, {"library": False}, {}, {},
        ]
