"""
验证版本历史迁移不删除旧行，精确区分主体，并支持空库和重复升级回滚。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.models.agentchat import AgentChat


def _migration(monkeypatch, connection):
    """
    仅把当前迁移绑定到临时连接，不连接应用数据库。
    """
    migration = importlib.import_module("database.versions.b6d9f2a4c810_agent_history_versions")
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def test_history_migration_preserves_duplicates_and_nullable_principals(monkeypatch):
    """
    重复会话逐行保留独立 epoch，仅最新精确主体行绑定唯一 key，不用同名猜账号。
    """
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        table = sa.Table("agentchat", sa.MetaData(),
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("session_id", sa.String()), sa.Column("user_id", sa.String()),
            sa.Column("display_messages", sa.JSON()),
        )
        table.create(connection)
        for identity, owner in enumerate((None, "", "alice", "alice", "bob"), start=1):
            connection.execute(table.insert().values(id=identity, session_id="s", user_id=owner,
                display_messages=[{"id": str(identity), "content": "历史"}]))
        migration = _migration(monkeypatch, connection)
        migration.upgrade()
        upgraded = sa.Table("agentchat", sa.MetaData(), autoload_with=connection)
        rows = list(connection.execute(sa.select(upgraded).order_by(upgraded.c.id)).mappings())
        assert len({row["display_epoch"] for row in rows}) == 5
        assert rows[2]["history_key"] is None
        assert len({row["history_key"] for row in rows if row["history_key"] is not None}) == 4
        assert all(row["display_revision"] == 0 and row["history_turns"] == {} for row in rows)
        assert [row["display_messages"][0]["id"] for row in rows] == ["1", "2", "3", "4", "5"]
        migration.upgrade()
        assert list(connection.execute(sa.select(upgraded).order_by(upgraded.c.id)).mappings()) == rows
        migration.downgrade()
        migration.downgrade()
        original = sa.Table("agentchat", sa.MetaData(), autoload_with=connection)
        assert set(original.c.keys()) == {"id", "session_id", "user_id", "display_messages"}
        assert len(list(connection.execute(sa.select(original)))) == 5
    engine.dispose()


def test_history_migration_handles_empty_database_and_current_schema(monkeypatch):
    """
    空数据库不臆造业务表，create_all 已有结构则幂等保留消息与 epoch。
    """
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        migration = _migration(monkeypatch, connection)
        migration.upgrade()
        assert not sa.inspect(connection).has_table("agentchat")
        AgentChat.__table__.create(connection)
        connection.execute(AgentChat.__table__.insert().values(session_id="s", user_id="alice", display_messages=[],
            history_turns={"pending": {"state": "accepted"}, "done": {"state": "committed"}}))
        before = connection.execute(sa.select(AgentChat.__table__)).mappings().one()
        migration.upgrade()
        migration.upgrade()
        after = connection.execute(sa.select(AgentChat.__table__)).mappings().one()
        assert after["display_epoch"] == before["display_epoch"]
        assert after["history_pending_count"] == 1
        assert after["history_turns"] == before["history_turns"]
        assert json.dumps(after["display_messages"]) == "[]"
    engine.dispose()
