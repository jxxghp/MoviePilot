"""
固定 RP 通行密钥的数据库迁移、幂等与安全回退边界。
"""
import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


@pytest.fixture
def migration_database(monkeypatch):
    """
    只在内存 SQLite 中构造旧表，不访问本地运行实例或真实凭据。
    """
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE passkey (id INTEGER PRIMARY KEY, credential_id TEXT, user_id INTEGER)"))
        connection.execute(sa.text("INSERT INTO passkey VALUES (1, 'synthetic-web-key', 11)"))
        migration = importlib.import_module("database.versions.bd47f1c9e2a6_native_passkey_rp")
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        yield migration, connection
    engine.dispose()


def test_upgrade_preserves_legacy_credentials_and_supports_roundtrip(migration_database):
    """
    升级不改变旧记录；可重复升级、无原生凭据时回退，并重新升级。
    """
    migration, connection = migration_database
    migration.upgrade()
    migration.upgrade()
    row = connection.execute(sa.text("SELECT credential_id, rp_id, platform, user_handle FROM passkey WHERE id=1")).one()
    assert tuple(row) == ("synthetic-web-key", None, None, None)
    assert "ix_passkey_rp_id" in {item["name"] for item in sa.inspect(connection).get_indexes("passkey")}
    migration.downgrade()
    assert {item["name"] for item in sa.inspect(connection).get_columns("passkey")} == {"id", "credential_id", "user_id"}
    migration.upgrade()
    assert connection.execute(sa.text("SELECT rp_id FROM passkey WHERE id=1")).scalar_one() is None


def test_downgrade_refuses_to_reclassify_native_as_web(migration_database):
    """
    存在原生凭据时拒绝有损回退，不能把固定 RP 凭据静默降格成网页记录。
    """
    migration, connection = migration_database
    migration.upgrade()
    connection.execute(sa.text("INSERT INTO passkey (id, credential_id, user_id, rp_id) VALUES (2, 'native-key', 11, 'movie-pilot.org')"))
    with pytest.raises(RuntimeError, match="删除原生通行密钥"):
        migration.downgrade()
    assert connection.execute(sa.text("SELECT COUNT(*) FROM passkey")).scalar_one() == 2
    assert "rp_id" in {item["name"] for item in sa.inspect(connection).get_columns("passkey")}
