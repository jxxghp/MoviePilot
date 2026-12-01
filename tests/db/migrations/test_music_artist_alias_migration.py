"""
验证艺人规范名映射表迁移的幂等创建与回滚。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_music_artist_alias_migration_creates_index_and_supports_downgrade(monkeypatch):
    """
    迁移创建带复合唯一约束和别名索引的映射表，且重复执行不会改变结构。
    """
    migration = importlib.import_module("database.versions.a6d9e4c2b731_music_artist_alias")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration,
            "op",
            Operations(MigrationContext.configure(connection)),
        )

        migration.upgrade()
        migration.upgrade()

        inspector = sa.inspect(connection)
        assert "musicartistalias" in inspector.get_table_names()
        assert {
            "alias_locale",
            "alias_type",
            "alias_primary",
            "display_name",
        } <= {item["name"] for item in inspector.get_columns("musicartistalias")}
        unique_constraints = {
            item["name"]: tuple(item["column_names"]) for item in inspector.get_unique_constraints("musicartistalias")
        }
        assert unique_constraints["ux_musicartistalias_artist_key"] == (
            "musicbrainz_artist_id",
            "alias_key",
        )
        assert "ix_musicartistalias_alias_key" in {item["name"] for item in inspector.get_indexes("musicartistalias")}

        migration.downgrade()
        assert "musicartistalias" not in sa.inspect(connection).get_table_names()
