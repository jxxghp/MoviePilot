"""
验证 SQLite 与 PostgreSQL 备份后端的快照、恢复和离线校验。
"""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.adapters.system.backup.database import (
    PostgreSQLBackupBackend,
    SQLiteBackupBackend,
    compact_sqlite_database,
    verify_database_backup,
)


def test_sqlite_backup_includes_committed_wal_data(tmp_path: Path) -> None:
    """
    SQLite 备份应包含已提交到 WAL 的数据。
    """
    source = tmp_path / "user.db"
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE entries (value TEXT NOT NULL)")
        connection.execute("INSERT INTO entries VALUES ('from-wal')")

    engine = create_engine(f"sqlite:///{source}")
    backend = SQLiteBackupBackend(engine)
    artifact = tmp_path / "backup.db"

    backend.create(artifact)

    assert backend.verify(artifact).valid is True
    with sqlite3.connect(artifact) as connection:
        assert connection.execute("SELECT value FROM entries").fetchone() == ("from-wal",)
    engine.dispose()


def test_sqlite_backup_can_be_verified_without_active_engine(tmp_path: Path) -> None:
    """
    Doctor 等离线入口不应为校验备份而构造活动数据库引擎。
    """
    artifact = tmp_path / "backup.db"
    with sqlite3.connect(artifact) as connection:
        connection.execute("CREATE TABLE entries (value TEXT NOT NULL)")

    assert verify_database_backup(artifact, db_type="sqlite").valid is True


@pytest.mark.parametrize("journal_mode", ("delete", "wal"))
def test_sqlite_compact_reclaims_file_space_and_preserves_data(tmp_path: Path, journal_mode: str) -> None:
    """
    压缩实际减小已有库文件，并保留数据、完整性和日志模式。
    """
    database = tmp_path / "旧配置 #1.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute(f"PRAGMA journal_mode={journal_mode}").fetchone() == (journal_mode,)
        connection.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, value BLOB NOT NULL)")
        connection.executemany("INSERT INTO entries VALUES (?, ?)", [(i, b"x" * 4096) for i in range(100)])
        connection.execute("DELETE FROM entries WHERE id > 1")
    original_size = database.stat().st_size

    before, after = compact_sqlite_database(database)

    assert before == original_size
    assert after == database.stat().st_size < before
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT id, length(value) FROM entries ORDER BY id").fetchall() == [(0, 4096), (1, 4096)]
        assert connection.execute("PRAGMA freelist_count").fetchone() == (0,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA journal_mode").fetchone() == (journal_mode,)


@pytest.mark.parametrize("journal_mode", ("delete", "wal"))
@pytest.mark.parametrize("transaction", ("BEGIN", "BEGIN IMMEDIATE"))
def test_sqlite_compact_refuses_database_in_use(tmp_path: Path, journal_mode: str, transaction: str) -> None:
    """
    有活跃读写事务时立即拒绝压缩，让其他连接保留事务和数据。
    """
    database = tmp_path / "user.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()
        connection.execute("CREATE TABLE entries (value TEXT)")
        connection.execute("INSERT INTO entries VALUES ('keep')")
        connection.commit()
        original_size = database.stat().st_size
        connection.execute(transaction)
        assert connection.execute("SELECT value FROM entries").fetchone() == ("keep",)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            compact_sqlite_database(database)
        assert connection.in_transaction
        assert database.stat().st_size == original_size


def test_sqlite_compact_does_not_create_missing_database(tmp_path: Path) -> None:
    """
    配置路径指向尚不存在的数据库时直接失败。
    """
    database = tmp_path / "user.db"
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        compact_sqlite_database(database)
    assert not database.exists()


def test_sqlite_restore_replaces_database_and_removes_old_wal_files(tmp_path: Path) -> None:
    """
    恢复 SQLite 备份时替换数据库，并移除旧 WAL 与共享内存文件。
    """
    source = tmp_path / "user.db"
    backup = tmp_path / "backup.db"
    for path, value in ((source, "old"), (backup, "restored")):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE entries (value TEXT NOT NULL)")
            connection.execute("INSERT INTO entries VALUES (?)", (value,))
    source.with_name("user.db-wal").write_bytes(b"old wal")
    source.with_name("user.db-shm").write_bytes(b"old shm")

    backend = SQLiteBackupBackend(create_engine(f"sqlite:///{source}"))
    backend.restore(backup)

    with sqlite3.connect(source) as connection:
        assert connection.execute("SELECT value FROM entries").fetchone() == ("restored",)
    assert not source.with_name("user.db-wal").exists()
    assert not source.with_name("user.db-shm").exists()


class _Runner:
    """
    记录 PostgreSQL 客户端命令并生成可校验的测试归档。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(
        self,
        command: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        """
        记录命令参数并模拟成功的 pg_dump/pg_restore 结果。
        """
        command = list(command)
        self.calls.append((command, kwargs))
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, f"{command[0]} (PostgreSQL) 18.7", "")
        if "--file" in command:
            Path(command[command.index("--file") + 1]).write_bytes(b"PGDMP")
        stdout = "; archive listing" if command[:2] == ["pg_restore", "--list"] else ""
        return subprocess.CompletedProcess(command, 0, stdout, "")


class _FailedRunner:
    """
    模拟 PostgreSQL 客户端返回不可读取归档。
    """

    def __call__(
        self,
        command: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        """
        返回固定失败结果，供离线校验分支使用。
        """
        return subprocess.CompletedProcess(command, 1, "", "invalid archive")


@pytest.mark.parametrize("stderr, diagnostic", [
    ("pg_restore: error: unsupported version (1.16) in file header", "独立空库验证归档"),
    (
        "pg_restore: transaction failed",
        r"pg_restore 执行失败，退出码 1：pg_restore: transaction failed",
    ),
    ("   \n  ", r"^pg_restore 执行失败，退出码 1$"),
])
def test_postgresql_restore_failure_preserves_diagnostic(tmp_path, stderr, diagnostic):
    """
    旧客户端的归档错误提供可行的恢复路径，其他错误仍返回真实退出状态。
    """
    archive = tmp_path / "legacy.dump"
    archive.write_bytes(b"PGDMP")
    supported = _Runner()

    def runner(command, **kwargs):
        """
        只有还原命令失败，版本查询沿用真实 CLI 格式。
        """
        if "--clean" in command:
            return subprocess.CompletedProcess(command, 1, "", stderr)
        return supported(command, **kwargs)

    with pytest.raises(RuntimeError, match=diagnostic):
        _postgres_backend(runner).restore(archive)


def test_postgresql_backup_rejects_empty_archive_even_after_success(tmp_path):
    """
    进程退出成功但归档为空时，备份不能进入恢复清单。
    """
    supported = _Runner()

    def runner(command, **kwargs):
        """
        让客户端返回成功，但不产生备份数据。
        """
        result = supported(command, **kwargs)
        if "--file" in command:
            Path(command[command.index("--file") + 1]).write_bytes(b"")
        return result

    with pytest.raises(RuntimeError, match="未生成有效的备份文件"):
        _postgres_backend(runner).create(tmp_path / "empty.dump")


def _postgres_backend(runner: _Runner, *, server_major: int = 18,
                      installed_client: int | None = None) -> PostgreSQLBackupBackend:
    engine = SimpleNamespace(
        url=make_url(
            "postgresql://moviepilot:secret@database.internal:5432/moviepilot"
            "?sslmode=require"
        ),
        dispose=Mock(),
        connect=Mock(return_value=closing(SimpleNamespace(
            dialect=SimpleNamespace(server_version_info=(server_major, 14)), close=Mock(),
        ))),
    )
    def resolve(executable: str) -> str | None:
        """
        模拟 PATH 中的 18 客户端，以及可选的系统版本目录。
        """
        if not executable.startswith("/") or executable.startswith(f"/usr/lib/postgresql/{installed_client}/bin/"):
            return executable
        return None

    return PostgreSQLBackupBackend(engine, runner=runner, tool_resolver=resolve)


def test_postgresql_backup_keeps_password_out_of_command_and_file(tmp_path: Path) -> None:
    """
    PostgreSQL 密码仅通过子进程环境传入，不写入命令或备份文件。
    """
    runner = _Runner()
    backend = _postgres_backend(runner)
    artifact = tmp_path / "backup.dump"

    backend.create(artifact)

    command, kwargs = runner.calls[-1]
    assert "--format=custom" in command
    assert "secret" not in " ".join(command)
    assert kwargs["env"]["PGPASSWORD"] == "secret"
    assert kwargs["env"]["PGSSLMODE"] == "require"
    assert artifact.read_bytes() == b"PGDMP"


def test_postgresql_verify_and_restore_use_pg_restore(tmp_path: Path) -> None:
    """
    PostgreSQL 使用 pg_restore 校验归档，并在单事务中恢复。
    """
    runner = _Runner()
    backend = _postgres_backend(runner)
    artifact = tmp_path / "backup.dump"
    artifact.write_bytes(b"PGDMP")

    assert backend.verify(artifact).valid is True
    backend.restore(artifact)

    verify_command, verify_kwargs = runner.calls[0]
    restore_command, restore_kwargs = runner.calls[-1]
    assert verify_command == ["pg_restore", "--list", str(artifact)]
    assert "PGPASSWORD" not in verify_kwargs["env"]
    assert "--single-transaction" in restore_command
    assert "--clean" in restore_command
    assert restore_kwargs["env"]["PGPASSWORD"] == "secret"


def test_postgresql_16_prefers_matching_clients_for_backup_and_restore(tmp_path: Path) -> None:
    """
    服务器为 PostgreSQL 16 时使用同大版本工具，避开 PATH 中默认的 PostgreSQL 18 客户端。
    """
    runner = _Runner()
    backend = _postgres_backend(runner, server_major=16, installed_client=16)
    artifact = tmp_path / "backup.dump"

    backend.create(artifact)
    backend.restore(artifact)

    assert [cmd[0] for cmd, _ in runner.calls] == [
        "/usr/lib/postgresql/16/bin/pg_dump",
        "/usr/lib/postgresql/16/bin/pg_restore",
    ]


@pytest.mark.parametrize("server_major", [12, 13, 14, 15])
def test_older_postgresql_uses_compatible_packaged_client(tmp_path: Path, server_major: int) -> None:
    """
    升级常见旧版本时，从 PATH 中的 18 客户端回退到镜像版本目录中的 16 客户端。
    """
    runner = _Runner()
    backend = _postgres_backend(runner, server_major=server_major, installed_client=16)
    artifact = tmp_path / "backup.dump"

    backend.create(artifact)
    backend.restore(artifact)

    dump, restore = [cmd for cmd, _ in runner.calls if cmd[1:] != ["--version"]]
    assert dump[0] == "/usr/lib/postgresql/16/bin/pg_dump"
    assert restore[0] == "/usr/lib/postgresql/16/bin/pg_restore"
    assert artifact.read_bytes() == b"PGDMP"


def test_postgresql_16_rejects_unsupported_clients_before_writing(tmp_path: Path) -> None:
    """
    只有 PostgreSQL 18 工具时，数据库和归档都不应被修改。
    """
    runner = _Runner()
    backend = _postgres_backend(runner, server_major=16)
    artifact = tmp_path / "backup.dump"

    with pytest.raises(RuntimeError, match="请安装 PostgreSQL 16 客户端"):
        backend.create(artifact)
    assert not artifact.exists()
    with pytest.raises(RuntimeError, match="请安装 PostgreSQL 16 客户端"):
        backend.restore(artifact)
    assert [cmd for cmd, _ in runner.calls] == [["pg_dump", "--version"], ["pg_restore", "--version"]]
    assert all("PGPASSWORD" not in kwargs["env"] for _, kwargs in runner.calls)


def test_postgresql_backup_can_be_verified_without_active_engine(tmp_path: Path) -> None:
    """
    PostgreSQL 归档校验只依赖 pg_restore，不连接活动数据库。
    """
    runner = _Runner()
    artifact = tmp_path / "backup.dump"
    artifact.write_bytes(b"PGDMP")

    result = verify_database_backup(
        artifact,
        db_type="postgresql",
        runner=runner,
        tool_resolver=lambda executable: executable,
    )

    assert result.valid is True
    command, kwargs = runner.calls[0]
    assert command == ["pg_restore", "--list", str(artifact)]
    assert "PGPASSWORD" not in kwargs["env"]
    assert "PGSSLMODE" not in kwargs["env"]


def test_postgresql_offline_verify_rejects_invalid_archive(tmp_path: Path) -> None:
    """
    pg_restore 无法读取归档目录时备份必须判定为无效。
    """
    artifact = tmp_path / "backup.dump"
    artifact.write_bytes(b"invalid")

    result = verify_database_backup(
        artifact,
        db_type="postgresql",
        runner=_FailedRunner(),
        tool_resolver=lambda executable: executable,
    )

    assert result.valid is False
    assert result.detail == "pg_restore 退出码 1"


def test_postgresql_offline_verify_reports_missing_client(tmp_path: Path) -> None:
    """
    缺少 pg_restore 时离线校验应给出可执行的安装提示。
    """
    artifact = tmp_path / "backup.dump"
    artifact.write_bytes(b"PGDMP")

    with pytest.raises(RuntimeError, match="PostgreSQL client"):
        verify_database_backup(
            artifact,
            db_type="postgresql",
            tool_resolver=lambda _executable: None,
        )


def test_postgresql_source_install_reports_missing_native_client() -> None:
    """
    源码安装缺少 pg_dump 时，备份入口给出客户端安装提示。
    """
    runner = _Runner()
    engine = SimpleNamespace(
        url=make_url("postgresql://moviepilot:secret@database/moviepilot"),
        dispose=Mock(),
        connect=Mock(return_value=closing(SimpleNamespace(
            dialect=SimpleNamespace(server_version_info=(16, 14)), close=Mock(),
        ))),
    )
    backend = PostgreSQLBackupBackend(
        engine,
        runner=runner,
        tool_resolver=lambda _executable: None,
    )

    try:
        backend.create(Path("unused.dump"))
    except RuntimeError as error:
        assert "安装与服务端同主版本或更高的 PostgreSQL client" in str(error)
    else:
        raise AssertionError("缺少 pg_dump 时未给出安装提示")


def test_newer_postgresql_rejects_older_client_before_writing(tmp_path: Path) -> None:
    """
    服务端主版本高于客户端主版本时，应在执行备份或还原前直接报错并提示版本差异。
    """
    runner = _Runner()
    backend = _postgres_backend(runner, server_major=19)
    artifact = tmp_path / "backup.dump"

    with pytest.raises(
        RuntimeError,
        match=r"PostgreSQL 18 客户端版本低于服务端 PostgreSQL 19.*PostgreSQL 19 或更高版本",
    ):
        backend.create(artifact)
    assert not artifact.exists()
    with pytest.raises(
        RuntimeError,
        match=r"PostgreSQL 18 客户端版本低于服务端 PostgreSQL 19.*PostgreSQL 19 或更高版本",
    ):
        backend.restore(artifact)
    assert [cmd for cmd, _ in runner.calls] == [
        ["pg_dump", "--version"],
        ["pg_restore", "--version"],
    ]
    assert all("PGPASSWORD" not in kwargs["env"] for _, kwargs in runner.calls)


def test_newer_postgresql_prefers_matching_versioned_client(tmp_path: Path) -> None:
    """
    服务端为 PostgreSQL 19 且系统已安装同大版本客户端时，应直接选用该版本工具。
    """
    runner = _Runner()
    backend = _postgres_backend(runner, server_major=19, installed_client=19)
    artifact = tmp_path / "backup.dump"

    backend.create(artifact)
    backend.restore(artifact)

    assert [cmd[0] for cmd, _ in runner.calls] == [
        "/usr/lib/postgresql/19/bin/pg_dump",
        "/usr/lib/postgresql/19/bin/pg_restore",
    ]
    assert artifact.read_bytes() == b"PGDMP"


@pytest.mark.parametrize("client_version", ["19.0", "20.1"])
def test_newer_postgresql_accepts_matching_or_higher_path_client(
    tmp_path: Path,
    client_version: str,
) -> None:
    """
    PATH 中客户端主版本不低于服务端 PostgreSQL 19 时，备份和还原均可正常执行。
    """
    supported = _Runner()

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """
        返回指定版本的客户端输出，其余调用沿用基础测试执行器。
        """
        if command[1:] == ["--version"]:
            supported.calls.append((list(command), kwargs))
            return subprocess.CompletedProcess(
                command,
                0,
                f"{command[0]} (PostgreSQL) {client_version}",
                "",
            )
        return supported(command, **kwargs)

    backend = _postgres_backend(runner, server_major=19)
    artifact = tmp_path / "backup.dump"

    backend.create(artifact)
    backend.restore(artifact)

    assert artifact.read_bytes() == b"PGDMP"


def test_postgresql_dump_failure_includes_stderr_summary(tmp_path: Path) -> None:
    """
    pg_dump 返回非零退出码时，异常信息应包含压缩后的标准错误摘要。
    """
    supported = _Runner()
    stderr = (
        "pg_dump: error: aborting because of server version mismatch\n"
        "pg_dump: detail: server version: 19.0; pg_dump version: 18.7\n"
    )

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """
        仅让 pg_dump 备份命令失败，版本查询保持成功。
        """
        if "--format=custom" in command:
            return subprocess.CompletedProcess(command, 1, "", stderr)
        return supported(command, **kwargs)

    with pytest.raises(
        RuntimeError,
        match=(
            r"pg_dump 执行失败，退出码 1："
            r"pg_dump: error: aborting because of server version mismatch; "
            r"pg_dump: detail: server version: 19\.0; pg_dump version: 18\.7"
        ),
    ):
        _postgres_backend(runner).create(tmp_path / "failed.dump")


def test_postgresql_dump_failure_truncates_oversized_stderr(tmp_path: Path) -> None:
    """
    pg_dump 输出超长标准错误时，异常摘要应截断在合理长度内。
    """
    supported = _Runner()
    long_stderr = "pg_dump: error: " + ("x" * 600)

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """
        模拟 pg_dump 失败并返回超长错误文本。
        """
        if "--format=custom" in command:
            return subprocess.CompletedProcess(command, 2, "", long_stderr)
        return supported(command, **kwargs)

    with pytest.raises(RuntimeError) as exc_info:
        _postgres_backend(runner).create(tmp_path / "failed.dump")

    message = str(exc_info.value)
    assert message.startswith("pg_dump 执行失败，退出码 2：pg_dump: error: ")
    assert message.endswith("...")
    assert len(message) < 460
