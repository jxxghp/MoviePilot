"""
刮削请求、事件批次及音乐附件在存储排序变化时的身份隔离。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper
from app.chain.scraping import ScrapingChain, _MusicScrapeFileResult
from app.chain.storage import StorageChain
from app.domain.context import MediaInfo, MusicInfo
from app.domain.metainfo import MetaInfo
from app.runtime.events import Event
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.types import EventType, MediaType


@pytest.fixture
def accounts(monkeypatch):
    """
    提供可改序的 SMB 账号，所有外部文件操作由用例独立替换。
    """
    values = [StorageConf(id="nas-primary", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(values)))
    return values


def _item(storage, path="/movies/Movie.mkv", kind="file"):
    """
    构造可复用的同路径不同账号文件项。
    """
    return FileItem(storage=storage, path=path, type=kind, name=Path(path).name)


def test_scrape_binds_parent_and_keeps_all_storage_calls_on_entry_account(accounts, monkeypatch):
    """
    识别期间改序后，父目录、后续文件查询和旧插件内部配置仍固定原账号。
    """
    chain = object.__new__(ScrapingChain)
    chain.storagechain = StorageChain()
    original = _item("smb")
    parent = _item("smb", "/movies", "dir")
    seen = []

    def run_module(_self, method, **kwargs):
        """
        记录真实存储链入口归一后的 ID，避开远端连接。
        """
        assert method == "get_file_item"
        seen.append(kwargs["storage"])
        return _item(kwargs["storage"], str(kwargs["path"]))

    def handle(**kwargs):
        """
        在多个文件查询中插入配置改序，检查父目录副本和作用域。
        """
        assert kwargs["fileitem"].storage == kwargs["parent"].storage == "nas-primary"
        accounts.reverse()
        assert StorageHelper().get_storage("smb").id == "nas-primary"
        chain.storagechain.get_file_item("smb", Path("/movies/one.nfo"))
        chain.storagechain.get_file_item(kwargs["parent"].storage, Path("/movies/two.nfo"))

    monkeypatch.setattr(StorageChain, "run_module", run_module)
    chain._handle_movie_scraping = handle
    assert chain.scrape_metadata(original, meta=MetaInfo("Movie"),
                                 mediainfo=MediaInfo(title="Movie", type=MediaType.MOVIE), parent=parent)[0]
    assert seen == ["nas-primary", "nas-primary"]
    assert original.storage == parent.storage == "smb"
    assert StorageHelper().get_storage("smb").id == "nas-backup"


def test_music_batch_canonicalizes_aliases_before_dedup_and_keeps_brother_account(accounts):
    """
    显式音轨中首账号 ID 与旧类型合并去重，第二账号同路径继续独立写入。
    """
    chain = object.__new__(ScrapingChain)
    chain.scraping_policies = Mock()
    chain.scraping_policies.option.side_effect = lambda _target, metadata: SimpleNamespace(
        is_skip=metadata in {"poster", "lyrics"}, is_overwrite=False)
    originals = [_item("smb", "/music/Track.flac"), _item("nas-primary", "/music/Track.flac"),
                 _item("nas-backup", "/music/Track.flac")]
    seen = []

    def scrape(item, _media, **_kwargs):
        """
        首次写入前改序，验证接下来音轨仍按原表映射且没有误合并兄弟账号。
        """
        seen.append(item.storage)
        if len(seen) == 1:
            accounts.reverse()
        assert StorageHelper().get_storage("smb").id == "nas-primary"
        return _MusicScrapeFileResult(metadata_success=True)

    chain._scrape_music_file = scrape
    success, message = chain.scrape_music_metadata(
        _item("nas-primary", "/music", "dir"), audio_files=originals)
    assert success and message == "已刮削 2 个音频文件"
    assert seen == ["nas-primary", "nas-backup"]
    assert [item.storage for item in originals] == ["smb", "nas-primary", "nas-backup"]
    assert StorageHelper().get_storage("smb").id == "nas-backup"


@pytest.mark.parametrize("music", [False, True])
def test_event_batch_freezes_before_expanding_paths_and_preserves_event_payload(accounts, music):
    """
    事件中的多次路径展开共享入口身份，原事件对象保持兼容，不被回调原地改写。
    """
    chain = object.__new__(ScrapingChain)
    chain.storagechain = Mock()
    chain.storagechain.get_item.return_value = True
    chain.storagechain.is_bluray_folder.return_value = False
    chain.scrape_metadata = Mock(return_value=(True, "done"))
    root = _item("smb", "/library", "dir")
    paths = [f"/library/{name}.{'flac' if music else 'mkv'}" for name in ("one", "two")]
    seen = []

    def get_file_item(*, storage, path):
        """
        第一次展开后改序，检查所有后续查询继续接收精确原账号。
        """
        seen.append(storage)
        if len(seen) == 1:
            accounts.reverse()
        assert storage == StorageHelper().get_storage("smb").id == "nas-primary"
        return _item(storage, str(path), "file" if Path(path).suffix else "dir")

    chain.storagechain.get_file_item.side_effect = get_file_item
    payload = {"fileitem": root, "file_list": paths,
               "mediainfo": MusicInfo(title="Song") if music else MediaInfo(type=MediaType.MOVIE)}
    chain.scrape_metadata_event(Event(event_type=EventType.MetadataScrape, event_data=payload))
    assert len(seen) == (2 if music else 3)
    assert set(seen) == {"nas-primary"}
    assert all(call.kwargs["fileitem"].storage == "nas-primary" for call in chain.scrape_metadata.call_args_list)
    if music:
        assert [item.storage for item in chain.scrape_metadata.call_args.kwargs["audio_files"]] == ["nas-primary"] * 2
    assert payload["fileitem"] is root and root.storage == "smb"
    assert payload["file_list"] is paths
    assert StorageHelper().get_storage("smb").id == "nas-backup"
