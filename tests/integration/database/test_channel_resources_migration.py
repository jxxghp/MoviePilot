"""
验证消息渠道最终迁移直接从正式版本升级，并保留已有最终版本数据库。
"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.base import Base
from app.db.models import load_all_models
from app.schemas.channel import ChannelSettings


def _config(path: Path) -> Config:
    """
    为独占的临时 SQLite 构造真实 Alembic 配置。

    :param path: 当前用例独占的数据库路径
    :return: 只连接临时库的迁移配置
    """
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[3] / "database"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    return config


def _formal_database(engine) -> None:
    """
    建立正式版本涉及的旧表，并安排可观察的权限、业务和通知记录。

    :param engine: 当前用例独占的数据库引擎
    """
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE user (id INTEGER PRIMARY KEY, name TEXT, notification_identity TEXT, account_type TEXT DEFAULT 'local')")
        connection.exec_driver_sql("INSERT INTO user (id, name, notification_identity) VALUES (1, 'alice', 'alice-identity'), (2, 'ambiguous', 'a'), (3, 'ambiguous', 'b')")
        connection.exec_driver_sql("CREATE TABLE channelauthorization (id TEXT PRIMARY KEY, channel TEXT, "
                                   "sender_id TEXT, aliases JSON, status TEXT, role TEXT, scopes JSON, origin TEXT, notification_id TEXT, user_id INTEGER, linked_user_id INTEGER)")
        connection.exec_driver_sql("INSERT INTO channelauthorization VALUES "
                                   "('group', 'QQ', 'group:room', '[]', 'approved', 'admin', '[\"schedule\"]', 'legacy', 'qq', 4, NULL)")
        connection.exec_driver_sql(
            "INSERT INTO channelauthorization VALUES "
            "('bare', 'VoceChat', '7', '[\"old-alias\"]', 'approved', 'admin', '[\"search\"]', 'legacy', 'voce', 5, NULL),"
            "('uid', 'VoceChat', 'UID#7', '[]', 'pending', 'member', '[]', 'request', 'voce', 6, NULL),"
            "('voce-group', 'VoceChat', 'GID#12', '[]', 'approved', 'member', '[\"download\"]', 'legacy', 'voce', 7, NULL)"
        )
        connection.exec_driver_sql("CREATE TABLE passkey (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE agenttask (id INTEGER PRIMARY KEY, execution_authorization_id TEXT, "
                                   "channel TEXT, user_id TEXT, enabled BOOLEAN)")
        connection.exec_driver_sql("INSERT INTO agenttask VALUES (1, 'group', 'QQ', 'group:room', 1)")
        for table in ("subscribe", "subscribehistory"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, username TEXT)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES (1, 'alice'), (2, 'ambiguous'), (3, 'unknown')")
        connection.exec_driver_sql("CREATE TABLE downloadhistory (id INTEGER PRIMARY KEY, username TEXT, date TEXT)")
        connection.exec_driver_sql("INSERT INTO downloadhistory VALUES (1, 'alice', '2026-01-01'), (2, 'ambiguous', NULL), (3, 'unknown', NULL)")
        connection.exec_driver_sql("CREATE TABLE outboxmessage (id INTEGER PRIMARY KEY, event_key TEXT)")
        connection.exec_driver_sql("INSERT INTO outboxmessage VALUES (1, 'preserve-event')")
        table = sa.Table("systemconfig", sa.MetaData(), sa.Column("key", sa.String, primary_key=True),
                         sa.Column("value", sa.JSON))
        table.create(connection)
        connection.execute(table.insert().values(key="Notifications", value=[{
            "id": "telegram", "name": "Telegram", "type": "telegram", "enabled": True,
            "switchs": ["订阅"], "config": {"TELEGRAM_CHAT_ID": "-100123"},
        }, {
            "id": "qq", "name": "QQ", "type": "qqbot", "enabled": True, "config": {},
        }, {
            "id": "voce", "name": "VoceChat", "type": "vocechat", "enabled": True, "config": {},
        }]))


def test_formal_database_upgrades_directly_to_final_resources(tmp_path, monkeypatch):
    """
    升级正式旧库后保留业务归属、常用群权限和自动下载偏好。
    """
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AUTO_DOWNLOAD_USER", raising=False)
    (tmp_path / "app.env").write_text("AUTO_DOWNLOAD_USER=42,43\n", encoding="utf-8")
    database = tmp_path / "formal.sqlite"
    engine = sa.create_engine(f"sqlite:///{database}")
    _formal_database(engine)
    config = _config(database)
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1
    assert {revision.revision for revision in script.iterate_revisions("d5c8e1a6f903", "c4e8f1a29b03")} == {
        "62c91ad8b057", "bd47f1c9e2a6", "a6d9e4c2b731", "f3b2d907ac54",
        "c3e8b5a1d942", "d5c8e1a6f903",
    }
    command.stamp(config, "d8a4c6e29170")
    command.upgrade(config, "c4e8f1a29b03")
    command.upgrade(config, "d5c8e1a6f903")
    command.upgrade(config, "d5c8e1a6f903")
    with engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT status, role, scopes FROM channelauthorization WHERE id = 'group'"
        ).one() == (
            "pending", "member", "[]",
        )
        assert connection.exec_driver_sql("SELECT enabled FROM agenttask").scalar_one() == 0
        assert connection.exec_driver_sql(
            "SELECT sender_id, status, role, scopes, aliases FROM channelauthorization "
            "WHERE notification_id = 'voce' AND sender_id = 'UID#7'"
        ).one() == ("UID#7", "approved", "member", '["search"]', '["7", "old-alias"]')
        for table in ("subscribe", "subscribehistory", "downloadhistory"):
            assert connection.exec_driver_sql(f"SELECT username, owner_identity FROM {table} ORDER BY id").all() == [
                ("alice", "alice-identity"), ("ambiguous", None), ("unknown", None),
            ]
        assert connection.exec_driver_sql("SELECT event_key, notification_progress FROM outboxmessage").one() == (
            "preserve-event", None,
        )
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM webpushsubscription").scalar_one() == 0
        table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
        raw = connection.execute(sa.select(table.c.value).where(table.c.key == "ChannelSettings")).scalar_one()
        settings = ChannelSettings.model_validate(raw)
        assert settings.notifications["telegram"].rules[1].target == "-100123"
        assert settings.interactions["telegram"].admission == "manual"
        telegram = settings.interactions["telegram"]
        assert telegram.auto_download == "specified"
        assert [rule.target for rule in telegram.auto_download_rules] == ["42", "43"]
        qq = settings.interactions["qq"]
        assert qq.admission == "manual_rules"
        assert [(rule.kind, rule.target, rule.scopes) for rule in qq.admission_rules] == [
            ("group", "room", ("schedule", "agent_chat")),
        ]
        voce = settings.interactions["voce"]
        assert [(rule.kind, rule.target, rule.scopes) for rule in voce.admission_rules] == [
            ("group", "12", ("download",)),
        ]
        assert "TELEGRAM_CHAT_ID" not in settings.connections["telegram"].provider_config
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "d5c8e1a6f903"
        assert "mcpapikey" in sa.inspect(connection).get_table_names()
        assert {"channelinboundreceipt", "channelruletaskgrant", "webpushsubscription"} <= set(
            sa.inspect(connection).get_table_names()
        )
        assert "ix_downloadhistory_task_reference" in {
            index["name"] for index in sa.inspect(connection).get_indexes("downloadhistory")
        }
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO mcpapikey (key_id, user_id, owner, name, key_prefix, secret_digest, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("preserved-key", 1, "alice-identity", "升级后密钥", "fixture", "0" * 64, 100.0),
        )
    with pytest.raises(RuntimeError, match="备份"):
        command.downgrade(config, "c4e8f1a29b03")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "d5c8e1a6f903"
        assert connection.exec_driver_sql("SELECT key_id, secret_digest FROM mcpapikey").one() == (
            "preserved-key", "0" * 64,
        )
        assert connection.exec_driver_sql("SELECT event_key FROM outboxmessage").scalar_one() == "preserve-event"
    engine.dispose()


@pytest.mark.parametrize(
    "current_revision",
    ["c4e8f1a29b03", "62c91ad8b057", "f3b2d907ac54", "c3e8b5a1d942", "d5c8e1a6f903", "6e0d4b9a2f71"],
)
def test_final_metadata_and_existing_final_revision_remain_usable(tmp_path, current_revision):
    """
    首次建表后的迁移和已处于最终 head 的数据库均不重复建表，也不需要改写版本标记。
    """
    database = tmp_path / "current.sqlite"
    engine = sa.create_engine(f"sqlite:///{database}")
    load_all_models()
    Base.metadata.create_all(engine)
    config = _config(database)
    head = ScriptDirectory.from_config(config).get_current_head()
    command.stamp(config, current_revision)
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == head
        assert {"owner_identity", "task_reference"} <= {
            column["name"] for column in sa.inspect(connection).get_columns("downloadhistory")
        }
        assert "notification_progress" in {column["name"] for column in sa.inspect(connection).get_columns("outboxmessage")}
    engine.dispose()
