"""
StorageChain 严格查询的三态传播合同。
"""

from pathlib import Path
from unittest.mock import Mock

import pytest

from app.chain.storage import StorageChain
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages.local import LocalStorage
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult


def test_storage_chain_strict_query_distinguishes_absent_and_failure() -> None:
    """
    严格查询用 None 表示确认不存在，并原样传播 provider 查询失败。
    """
    chain = object.__new__(StorageChain)
    chain._module_dispatcher = Mock()
    chain._module_dispatcher.dispatch_strict.return_value = FileItemQueryResult(item=None)

    assert chain.get_file_item_strict("plugin", Path("/missing.mkv")) is None

    chain._module_dispatcher.dispatch_strict.side_effect = StorageQueryError(
        "provider lookup failed"
    )
    with pytest.raises(StorageQueryError, match="provider lookup failed"):
        chain.get_file_item_strict("plugin", Path("/unknown.mkv"))


def test_filemanager_storage_query_uses_strict_storage_adapter(monkeypatch) -> None:
    """
    宿主存储 provider 必须调用 get_item_strict，不能回退会吞错的 get_item。
    """
    module = object.__new__(FileManagerModule)
    module._support_storages = ["local"]
    storage = Mock()
    storage.get_item_strict.side_effect = StorageQueryError("local stat failed")
    monkeypatch.setattr(
        module,
        "_FileManagerModule__get_storage_oper",
        lambda _storage: storage,
    )

    with pytest.raises(StorageQueryError, match="local stat failed"):
        module.get_file_item("local", Path("/library/old.mkv"))

    storage.get_item.assert_not_called()


def test_storage_image_link_uses_local_storage_adapter(monkeypatch, tmp_path) -> None:
    """
    图片复用经存储链、模块派发和存储适配器建立真实硬链接，避免重复上传。
    """
    module = object.__new__(FileManagerModule)
    module._support_storages = ["local"]
    storage = object.__new__(LocalStorage)
    lookup = Mock(return_value=storage)
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", lookup)
    chain = object.__new__(StorageChain)
    chain._module_dispatcher = Mock()
    chain._module_dispatcher.dispatch.side_effect = lambda method, **kwargs: getattr(module, method)(**kwargs)
    source = tmp_path / "backdrop.jpg"
    source.write_bytes(b"artwork")
    target = tmp_path / "fanart.jpg"
    fileitem = FileItem(storage="local", path=str(source), name=source.name, type="file")

    assert chain.link_file(fileitem, target) is True

    lookup.assert_called_once_with("local", "link")
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_ino == source.stat().st_ino


def test_filemanager_image_link_rejects_unavailable_storage(monkeypatch) -> None:
    """
    存储没有注册硬链接能力时返回 False，让刮削链从下载副本回退上传。
    """
    module = object.__new__(FileManagerModule)
    module._support_storages = ["local"]
    lookup = Mock(return_value=None)
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", lookup)
    target = Path("/library/fanart.jpg")
    source = FileItem(storage="unregistered", path="/library/backdrop.jpg", type="file")

    assert module.link_file(source, target) is False
    lookup.assert_not_called()

    assert module.link_file(source.model_copy(update={"storage": "local"}), target) is False
    lookup.assert_called_once_with("local", "link")


def test_confirmed_directory_listing(monkeypatch, tmp_path: Path) -> None:
    """用真实本地提供方区分空目录、普通文件、软链接和缺失的目录回执。"""
    module = object.__new__(FileManagerModule)
    module._support_storages = ["local"]
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", lambda _: object.__new__(LocalStorage))
    chain = object.__new__(StorageChain)
    chain._module_dispatcher = Mock()
    chain._module_dispatcher.dispatch_strict.side_effect = lambda method, **kwargs: getattr(module, method)(**kwargs)
    root = tmp_path.resolve()
    parent = FileItem(storage="local", type="dir", path=str(root))
    assert chain.list_files_strict(parent) == []
    (root / "sample.mkv").write_bytes(b"test")
    (root / "link").symlink_to(root)
    item, = chain.list_files_strict(parent)
    assert item.name == "sample.mkv" and item.size == 4
    with pytest.raises(StorageQueryError):
        chain.list_files_strict(item)
    with pytest.raises(StorageQueryError):
        chain.list_files_strict(parent.model_copy(update={"storage": "absent"}))


def test_cloud_directory_rejects_incomplete_pages(monkeypatch) -> None:
    """云盘正常空目录可确认，分页异常不能以部分或空清单冒充成功。"""
    from app.modules.filemanager.storages.alipan import AliPan
    from app.modules.filemanager.storages.u115 import U115Pan

    folder = FileItem(type="dir", path="/sample/", fileid="123", drive_id="example")
    ali = object.__new__(AliPan)
    cloud = object.__new__(U115Pan)
    monkeypatch.setattr(ali, "_request_api", Mock(side_effect=[
        {"items": []}, {"items": [], "next_marker": "next"}, {"code": "Busy"},
        {"items": [], "next_marker": "repeat"}, {"items": [], "next_marker": "repeat"},
    ]))
    monkeypatch.setattr(cloud, "_request_api", Mock(side_effect=[[], {}, [None]]))
    for provider in (ali, cloud):
        assert provider.list_strict(folder) == []
        for _ in range(2):
            with pytest.raises(StorageQueryError):
                provider.list_strict(folder)


def test_openlist_rejects_partial_or_malformed_directories(monkeypatch) -> None:
    """空目录允许显式 null，后续分页出错或返回无效类型时不能把残缺结果写入索引。"""
    from app.modules.filemanager.storages.alist import Alist

    folder = FileItem(type="dir", path="/movies/")
    storage = object.__new__(Alist)
    item = {"name": "sample.mp4", "is_dir": False, "size": 4, "modified": "2026-01-01T00:00:00Z", "thumb": ""}
    monkeypatch.setattr(storage, "_list_page", Mock(side_effect=[
        {"total": 0, "content": None}, {"total": 0}, {"total": 0, "content": {}},
        {"total": 2, "content": [item]}, None,
        {"total": 2, "content": [item]}, {"total": 3, "content": [item]},
    ]))
    assert storage.list_strict(folder) == []
    for _ in range(4):
        with pytest.raises(StorageQueryError):
            storage.list_strict(folder)
