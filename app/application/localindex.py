"""
准备本地索引候选与兼容投影。扫描调用方负责核对并发布，准备阶段不写入业务数据库。
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from app.application.localrefresh import LocalScanStopped, is_local_scan_stopped
from app.application.mediaserver import LocalIndexBatch, MediaLibraryScope, MediaServerQueryError, MediaServerSyncItem
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER, MediaServerItem, MediaServerLibrary
from app.schemas.types import MediaType


@dataclass(slots=True)
class LocalIndexCandidate:
    """
    记录本次候选的写入边界和未改动分库，数据行可逐批读取。

    :param items: 去重后的兼容投影
    :param batches: 待发布关系快照
    :param revisions: 已确认的候选内容指纹
    :param reused: 无变化且可复用的分库指纹
    :param selected: 只写入指定分库，None 表示完全替换
    :param incremental: 是否允许使用已有投影缩小差异写入范围
    :param skipped: 需保留旧索引的分库数
    """

    items: Iterable[MediaServerSyncItem] = ()
    batches: list[LocalIndexBatch] = field(default_factory=list)
    revisions: dict[str, str] = field(default_factory=dict)
    reused: dict[str, str] = field(default_factory=dict)
    selected: set[str] | None = None
    incremental: bool = False
    skipped: int = 0


def normalize_item_type(item_type: str | None) -> str:
    """
    把不同媒体服务器的原始条目类型归一为电影、电视剧或音乐。
    """
    normalized = str(item_type or "").strip().casefold()
    if normalized in {
        MediaType.MUSIC.value.casefold(),
        "music",
        "musicalbum",
        "artist", "album", "track",
        "audio",
        "song",
    }:
        return MediaType.MUSIC.value
    if normalized in {
        MediaType.TV.value.casefold(),
        "tv",
        "series",
        "show",
    }:
        return MediaType.TV.value
    return MediaType.MOVIE.value


def _collect_items(
    libraries: list[MediaServerLibrary], progress_callback: Callable[..., None],
    read_items: Callable[[str], Iterable[MediaServerItem] | None],
) -> dict[str, MediaServerSyncItem]:
    """
    逐库收集兼容投影，按稳定作品编号合并重复版本，并在迭代期间响应停止信号。

    :param libraries: 本次扫描确认的候选分库
    :param progress_callback: 管理员进度回调
    :param read_items: 原索引已复核时，仅读取局部批次涉及的兼容条目
    :return: 尚未提交的顶层作品
    """
    rows: dict[str, MediaServerSyncItem] = {}
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    for number, library in enumerate(libraries, start=1):
        if is_local_scan_stopped():
            raise LocalScanStopped()
        progress_callback(
            value=80 + 12 * (number - 1) / len(libraries),
            text=f"正在扫描 {library.name}（{number}/{len(libraries)}）",
        )
        items = read_items(str(library.id))
        if items is None:
            raise MediaServerQueryError("无法读取本地媒体库条目")
        for item in items:
            if is_local_scan_stopped():
                raise LocalScanStopped()
            key = str(item.item_id or "")
            if key not in rows:
                rows[key] = MediaServerSyncItem.from_item(
                    item, item_type=normalize_item_type(item.item_type),
                    seasoninfo=item.seasoninfo or {}, sync_time=stamp, server=LOCAL_MEDIA_SERVER,
                )
        progress_callback(value=80 + 12 * number / len(libraries), text=f"已扫描 {library.name}，共 {len(rows)} 部")
    return rows


def _unchanged(scope: MediaLibraryScope, expected: dict[str, str], committed: dict[str, str],
               progress: Callable[..., None], *, publish: bool) -> dict[str, str]:
    """
    定时或文件事件没有改动时复用原指纹。合并组必须共同准备和核对。
    """
    if not expected or not (scope.incremental or scope.changed_paths) or scope.recheck_metadata:
        return {}
    catalog = scope.catalog
    unchanged: dict[str, str] = catalog.unchanged_revisions()
    if not unchanged or (not scope.library_id and {folder.id for folder in catalog.folders} != expected.keys()):
        return {}
    if any(committed.get(key) != revision for key, revision in unchanged.items()):
        return {}
    if len(unchanged) == len(catalog.folders):
        progress(value=95, text="正在确认未变化的本地媒体库索引")
    elif any(folder.merge_group for folder in catalog.folders):
        return {}
    catalog.confirm_unchanged(unchanged, publish=publish)
    return unchanged


def _collect_projection(scope: MediaLibraryScope, libraries: list[MediaServerLibrary],
                        batches: list[LocalIndexBatch], revisions: dict[str, str], progress: Callable[..., None],
                        read_items: Callable[[str], Iterable[MediaServerItem] | None]) -> list[MediaServerSyncItem]:
    """
    局部提交只生成受影响作品。完整快照按原分库顺序归并后再过滤未确认的分库。
    """
    if len(batches) == 1 and batches[0].base_fingerprint is not None:
        batch = batches[0]
        return list(_collect_items(
            [row for row in libraries if row.id == batch.library], progress,
            lambda key: scope.catalog.projection_items(key, batch.works),
        ).values())
    return [row for row in _collect_items(libraries, progress, read_items).values() if row.library in revisions]


def prepare_local_index(scope: MediaLibraryScope, expected: dict[str, str], committed: dict[str, str],
                        progress: Callable[..., None], read_libraries: Callable[[], list[MediaServerLibrary] | None],
                        read_items: Callable[[str], Iterable[MediaServerItem] | None], *,
                        publish_unchanged: bool = False) -> LocalIndexCandidate:
    """
    扫描并冻结本次分库关系和投影，离线分库及合并组保留旧索引。
    """
    scope.progress = progress
    progress(value=0, text="正在检查本地媒体目录")
    reused = _unchanged(scope, expected, committed, progress, publish=publish_unchanged)
    catalog = scope.catalog
    pending = len(catalog.folders) - len(reused)
    if not pending:
        return LocalIndexCandidate(reused=reused)
    libraries = read_libraries()
    if libraries is None:
        raise MediaServerQueryError("未能确认本地媒体库目录")
    revisions = catalog.confirmed_revisions()
    if is_local_scan_stopped():
        raise LocalScanStopped()
    if not revisions:
        return LocalIndexCandidate(reused=reused, skipped=pending)
    if not set(revisions).issubset(str(row.id) for row in libraries):
        raise MediaServerQueryError("未能确认本地媒体库目录")
    selected = set(revisions) if scope.library_id or pending != len(revisions) or reused else None
    incremental = selected is not None and catalog.can_update_projection()
    batches = catalog.prepare_batches(revisions, committed if incremental else None)
    items = _collect_projection(scope, libraries, batches, revisions, progress, read_items)
    progress(value=95, text=f"正在复核本地媒体库索引（本次处理 {len(items)} 部）")
    if is_local_scan_stopped():
        raise LocalScanStopped()
    confirmed = catalog.confirmed_revisions()
    if not confirmed.items() <= revisions.items():
        raise MediaServerQueryError("本地媒体库在准备入库期间发生变化")
    if confirmed != revisions:
        items = [item for item in items if item.library in confirmed]
        batches = [batch for batch in batches if batch.library in confirmed]
        selected = set(confirmed)
    return LocalIndexCandidate(items, batches, confirmed, reused, selected, incremental, pending - len(confirmed))
