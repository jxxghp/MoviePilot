"""
内置文件工作流的身份固定、旧缓存兼容和跨账号同路径隔离。
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier, local
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper, StorageModuleCallPolicy
from app.chain.media import MediaChain
from app.domain.context import Context, MediaInfo
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.workflow import ActionContext
from app.workflow.actions import scan_file, scrape_file, transfer_file
from app.workflow.actions.scan_file import ScanFileAction
from app.workflow.actions.scrape_file import ScrapeFileAction
from app.workflow.actions.transfer_file import TransferFileAction
from app.workflow.storage import file_cache_keys, get_action_storage_snapshot, storage_action_invocation


@pytest.fixture
def accounts(monkeypatch):
    """
    提供两个同类型账号，允许用例在处理过程中改变顺序。
    """
    values = [StorageConf(id="nas-primary", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(values)))
    return values


class _Configuration:
    """
    使用独立字典执行真实动作缓存读改写，不接触用户配置数据库。
    """

    def __init__(self, legacy):
        """
        保留旧裸路径缓存与其他节点数据，供兼容写入断言。
        """
        self.values = {"WorkflowCache-17": {"file-action": ["/downloads/movie.mkv"] if legacy else [],
                                            "other-action": ["keep"]}}

    def get(self, key):
        """
        返回独立副本，暴露未经原子保存直接修改配置的错误。
        """
        return deepcopy(self.values.get(key))

    def update_atomically(self, key, mutation):
        """
        在本用例内实现配置端口的原子变更协议。
        """
        result, value = mutation(self.get(key))
        self.values[key] = value
        return result


def _file(storage, path="/downloads/movie.mkv"):
    """
    构造相同路径、相同文件 ID 的两个账号文件。
    """
    return FileItem(storage=storage, path=path, type="file", name=Path(path).name,
                    extension=Path(path).suffix.lstrip("."), fileid="same-id")


@pytest.mark.parametrize("outer_plugin", [False, True])
def test_scan_freezes_legacy_type_and_outputs_id_for_next_action(accounts, monkeypatch, outer_plugin):
    """
    查目录中改序后继续扫描原账号，后续动作的文件不再保留有歧义的类型。
    """
    chain = Mock()

    def root(storage, path):
        """
        在两次存储调用之间改序，检查原始参数与绑定对象。
        """
        assert storage == "nas-primary"
        accounts.reverse()
        return FileItem(storage=storage, path=path.as_posix(), type="dir")

    def files(item, recursion):
        """
        验证第二次调用与插件内部类型查询仍指向入口账号。
        """
        assert item.storage == StorageHelper().get_storage("smb").id == "nas-primary"
        assert recursion is True
        return [_file(item.storage)]

    chain.get_file_item.side_effect = root
    chain.list_files.side_effect = files
    monkeypatch.setattr(scan_file, "StorageChain", lambda: chain)
    monkeypatch.setattr(scan_file, "get_chain_runtime_config_snapshot", lambda: SimpleNamespace(
        media_extensions=(".mkv",), subtitle_extensions=(), audio_extensions=()))
    params = {"storage": "smb", "directory": "/downloads"}
    with StorageModuleCallPolicy("smb").reference_scope():
        if outer_plugin:
            accounts.reverse()
        context = ScanFileAction("scan").execute(17, params, ActionContext())
    assert context.fileitems[0].storage == "nas-primary"
    assert params == {"storage": "smb", "directory": "/downloads"}
    assert StorageHelper().get_storage("smb").id == ("nas-primary" if outer_plugin else "nas-backup")


@pytest.mark.parametrize("action_type", ["transfer", "scrape"])
@pytest.mark.parametrize("legacy_cache", [False, True])
def test_file_actions_partition_same_path_and_keep_legacy_cache_for_first_only(accounts, monkeypatch, action_type, legacy_cache):
    """
    两账号同名文件独立处理，旧路径缓存只跳过首账号；改序不能改变本次缓存归属。
    """
    originals = [_file("smb"), _file("nas-backup")]
    context = ActionContext(fileitems=originals)
    original_list = context.fileitems
    configuration = _Configuration(legacy_cache)
    seen = []

    def process(fileitem, **_kwargs):
        """
        首次处理时改序，后续文件仍使用同一账号表。
        """
        seen.append(fileitem.storage)
        if len(seen) == 1:
            accounts.reverse()
        assert StorageHelper().get_storage("smb").id == "nas-primary"
        return True, "done"

    if action_type == "transfer":
        chain = Mock()
        chain.transfer_history_repository.get_by_src.return_value = None
        chain.do_transfer.side_effect = process
        monkeypatch.setattr(transfer_file, "TransferChain", lambda: chain)
        action = TransferFileAction("file-action")
    else:
        storage = Mock()
        storage.exists.return_value = True
        media = Mock()
        media.is_audio_path.return_value = False
        media.recognize_by_path.return_value = Context(meta_info=None, media_info=MediaInfo(title="Movie"))
        scraper = Mock()
        scraper.scrape_metadata.side_effect = process
        monkeypatch.setattr(scrape_file, "StorageChain", lambda: storage)
        monkeypatch.setattr(scrape_file, "MediaChain", lambda: media)
        monkeypatch.setattr(scrape_file, "ScrapingChain", lambda: scraper)
        action = ScrapeFileAction("file-action")
    action.systemconfigoper = configuration
    assert action.execute(17, {"source": "fileitems"}, context) is context
    assert seen == (["nas-backup"] if legacy_cache else ["nas-primary", "nas-backup"])
    assert context.fileitems is original_list
    assert {item.storage for item in context.fileitems} == {"nas-primary", "nas-backup"}
    assert [item.storage for item in originals] == ["smb", "nas-backup"]
    saved = configuration.values["WorkflowCache-17"]
    expected = ["/downloads/movie.mkv"] if legacy_cache else []
    expected += [f"{storage}:/downloads/movie.mkv" for storage in seen]
    assert saved == {"file-action": expected, "other-action": ["keep"]}
    assert StorageHelper().get_storage("smb").id == "nas-backup"


@pytest.mark.parametrize("storage,expected_calls", [("nas-primary", ["nas-primary", "smb"]),
                                                    ("nas-backup", ["nas-backup"])])
def test_transfer_history_type_alias_never_hides_second_account(accounts, monkeypatch, storage, expected_calls):
    """
    旧成功历史只对首账号生效，第二账号同路径仍进入整理。
    """
    chain = Mock()
    chain.transfer_history_repository.get_by_src.side_effect = lambda _path, *, storage: SimpleNamespace(status=True) if storage == "smb" else None
    chain.do_transfer.return_value = (True, "done")
    monkeypatch.setattr(transfer_file, "TransferChain", lambda: chain)
    action = TransferFileAction("file-action")
    action.systemconfigoper = _Configuration(False)
    action.execute(17, {"source": "fileitems"}, ActionContext(fileitems=[_file(storage)]))
    assert [call.kwargs["storage"] for call in chain.transfer_history_repository.get_by_src.call_args_list] == expected_calls
    assert chain.do_transfer.call_count == (storage == "nas-backup")


def test_action_scope_restores_nested_snapshot_and_exception_state(accounts):
    """
    嵌套动作复用入口身份，异常退出恢复外层，动作结束后新请求再采用新顺序。
    """
    class Action:
        """
        采用真实动作签名的嵌套作用域探针。
        """

        @storage_action_invocation
        def inner(self, workflow_id, params, context):
            """
            检查参数、身份及缓存表后抛出异常。
            """
            assert params["storage"] == "nas-primary"
            assert get_action_storage_snapshot().get_id("smb") == "nas-primary"
            assert file_cache_keys(context.fileitems[0]) == ("nas-primary:/downloads/movie.mkv", "/downloads/movie.mkv")
            raise ValueError("fixture")

        @storage_action_invocation
        def outer(self, workflow_id, params, context):
            """
            在嵌套动作前改序，检查异常不会冲掉外层的原身份表。
            """
            accounts.reverse()
            with pytest.raises(ValueError, match="fixture"):
                self.inner(workflow_id, {"storage": "smb"}, context)
            assert StorageHelper().get_storage("smb").id == "nas-primary"
            return context

    original = _file("smb")
    Action().outer(17, {}, ActionContext(fileitems=[original]))
    assert original.storage == "smb"
    assert get_action_storage_snapshot().get_id("smb") == "nas-backup"
    assert StorageHelper().get_storage("smb").id == "nas-backup"


def test_concurrent_actions_do_not_share_alias_scope(accounts, monkeypatch):
    """
    并发动作分别使用自己的入口顺序，ContextVar 不会让另一个线程继承首项。
    """
    barrier = Barrier(2)
    local_accounts = local()
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: local_accounts.values))

    @storage_action_invocation
    def execute(_action, _workflow_id, params, context):
        """
        两线程同步交错读取账号和动作缓存键。
        """
        barrier.wait(timeout=5)
        assert params["storage"] == local_accounts.values[0].id
        assert StorageHelper().get_storage("smb").id == local_accounts.values[0].id
        assert file_cache_keys(context.fileitems[0])[0].startswith(params["storage"] + ":")
        return context

    def run(reverse):
        """
        为当前线程提供独立顺序并执行真实装饰器。
        """
        local_accounts.values = list(reversed(accounts)) if reverse else list(accounts)
        return execute(None, 17, {"storage": "smb"}, ActionContext(fileitems=[_file("smb")])).fileitems[0].storage

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, [False, True])) == ["nas-primary", "nas-backup"]


def test_remote_music_workflow_does_not_read_local_same_named_path(accounts, monkeypatch, tmp_path):
    """
    远端音频仅以远端名称识别，不能读取本机同路径文件的标签或指纹。
    """
    path = tmp_path / "Remote Artist - Remote Song.flac"
    path.write_bytes(b"unrelated local file")
    media = Mock(wraps=MediaChain())
    media.recognize_by_meta.return_value = MediaInfo(title="Remote Song")
    media.recognize_by_path.side_effect = AssertionError("remote path must not read local audio")
    scraper = Mock()
    scraper.scrape_metadata.return_value = (True, "done")
    monkeypatch.setattr(scrape_file, "MediaChain", lambda: media)
    monkeypatch.setattr(scrape_file, "ScrapingChain", lambda: scraper)
    monkeypatch.setattr(scrape_file, "StorageChain", lambda: SimpleNamespace(exists=lambda _item: True))
    read = Mock(side_effect=AssertionError("must not read local tags"))
    monkeypatch.setattr("app.application.audio.AudioMetadataHelper.read", read)
    action = ScrapeFileAction("file-action")
    action.systemconfigoper = _Configuration(False)
    action.execute(17, {}, ActionContext(fileitems=[_file("nas-backup", path.as_posix())]))
    meta = media.recognize_by_meta.call_args.args[0]
    assert meta.title == "Remote Song"
    assert scraper.scrape_metadata.call_args.kwargs["fileitem"].storage == "nas-backup"
    read.assert_not_called()
    media.recognize_by_path.assert_not_called()
