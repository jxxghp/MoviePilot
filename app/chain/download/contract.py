"""
DownloadChain 各职责组件的静态组合契约。
"""

from typing import TYPE_CHECKING, Any, Callable

from app.chain.base import ChainBase


class SiteSubtitleContentPending(RuntimeError):
    """
    下载内容仍在下载器临时目录，此时写入的字幕不会随任务迁移，应等待内容迁出后再处理。
    """


if TYPE_CHECKING:
    class _DownloadOwnerBase(ChainBase):
        """
        向类型检查器声明同一 Facade 上的跨 owner 方法。
        """

        _accepted_task_files: Callable[..., Any]
        _active_download_failure_fingerprints: Callable[..., Any]
        _append_no_exists: Callable[..., None]
        _build_download_notification: Callable[..., Any]
        _build_download_failure_fingerprint: Callable[..., Any]
        _build_existing_task_fingerprint: Callable[..., Any]
        _build_pending_target_key: Callable[..., str]
        _build_download_note: Callable[..., dict[str, Any]]
        _download_failure_ttl: Callable[..., int]
        _download_scope: Callable[..., str]
        _download_file_deleted: Callable[..., None]
        _download_movie_music_candidates: Callable[..., None]
        _execute_batch_download: Callable[..., Any]
        _execute_download_single: Callable[..., Any]
        _existing_task_confirmed_selection: Callable[..., Any]
        _existing_task_rejection_noted: Callable[..., bool]
        _format_failure_episodes: Callable[..., Any]
        _is_job_active: Callable[..., bool]
        _is_subscribe_source: Callable[..., bool]
        _log_download_failure_cooldown: Callable[..., None]
        _media_identity_keys: Callable[..., set[str]]
        _matches_media_identity: Callable[..., bool]
        _prepare_batch_download_contexts: Callable[..., Any]
        _record_download_failure: Callable[..., Any]
        _record_duplicate_download_backoff: Callable[..., Any]
        _record_music_album_track_keys: Callable[..., Any]
        _record_unconfirmed_download: Callable[..., Any]
        _resolve_actual_download_dir: Callable[..., Any]
        _resolve_media_download_dir: Callable[..., Any]
        _settle_download_success: Callable[..., None]
        _submit_download_added_task: Callable[..., None]
        _subscription_download_cancelled: Callable[..., bool]
        _torrent_resource_key: Callable[..., str]
        batch_download: Callable[..., Any]
        clear_pending_downloads_for_media: Callable[..., int]
        download_single: Callable[..., Any]
        download_torrent: Callable[..., Any]
        download_site_subtitles: Callable[..., None]
        get_no_exists_info: Callable[..., Any]
        list_pending_downloads: Callable[..., Any]
        reconcile_pending_downloads: Callable[..., Any]
else:
    _DownloadOwnerBase = ChainBase
