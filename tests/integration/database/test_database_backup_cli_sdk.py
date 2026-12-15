"""
验证数据库备份命令与插件 SDK 的授权边界和参数传递。
"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from app import cli as cli_module
from app.application.backup import BackupArtifact, BackupVerification
from app.cli import cli
from app.sdk import database as database_sdk
from app.startup.composition import database as database_composition

NAME = "moviepilot_v3.0.0_sqlite_20260819_030000.db"


def _artifact(tmp_path: Path) -> BackupArtifact:
    """
    创建供 CLI 和 SDK 读取的本地测试制品。
    """
    path = tmp_path / NAME
    path.write_bytes(b"snapshot")
    return BackupArtifact(NAME, "sqlite", datetime(2026, 8, 19, 3, 0), path, 8)


def test_cli_backup_list_and_verify_use_local_governance(tmp_path: Path, monkeypatch) -> None:
    """
    备份、列举和校验命令统一调用本地数据库治理入口。
    """
    governance = Mock()
    governance.create_backup.return_value = _artifact(tmp_path)
    governance.list_backups.return_value = (governance.create_backup.return_value,)
    governance.verify_backup.return_value = BackupVerification(True, "integrity_check")
    monkeypatch.setattr(cli_module, "build_database_governance", lambda: governance)

    backup = CliRunner().invoke(cli, ["database", "backup"])
    listed = CliRunner().invoke(cli, ["database", "list"])
    verified = CliRunner().invoke(cli, ["database", "verify", NAME])

    assert backup.exit_code == 0, backup.output
    assert "name\tdb_type\tcreated_at\tsize\tpath" in backup.output
    assert NAME in backup.output
    assert listed.exit_code == 0 and NAME in listed.output
    assert verified.exit_code == 0 and "校验通过" in verified.output


def test_cli_restore_requires_explicit_offline_confirmation(tmp_path: Path, monkeypatch) -> None:
    """
    恢复命令只有收到显式确认才调用数据库恢复入口。
    """
    governance = Mock()
    governance.restore_backup.return_value = _artifact(tmp_path)
    monkeypatch.setattr(cli_module, "build_database_governance", lambda: governance)

    rejected = CliRunner().invoke(cli, ["database", "restore", NAME])
    restored = CliRunner().invoke(cli, ["database", "restore", NAME, "--confirm"])

    assert rejected.exit_code == 1
    governance.restore_backup.assert_called_once_with(NAME)
    assert restored.exit_code == 0 and "还原完成" in restored.output


def test_cli_compact_requires_confirmation_and_stopped_backend(tmp_path: Path, monkeypatch) -> None:
    """
    确认参数和受管后端活动检查通过后，CLI 才开始 SQLite 压缩。
    """
    database = tmp_path / "user.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE entries (value BLOB NOT NULL)")
        connection.execute("INSERT INTO entries VALUES (zeroblob(32768))")
        connection.execute("DELETE FROM entries")
    before = database.stat().st_size
    get_engine = Mock()
    runtime_settings = {"DB_TYPE": "sqlite", "DB_SQLITE_PATH": database}
    monkeypatch.setattr(database_composition, "get_engine", get_engine)
    monkeypatch.setattr(database_composition, "get_runtime_setting", runtime_settings.__getitem__)
    compact = Mock(wraps=cli_module.compact_database)
    backend_process = Mock(side_effect=(object(), None))
    monkeypatch.setattr(cli_module, "compact_database", compact)
    monkeypatch.setattr(cli_module, "_backend_runtime", lambda: {})
    monkeypatch.setattr(cli_module, "_get_process", backend_process)

    runner = CliRunner()
    rejected = runner.invoke(cli, ["database", "compact"])
    busy = runner.invoke(cli, ["database", "compact", "--confirm"])
    compacted = runner.invoke(cli, ["database", "compact", "--confirm"])

    assert rejected.exit_code == 1 and "必须使用 --confirm" in rejected.output
    assert busy.exit_code == 1 and "MoviePilot 正在运行" in busy.output
    assert compacted.exit_code == 0, compacted.output
    after = database.stat().st_size
    assert after < before
    assert f"{before:,} 字节变为 {after:,} 字节" in compacted.output
    compact.assert_called_once_with()
    get_engine.assert_not_called()


def test_cli_compact_rejects_postgresql_without_initializing_engine(monkeypatch) -> None:
    """
    PostgreSQL 配置下直接拒绝压缩，不连接后端数据库。
    """
    get_engine = Mock()
    monkeypatch.setattr(cli_module, "_backend_runtime", lambda: {})
    monkeypatch.setattr(database_composition, "get_engine", get_engine)
    monkeypatch.setattr(database_composition, "get_runtime_setting", {"DB_TYPE": "postgresql"}.__getitem__)
    result = CliRunner().invoke(cli, ["database", "compact", "--confirm"])
    assert result.exit_code == 1 and "仅支持 SQLite" in result.output
    get_engine.assert_not_called()


def test_sdk_exposes_backup_without_restore_or_policy_controls(tmp_path: Path, monkeypatch) -> None:
    """
    插件 SDK 仅公开备份创建、列举与校验，不开放恢复和删除权限。
    """
    governance = Mock()
    artifact = _artifact(tmp_path)
    verification = BackupVerification(True, "integrity_check")
    governance.create_backup.return_value = artifact
    governance.list_backups.return_value = (artifact,)
    governance.verify_backup.return_value = verification
    monkeypatch.setattr(database_sdk, "_get_database_governance", lambda: governance)

    assert database_sdk.create_backup() == artifact
    assert database_sdk.list_backups() == (artifact,)
    assert database_sdk.verify_backup(NAME) == verification
    assert not hasattr(database_sdk, "get_database_governance")
    assert not hasattr(database_sdk, "restore_backup")
    assert not hasattr(database_sdk, "delete_backup")


def test_sdk_rejects_invalid_name_at_host_boundary(monkeypatch) -> None:
    """
    插件传入的非法备份名称由宿主边界拒绝并传播异常。
    """
    governance = Mock()
    governance.verify_backup.side_effect = ValueError("数据库备份文件名无效")
    monkeypatch.setattr(database_sdk, "_get_database_governance", lambda: governance)

    with pytest.raises(ValueError, match="文件名"):
        database_sdk.verify_backup("../../user.db")
