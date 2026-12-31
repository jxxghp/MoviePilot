"""
组合每次只执行一批的索引进程。扫描端不装配数据库、调度器、插件宿主或成员上下文。
"""

from collections.abc import Callable, Iterator
from contextvars import Context
from pathlib import Path
from threading import Lock
from typing import Any

from pydantic import TypeAdapter

from app.adapters.cache.backends import configure_platform_cache
from app.adapters.system import indexworker, locallibrary
from app.adapters.system.readonlystorage import StorageDirectory, configure_storage_reader, storage_account
from app.adapters.system.workers import runner
from app.adapters.system.workers.process import workspace
from app.adapters.system.workers.protocol import Channel
from app.application.localindex import LocalIndexCandidate, prepare_local_index
from app.application.localrefresh import LocalScanStopped, is_local_scan_stopped
from app.application.mediaserver import (
    LocalEntryRow,
    LocalIndexBatch,
    LocalVersionRow,
    MediaLibraryScope,
    MediaServerQueryError,
    MediaServerRepository,
    MediaServerSyncItem,
    current_library_scope,
    library_change_path,
    media_library_scope,
)
from app.application.storage import scan_storage_accounts
from app.domain.meta import customization, releasegroup, variant, words
from app.domain.meta.runtime import configure_recognition_runtime, get_audio_extensions, get_media_extensions
from app.runtime.gc import release_task_memory
from app.runtime.log import logger
from app.runtime.settings import configure_runtime_setting_provider, get_runtime_setting
from app.runtime.thread import ThreadHelper
from app.runtime.workers.manager import WorkerSpec
from app.schemas.file import FileItem
from app.schemas.system import StorageConf


def _check() -> None:
    """
    扫描、读取候选、写入数据库和提交前共用同一停止信号。
    """
    if is_local_scan_stopped():
        raise LocalScanStopped()


def _write_candidate(root: Path, candidate: LocalIndexCandidate, staged: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """
    将大字段按分库和行类型拆开，主进程比对目录摘要时无需读取清单、卡片和详情。
    """
    batches = []
    for batch in candidate.batches:
        files = staged[batch.library]
        number = files["number"]
        batches.append(dict(
            library=batch.library, scope_key=batch.scope_key, fingerprint=batch.fingerprint, manifest=batch.manifest,
            base_fingerprint=batch.base_fingerprint,
            removed_directories=indexworker.write_rows(root / f"{number}.removed", batch.removed_directories),
            works=indexworker.write_rows(root / f"{number}.works", batch.works), **files,
        ))
    return dict(revisions=candidate.revisions, reused=candidate.reused, selected=candidate.selected,
                incremental=candidate.incremental, skipped=candidate.skipped, batches=batches,
                items=indexworker.write_rows(root / "items", candidate.items))


def _directory(row: dict[str, Any]) -> dict[str, Any]:
    """
    还原目录清单和卡片列的原始 UTF-8 字节，保持数据库摘要与扫描端一致。
    """
    row["listing"] = row["listing"].encode()
    row["cards"] = row["cards"].encode()
    return row


def _candidate(root: Path, data: dict[str, Any]) -> LocalIndexCandidate:
    """
    只解码目录编号和摘要，详情及兼容投影随数据库批次解码。
    """
    rows = indexworker.ScanRows
    batches = []
    for batch in data["batches"]:
        # 复核时掉线的库不参与提交，剩余库仍按写出时的原编号定位。
        number = int(batch["number"])
        digests = rows(root / f"{number}.digests", batch["digests"], tuple, _check)
        batches.append(LocalIndexBatch(
            library=batch["library"], scope_key=batch["scope_key"], fingerprint=batch["fingerprint"], manifest=batch["manifest"],
            base_fingerprint=batch["base_fingerprint"],
            removed_directories=frozenset(rows(root / f"{number}.removed", batch["removed_directories"], str, _check)),
            works=frozenset(rows(root / f"{number}.works", batch["works"], str, _check)),
            directories={key: {"digest": digest} for key, digest in digests},
            directory_rows=rows(root / f"{number}.directories", batch["directories"], _directory, _check),
            entries=rows(root / f"{number}.entries", batch["entries"], TypeAdapter(LocalEntryRow).validate_python, _check),
            versions=rows(root / f"{number}.versions", batch["versions"], TypeAdapter(LocalVersionRow).validate_python, _check),
        ))
    return LocalIndexCandidate(
        items=rows(root / "items", data["items"], TypeAdapter(MediaServerSyncItem).validate_python, _check),
        batches=batches, revisions=data["revisions"], reused=data["reused"], incremental=data["incremental"],
        selected=set(data["selected"]) if data["selected"] is not None else None, skipped=data["skipped"],
    )


def _settings() -> dict[str, Any]:
    """
    仅传递本地识别和文件缓存需要的配置，不加载宿主的其它业务设置。
    """
    return dict(CONFIG_PATH=str(locallibrary.library_config_path()),
                MUSIC_ENABLE=get_runtime_setting("MUSIC_ENABLE", True), MUSIC_CUE_ENABLE=get_runtime_setting("MUSIC_CUE_ENABLE", True),
                RUST_ACCEL=get_runtime_setting("RUST_ACCEL", False), media=get_media_extensions(), audio=get_audio_extensions(),
                customization=customization.get_customization(), variants=variant.get_content_variant_rules(),
                groups=releasegroup.get_custom_release_groups(), words=words.get_custom_words())


def _accounts(scope: MediaLibraryScope) -> tuple[dict[str, StorageConf], dict[str, StorageDirectory]]:
    """
    只向扫描进程提供本次涉及的 SMB 账号，其它提供方保留宿主会话和鉴权逻辑。
    """
    accounts = {}
    proxies = {}
    for folder in scope.catalog.folders:
        try:
            if directory := folder.remote:
                account = storage_account(directory.storage, directory.kind)
                if directory.kind != "smb":
                    proxies[folder.id] = directory
                    account = StorageConf(id=account.id, type=account.type)
                accounts[folder.storage] = account
        except OSError:
            continue
    return accounts, proxies


_artwork_lock = Lock()
_artwork_pending: dict[str, tuple[locallibrary.LocalFolder, dict[str, Any], str]] = {}
_artwork_active = False


def _warm_published() -> None:
    """
    串行消费最新发布的分库清单，避免后台任务保留请求上下文或索引工作集。
    """
    global _artwork_active
    generated = 0
    while True:
        with _artwork_lock:
            if not _artwork_pending or is_local_scan_stopped():
                _artwork_pending.clear()
                _artwork_active = False
                break
            key = next(iter(_artwork_pending))
            folder, manifest, revision = _artwork_pending.pop(key)

        def stopped() -> bool:
            """
            新一代已发布时放弃旧清单中尚未处理的图片。
            """
            with _artwork_lock:
                return key in _artwork_pending or is_local_scan_stopped()

        try:
            generated += locallibrary.warm_artwork(folder, manifest, revision, stopped)
        except Exception as exc:
            logger.debug("跳过不可用的本地媒体缩略图清单：%s", type(exc).__name__)
    # 只在确实生成过缩略图时，由解码线程在整个队列排空后归还空闲页。
    if generated:
        release_task_memory()


def _queue_artwork(folders: list[locallibrary.LocalFolder], receipts: dict[str, Any], revision: str) -> None:
    """
    仅在索引成功提交后调度缩略图生成，线程池关闭不改变本次索引结果。

    :param folders: 本次扫描涉及的分库
    :param receipts: 已提交的目录清单回执
    :param revision: 分库配置版本
    """
    global _artwork_active
    with _artwork_lock:
        for folder in folders:
            if folder.id in receipts:
                _artwork_pending[folder.id] = folder, receipts[folder.id]["directories"], revision
        if _artwork_active or not _artwork_pending:
            return
        _artwork_active = True
        try:
            Context().run(ThreadHelper().submit, _warm_published)
        except RuntimeError:
            _artwork_pending.clear()
            _artwork_active = False


def execute_local_index(scope: MediaLibraryScope, repository: MediaServerRepository, expected: dict[str, str],
                        progress: Callable[..., None]) -> tuple[int, int, int]:
    """
    进程返回后独立复核配置、根目录和提交代，原子写入关系和作品，退出时清理候选文件。
    """
    progress(value=0, text="正在启动本地媒体库索引进程")
    _check()
    settings = _settings()
    accounts, proxies = _accounts(scope)
    catalog = scope.catalog
    catalog.begin_scan()
    committed = repository.local_revisions(expected)
    paths = [("local", str(entry)) if isinstance(entry, Path) else (entry[0], str(entry[1])) for entry in scope.changed_paths]
    with workspace(Path(settings["CONFIG_PATH"]), "index-") as temporary:
        request = dict(root=str(temporary), settings=settings, accounts=list(accounts.values()), revision=catalog.revision,
                       library_id=scope.library_id, incremental=scope.incremental, recheck_metadata=scope.recheck_metadata,
                       paths=paths, expected=expected, committed=committed)
        try:
            data = runner.run(WorkerSpec("localmedia.index", heavy=True), request, check=_check, progress=progress,
                              handler=lambda query: indexworker.read_storage(proxies, query, temporary))
            result = _candidate(Path(temporary), data)
            receipts = data["receipts"]
            if receipts.keys() != result.revisions.keys() | result.reused.keys():
                raise MediaServerQueryError("本地媒体库清单不完整")
            _check()
            catalog.verify_scan(receipts)
        except (OSError, ValueError, KeyError) as exc:
            raise MediaServerQueryError("本地媒体库索引进程未能完成校准") from exc
        if settings != _settings() or accounts != _accounts(scope)[0]:
            raise MediaServerQueryError("媒体库识别或存储配置已变化")
        if result.reused and not result.reused.items() <= repository.local_revisions(expected).items():
            raise MediaServerQueryError("本地媒体库已被其他任务更新")
        _check()

        def check_commit() -> None:
            """
            分批写入耗时较长时，最后再检查本地配置文件修订号与停止信号，不在事务内访问远端存储。
            """
            catalog.require_current_configuration()
            _check()

        changed = removed = 0
        if result.revisions:
            changed, removed = repository.replace_local(
                result.items, result.selected, result.revisions, batches=result.batches, expected=expected,
                incremental=result.incremental, before_commit=check_commit,
            )
        catalog.publish_scan(receipts)
        _queue_artwork(catalog.folders, receipts, catalog.revision)
        return changed, removed, result.skipped


class _ShareReader:
    """
    子进程专用 SMB 读取入口，直接复用文件管理的严格查询与连接实现。
    """

    @staticmethod
    def _share(storage: str | None) -> Any:
        """
        仅按本轮绑定的实例号取得连接，子进程退出时由系统释放连接和缓存。
        """
        from app.modules.filemanager.storages.smb import SMB

        if not storage:
            raise OSError("缺少存储实例")
        storage_account(storage, "smb")
        return SMB(storage)

    def get_file_item_strict(self, storage: str, path: Path) -> FileItem | None:
        """
        查询本轮分库根的精确属性。
        """
        item: FileItem | None = self._share(storage).get_item_strict(path)
        return item

    def list_files_strict(self, fileitem: FileItem) -> list[FileItem]:
        """
        取得单层完整目录，拒绝不完整返回。
        """
        rows = self._share(fileitem.storage).list_strict(fileitem)
        if not isinstance(rows, list):
            raise OSError("未收到完整的目录清单")
        return rows

    def supports_file_stream(self, storage: str) -> bool:
        """
        本读取器只装配可随机读取的 SMB 实例。
        """
        return storage_account(storage).type == "smb"

    def get_file_stream_url(self, fileitem: FileItem) -> None:
        """
        SMB 描述文件直接通过句柄读取。
        """
        return None

    def open_file_stream(self, fileitem: FileItem) -> tuple[Any, int] | None:
        """
        打开受限的 SMB 文件流，由只读目录负责关闭。
        """
        stream: tuple[Any, int] | None = self._share(fileitem.storage).open_file_stream(fileitem)
        return stream


def _configure(settings: dict[str, Any], accounts: list[StorageConf]) -> None:
    """
    仅在独立解释器中绑定文件缓存、识别规则和本轮账号，避免启动完整后端。
    """
    from types import SimpleNamespace

    from app.adapters.system import rust

    runtime = SimpleNamespace(CONF=SimpleNamespace(threadpool=1), **settings)
    configure_runtime_setting_provider(lambda key: getattr(runtime, key))
    configure_platform_cache(backend_type_provider=lambda: "memory")
    configure_storage_reader(_ShareReader, lambda: accounts)
    configure_recognition_runtime(media_extensions_provider=lambda: settings["media"],
                                  audio_extensions_provider=lambda: settings["audio"], accelerator=rust)
    customization.configure_customization_provider(lambda: settings["customization"])
    variant.configure_content_variant_provider(lambda: settings["variants"])
    releasegroup.configure_release_groups_provider(lambda: settings["groups"])
    words.configure_custom_words_provider(lambda: settings["words"])


def _scan(request: dict[str, Any], output: Channel) -> dict[str, Any]:
    """
    执行一次后台校准，写出候选后只通过管道返回摘要。
    """
    from app.modules.localmedia.library import LocalCatalog

    def progress(value: float, text: str) -> None:
        """
        将管理员可见的进度交给宿主队列。
        """
        output.send("progress", dict(value=value, text=text))

    scope = current_library_scope()
    if not scope or not scope.background:
        raise MediaServerQueryError("扫描缺少后台作用域")
    root = Path(request["root"])
    staged: dict[str, dict[str, Any]] = {}

    def stage(library: str, rows: Iterator[tuple[dict[str, Any], list[LocalVersionRow]]],
              entries: Iterator[LocalEntryRow]) -> None:
        """
        逐库生成文件并只保留编号与摘要，避免全量关系行与源快照同时驻留。
        """
        number = len(staged)
        files = indexworker.write_directories(root, number, rows)
        staged[library] = dict(number=number, entries=indexworker.write_rows(root / f"{number}.entries", entries), **files)

    scope.catalog = catalog = LocalCatalog(scope, stage=stage)
    if request["revision"] != catalog.revision or not catalog.folders:
        raise MediaServerQueryError("本地媒体库配置已变化")
    # 扫描期间持有代理目录，超过最近使用缓存容量时仍须保持同一账号和只读通道。
    proxies = []
    for folder in catalog.folders:
        if folder.storage != "local" and folder.storage_type != "smb":
            try:
                tree = locallibrary.folder_tree(folder)
                if isinstance(tree, locallibrary.StorageTree) and tree.directory.kind != "smb":
                    tree.directory = indexworker.ProxyDirectory(tree.directory, folder.id, output, root)
                    proxies.append(tree)
            except OSError:
                continue
    candidate = prepare_local_index(scope, request["expected"], request["committed"], progress,
                                    lambda: catalog.view.libraries(), lambda key: catalog.items(key, 0, -1))
    data = _write_candidate(root, candidate, staged)
    data["receipts"] = catalog.scan_receipts(candidate.revisions, candidate.reused)
    return data


def build(request: dict[str, Any], output: Channel) -> dict[str, Any]:
    """
    仅在媒体库子进程绑定本轮配置和授权范围，退出前关闭存储上下文。
    """
    accounts = [StorageConf.model_validate(row) for row in request["accounts"]]
    _configure(request["settings"], accounts)
    changed = frozenset(library_change_path(storage, Path(path)) for storage, path in request["paths"])
    with scan_storage_accounts(accounts), media_library_scope(
        background=True, refresh=True, library_id=request["library_id"], incremental=request["incremental"],
        recheck_metadata=request["recheck_metadata"], changed_paths=changed,
    ):
        return _scan(request, output)
