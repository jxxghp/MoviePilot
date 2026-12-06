"""
目录、下载保存路径和清理根在同类型多实例下的身份边界。
"""

from pathlib import Path

import pytest

from app.application.directory import DirectoryHelper, validate_download_save_path
from app.application.storage import StorageHelper, StorageSnapshot
from app.schemas.file import FileItem
from app.schemas.system import StorageConf, TransferDirectoryConf


@pytest.fixture
def directory_accounts(monkeypatch):
    """
    注入同类型账号和纯内存目录，只隔离分类决策，不替换实际路径匹配实现。
    """
    accounts = [StorageConf(id=f"storage-{suffix}", type="smb") for suffix in ("a", "b")]
    directories = []
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: accounts))
    monkeypatch.setattr(DirectoryHelper, "get_dirs", staticmethod(lambda: directories))
    monkeypatch.setattr(DirectoryHelper, "media_match_rank", lambda *_args, **_kwargs: 0)
    return DirectoryHelper(), directories, accounts


def test_reference_snapshot_keeps_first_alias_without_collapsing_accounts(directory_accounts):
    """
    一次解析表不随随后改序改变；新的类型索引选择新首项，精确 ID 始终保持独立。
    """
    _, _, accounts = directory_accounts
    references = StorageHelper.get_storage_references()
    assert references == {"storage-a": "storage-a", "storage-b": "storage-b", "smb": "storage-a"}
    accounts.reverse()
    assert references["smb"] == "storage-a"
    assert StorageHelper().is_same_storage("smb", "storage-b")
    assert not StorageHelper().is_same_storage("storage-a", "storage-b")


@pytest.mark.parametrize("method,path", [
    ("get_download_dir_by_save_path", "/downloads"),
    ("get_download_dir_by_task_path", "/downloads/film/movie.mkv"),
])
def test_download_directory_matching_uses_exact_account(directory_accounts, method, path):
    """
    同名下载根按实例分别匹配，旧类型别名只匹配第一个账号。
    """
    helper, directories, _ = directory_accounts
    directories.extend([
        TransferDirectoryConf(name="家庭", storage="smb", download_path="/downloads"),
        TransferDirectoryConf(name="备份", storage="storage-b", download_path="/downloads"),
    ])
    match = getattr(helper, method)
    assert match(None, f"storage-a:{path}").name == "家庭"
    assert match(None, f"smb:{path}").name == "家庭"
    assert match(None, f"storage-b:{path}").name == "备份"
    assert match(None, f"storage-missing:{path}") is None


def test_source_path_prefilter_cannot_hide_another_accounts_directory(directory_accounts):
    """
    另一账号恰好包含源路径时，不能提前排除本账号可用的同盘回退目录。
    """
    helper, directories, _ = directory_accounts
    directories.extend([
        TransferDirectoryConf(name="家庭", storage="storage-a", download_path="/other", monitor_type="manual",
                              library_storage="storage-a", library_path="/library"),
        TransferDirectoryConf(name="备份", storage="storage-b", download_path="/incoming", monitor_type="manual",
                              library_storage="storage-b", library_path="/library"),
    ])
    result = helper.get_dir(None, storage="smb", src_path=Path("/incoming/film.mkv"))
    assert result.name == "家庭"
    assert helper.get_dir(None, storage="storage-b", target_storage="smb") is None
    assert helper._is_same_source((Path("/incoming"), "smb"), (Path("/library"), "storage-a"))
    assert not helper._is_same_source((Path("/incoming"), "storage-a"), (Path("/library"), "storage-b"))


def test_media_cleanup_root_does_not_cross_same_type_accounts(directory_accounts):
    """
    清理边界沿用首项别名兼容，但其他账号的同名根不赋予递归删除权限。
    """
    helper, directories, _ = directory_accounts
    directories.append(TransferDirectoryConf(storage="smb", download_path="/downloads"))
    assert helper.get_media_cleanup_root(FileItem(storage="storage-a", path="/downloads/film.mkv")) == Path("/downloads")
    assert helper.get_media_cleanup_root(FileItem(storage="storage-b", path="/downloads/film.mkv")) is None


def test_delayed_directory_selection_keeps_frozen_first_account_after_restart(directory_accounts):
    """
    规范 JSON 恢复身份表后再改序，延迟目录匹配和返回引用仍指向原首账号。
    """
    _, directories, accounts = directory_accounts
    directories.extend([
        TransferDirectoryConf(name="原首项", storage="smb", download_path="/incoming", monitor_type="manual",
                              library_storage="smb", library_path="/library"),
        TransferDirectoryConf(name="另一账号", storage="storage-b", download_path="/incoming", monitor_type="manual",
                              library_storage="storage-b", library_path="/library"),
    ])
    snapshot = StorageSnapshot.from_payload(StorageSnapshot(accounts).to_payload())
    accounts.reverse()
    helper = DirectoryHelper(storage_snapshot=snapshot)
    selected = helper.get_dir(None, storage="storage-a", src_path=Path("/incoming/movie.mkv"))
    assert selected.name == "原首项"
    assert selected.storage == selected.library_storage == "storage-a"
    assert directories[0].storage == directories[0].library_storage == "smb"
    assert DirectoryHelper().get_dir(None, storage="storage-a") is None


def test_download_path_requires_identity_when_legacy_path_is_ambiguous(directory_accounts):
    """
    旧裸路径唯一时仍恢复远端身份，多账号同路径时明确拒绝猜测，不影响显式选择。
    """
    _, directories, _ = directory_accounts
    directories.append(TransferDirectoryConf(name="家庭", storage="smb", download_path="/downloads"))
    assert validate_download_save_path("/downloads/film") == "storage-a:/downloads/film"
    directories.append(TransferDirectoryConf(name="备份", storage="storage-b", download_path="/downloads"))
    with pytest.raises(ValueError, match="匹配多个存储"):
        validate_download_save_path("/downloads/film")
    assert validate_download_save_path("smb:/downloads/film") == "storage-a:/downloads/film"
    assert validate_download_save_path("storage-b:/downloads/film") == "storage-b:/downloads/film"
    assert validate_download_save_path("备份") == "storage-b:/downloads"
    with pytest.raises(ValueError, match="允许的下载目录"):
        validate_download_save_path("storage-missing:/downloads/film")
    with pytest.raises(ValueError, match="上级目录"):
        validate_download_save_path("storage-b:/downloads/../secret")


def test_plugin_prefix_and_embedded_uri_directory_are_supported(directory_accounts):
    """
    插件类型与已保存的 URI 形式目录沿用同一实例解析，不被当成本地路径。
    """
    helper, directories, accounts = directory_accounts
    accounts.append(StorageConf(id="storage-plugin", type="custom-drive"))
    directories.append(TransferDirectoryConf(name="插件", download_path="custom-drive:/downloads"))
    assert validate_download_save_path("插件") == "storage-plugin:/downloads"
    assert helper.get_download_dir_by_save_path(None, "storage-plugin:/downloads").name == "插件"
