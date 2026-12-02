"""
验证文件 URI 拆分及 Windows、POSIX 路径规范化。
"""

import pytest

from app.schemas.file import FileURI


def test_from_uri_keeps_windows_drive_path() -> None:
    """
    Windows 盘符路径已是绝对路径，不能再补根斜杠，否则映射网络驱动器整理会报 WinError 123。
    """
    file_uri = FileURI.from_uri("Z:/Downloads/电视剧/国产剧")

    assert file_uri.storage == "local"
    assert file_uri.path == "Z:/Downloads/电视剧/国产剧"
    assert file_uri.uri == "Z:/Downloads/电视剧/国产剧"


def test_from_uri_keeps_windows_drive_path_with_backslash() -> None:
    """
    反斜杠写法的盘符路径同样不能补根斜杠。
    """
    file_uri = FileURI.from_uri("Z:\\Downloads\\电视剧")

    assert file_uri.storage == "local"
    assert not file_uri.path.startswith("/")


def test_from_uri_keeps_posix_absolute_path() -> None:
    """
    POSIX 绝对路径保持原样。
    """
    file_uri = FileURI.from_uri("/downloads/movies")

    assert file_uri.storage == "local"
    assert file_uri.path == "/downloads/movies"


def test_from_uri_adds_root_for_relative_path() -> None:
    """
    无前导斜杠的相对路径仍补全为绝对路径。
    """
    file_uri = FileURI.from_uri("downloads/movies")

    assert file_uri.path == "/downloads/movies"


def test_from_uri_parses_storage_prefix() -> None:
    """
    带存储前缀的 URI 应拆分出存储类型并保留 POSIX 路径。
    """
    file_uri = FileURI.from_uri("u115:/media/anime")

    assert file_uri.storage == "u115"
    assert file_uri.path == "/media/anime"
    assert file_uri.uri == "u115:/media/anime"


def test_from_uri_storage_prefix_with_relative_path() -> None:
    """
    远端存储的无前导斜杠路径补全为绝对路径。
    """
    file_uri = FileURI.from_uri("rclone:media/anime")

    assert file_uri.storage == "rclone"
    assert file_uri.path == "/media/anime"


@pytest.mark.parametrize("reference", ["storage-cloud-a", "storage.cloud_2", "custom-drive", "115", "1"])
def test_instance_and_plugin_uri_round_trip(reference: str) -> None:
    """
    实例与插件前缀往返保留身份，不能退化成本地同名路径。
    """
    value = f"{reference}:/library/影片.mkv"
    assert FileURI.from_uri(value) == FileURI(storage=reference, path="/library/影片.mkv")
    assert FileURI.from_uri(value).uri == value


@pytest.mark.parametrize("value", ["C:/Movies", "C:\\Movies", "C:Movies", "Z:"])
def test_raw_split_keeps_windows_drive_semantics(value: str) -> None:
    """
    安全边界拿到原始 Windows 路径后自行校验绝对路径，不把盘符解析为存储。
    """
    assert FileURI.split_uri(value) == ("local", value)


def test_raw_split_preserves_parent_segments_and_empty_remote_root() -> None:
    """
    拆分不消除上级目录片段或空路径，避免提前规范化掩盖越界输入。
    """
    assert FileURI.split_uri("storage-a:/allowed/../secret") == ("storage-a", "/allowed/../secret")
    assert FileURI.split_uri("custom-drive:") == ("custom-drive", "")
    assert FileURI.split_uri("/library", "storage-a") == ("storage-a", "/library")
