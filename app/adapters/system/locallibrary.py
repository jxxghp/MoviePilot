"""
本地媒体库只读目录、元数据探测及按需兼容流。只接受部署者显式提供的根目录。
"""

import base64
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import time
from asyncio import AbstractEventLoop
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, suppress
from contextvars import Context
from copy import copy
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from stat import S_ISDIR
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import BoundedSemaphore, Lock, RLock
from typing import Any, Iterator, Literal, Optional, Self, cast
from urllib.parse import urlencode
from uuid import uuid4
from weakref import ref

from lxml import etree
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, computed_field
from pydantic_core import from_json, to_json

from app.adapters.cache import artwork as artwork_cache
from app.adapters.cache.localmedia import IndexCache, LiveIndexCache
from app.adapters.system.mediainput import smb_input
from app.adapters.system.mediaprocess import MediaRender
from app.adapters.system.readonlystorage import (
    StorageDirectory,
    local_children,
    storage_account,
    validate_storage_path,
)
from app.runtime.execution import OwnedThreadPoolExecutor, submit_with_context
from app.runtime.loop import main_loop_registry
from app.runtime.settings import get_runtime_setting
from app.runtime.stop import runtime_stop_state
from app.schemas.file import FileItem
from app.schemas.media import normalize_media_source
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER,
    LocalScanStatus,
    MediaServerChapter,
    MediaServerMediaSource,
    MediaServerMediaStream,
)
from app.schemas.types import MediaSource

_VIDEO = frozenset({".mp4", ".mkv", ".m4v", ".mov", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".iso", ".strm"})
# 媒体库支持可单独播放的歌曲，不将外置电影音轨或播放列表作为专辑曲目。
_AUDIO = frozenset({".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aif", ".aiff", ".ape", ".wma", ".dsf", ".dff"})
_MEDIA = _VIDEO | _AUDIO
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_SIDECAR_EXTS = frozenset({".nfo", *_IMAGE_EXTS})
_SEASON_DIR = re.compile(r"(?i)(?:season[ ._-]*|s)([0-9]+)|第.+季|specials")
_PROBE_SLOTS = BoundedSemaphore(1)
_RENDER_SLOTS = BoundedSemaphore(2)
_PROCESS_WAIT = 3.0
_RENDER_TIMEOUT = 45
_RENDER_BYTES = 32 * 1024 * 1024
_DIRECT_RENDER_BYTES = 256 * 1024 * 1024
_INIT_RENDER_BYTES = 4 * 1024 * 1024
_RENDER_TTL = 20.0
_FMP4_VIDEO_CODECS = frozenset({"h264", "hevc", "h265", "av1", "vp9"})
_FMP4_MOVFLAGS = "empty_moov+default_base_moof+frag_keyframe+negative_cts_offsets"
# 禁止媒体容器通过外部协议发起二次请求。
_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm,mpegts,avi,mpeg,mov,mp4,m4a,3gp,3g2,mj2"]
# 仅供内部生成的临时回环地址使用，禁用代理和本机文件协议。
_LOOPBACK_INPUT = ["-protocol_whitelist", "http,tcp", "-http_proxy", "", *_INPUT[2:]]
SEGMENT_SECONDS = 6
# 只合并不超过 25 fps 一帧时长的转码尾片，避免为音轨填充或时长舍入单独转码。
_MERGE_TAIL_MS = 40
_COVER_BYTES = 5 * 1024 * 1024
# 本地图片负索引中，前三项留给作品海报、背景和剧照。
COVER_INDEX = -4


@contextmanager
def _process_slot(slots: BoundedSemaphore) -> Iterator[None]:
    """
    探测和转码独立限流。无空位时在固定时间内返回，关闭后不再启动外部进程。
    """
    if runtime_stop_state.is_system_stopped or not slots.acquire(timeout=_PROCESS_WAIT):
        raise TimeoutError("媒体处理暂不可用")
    try:
        if runtime_stop_state.is_system_stopped:
            raise TimeoutError("媒体处理已停止")
        yield
    finally:
        slots.release()


class _RenderedMedia:
    """
    复用已鉴权的同一文件版本及分片。只持有正在运行的少量任务和短期有界输出。
    """

    def __init__(self, *, byte_limit: int | None = None) -> None:
        """
        初始化状态锁、在途任务和按访问顺序回收的数据缓存。

        :param byte_limit: 独立用途的字节上限，未指定时使用转码限制
        """
        self._byte_limit = byte_limit
        self._lock = Lock()
        self._running: dict[tuple[object, ...], tuple[Future[bytes], MediaRender]] = {}
        self._cache: OrderedDict[tuple[object, ...], tuple[float, bytes]] = OrderedDict()
        self._bytes = 0
        self._expiry_loop: ref[AbstractEventLoop] | None = None

    def run(self, key: tuple[object, ...], build: Callable[[], bytes]) -> bytes:
        """
        相同的并发请求等待第一个任务。失败会唤醒所有等待者，后续请求可重试。
        """
        return self.segment(key, lambda _: build(), None)

    def segment(self, key: tuple[object, ...], build: Callable[[MediaRender], bytes],
                disconnect: Future[None] | None) -> bytes:
        """
        同一分片只转码一次。最后一个请求断开后允许下一次请求重建，旧进程不得覆盖新任务。

        :param key: 已授权的文件版本与分片参数
        :param build: 仅首次请求执行的生成操作
        :param disconnect: 当前连接的断开通知
        :return: 已完整生成的输出
        """
        if disconnect is not None and disconnect.done():
            raise InterruptedError("分片请求已断开")
        with self._lock:
            if runtime_stop_state.is_system_stopped:
                raise TimeoutError("媒体处理已停止")
            self._expire()
            if cached := self._cache.get(key):
                self._cache.move_to_end(key)
                return cached[1]
            current = self._running.get(key)
            if current and current[1].join(disconnect):
                pending, job = current
                leader = False
            else:
                if not current and len(self._running) >= 8:
                    raise TimeoutError("媒体处理队列已满")
                pending, job = Future(), MediaRender(disconnect)
                self._running[key] = pending, job
                leader = True
        if not leader:
            timeout = _PROCESS_WAIT + _RENDER_TIMEOUT + 22
            if disconnect is None:
                return pending.result(timeout=timeout)
            signals: tuple[Future[Any], ...] = (pending, disconnect)
            done, _ = wait(signals, timeout=timeout, return_when=FIRST_COMPLETED)
            if disconnect in done:
                raise InterruptedError("分片请求已断开")
            return pending.result(timeout=0)
        try:
            job.check()
            data = build(job)
            with self._lock:
                job.check()
                if data:
                    self._store(key, data)
            pending.set_result(data)
            return data
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                if self._running.get(key) == (pending, job):
                    self._running.pop(key)

    def _expire(self) -> None:
        """
        清除过期的输出，调用时由外层持有缓存锁。
        """
        now = time.monotonic()
        for key in [key for key, (expiry, _) in self._cache.items() if expiry <= now]:
            self._bytes -= len(self._cache.pop(key)[1])

    def _schedule_expiry(self) -> None:
        """
        持锁时为整批缓存登记一次唤醒。清空投递上下文，避免计时器保留请求和成员数据。

        仅弱引用宿主循环，重启后新循环可接管。未启动或正在关闭时仍按读取时间淘汰。
        """
        loop = main_loop_registry.current
        if loop is None or (self._expiry_loop and self._expiry_loop() is loop) or not loop.is_running():
            return
        self._expiry_loop = ref(loop)
        try:
            loop.call_soon_threadsafe(self._expire_idle, loop, context=Context())
        except RuntimeError:
            # 检查后到投递前宿主可能已关闭，不能因此丢弃成功生成的响应。
            self._expiry_loop = None

    def _expire_idle(self, loop: AbstractEventLoop) -> None:
        """
        回收已到期的内容，按剩余项最早到期时间再次唤醒。缓存清空后不再轮询。

        :param loop: 登记时的主循环，旧循环的迟到回调不得接管新一轮计时
        """
        with self._lock:
            if self._expiry_loop is None or self._expiry_loop() is not loop:
                return
            self._expire()
            if not self._cache:
                self._expiry_loop = None
                return
            deadline = min(expiry for expiry, _ in self._cache.values())
        loop.call_later(max(0.001, deadline - time.monotonic()), self._expire_idle, loop)

    def _store(self, key: tuple[object, ...], data: bytes) -> None:
        """
        同时限制缓存条目数与字节数，单部影片的长序列不能挤占无限内存。
        """
        limit = self._byte_limit or _RENDER_BYTES
        if len(data) > limit:
            return
        while self._cache and (len(self._cache) >= 24 or self._bytes + len(data) > limit):
            self._bytes -= len(self._cache.popitem(last=False)[1][1])
        self._cache[key] = time.monotonic() + _RENDER_TTL, data
        self._bytes += len(data)
        self._schedule_expiry()


_rendered_media = _RenderedMedia()


class LocalFolder(BaseModel):
    """
    仅由部署者维护的文件夹，授权使用本实例用户主键。
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,48}$", description="库的固定标识")
    name: str = Field(min_length=1, max_length=100, description="媒体库名称")
    root: Path = Field(description="所选存储内媒体文件的绝对根目录")
    storage: str = Field(default="local", min_length=1, description="文件管理的存储实例编号")
    storage_type: str = Field(default="", description="保存时的提供方类型，防止账号换型后复用旧授权")
    users: list[int] = Field(default_factory=list, description="获准访问的用户编号")
    merge_group: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,48}$", description="共享 TMDB 身份的库组")
    convert: bool = Field(default=False, description="是否允许按需生成兼容流")
    allowed_ratings: dict[int, list[str]] = Field(default_factory=dict, description="按成员编号指定允许观看的 NFO 分级")
    cover_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$", description="上传封面的服务端随机标识")

    @computed_field(description="当前分库可用的同源封面地址")
    def cover_url(self) -> str | None:
        """
        设置页复用成员浏览接口的封面地址，响应中不内联图片内容。
        """
        return library_cover_url(self.cover_id)

    @property
    def remote(self) -> StorageDirectory | None:
        """只按保存时的精确实例访问存储，旧配置未指定存储时保留本地目录语义。"""
        if self.storage == "local":
            return None
        kind = self.storage_type or storage_account(self.storage).type or ""
        return StorageDirectory(self.storage, kind, self.root)

    def valid_root(self) -> bool:
        """区分宿主机挂载与存储内路径，远端目录不能调用本机的 resolve 或 stat。"""
        if not self.root.is_absolute() or self.root == self.root.parent:
            return False
        if self.storage != "local":
            return validate_storage_path(self.root)
        return self.root.resolve() == self.root and self.storage_type in ("", "local")

    def root_key(self) -> str:
        """保留已有本地目录的指纹，远端同名路径按存储身份区分。"""
        if self.storage == "local":
            return str(self.root)
        return identity("storage", self.storage, self.storage_type, self.root.as_posix())

    def version_id(self, path: Path) -> str:
        """旧目录继续使用已有的版本号，换存储后不接受先前的播放版本。"""
        relative = str(path.relative_to(self.root))
        if self.storage == "local":
            return identity(self.id, relative)
        return identity(self.id, self.root_key(), relative)


_CONFIG_LOCK = Lock()


class LibraryChange(BaseModel):
    """
    目录编辑与总开关共用一个修订号，防止多设备覆盖配置。
    """

    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$", description="原始配置版本")
    action: Literal["save", "remove", "refresh", "stop", "set_enabled"] = Field(
        description="保存、移除、刷新、停止索引或切换本地媒体库"
    )
    enabled: StrictBool | None = Field(default=None, description="仅切换总开关时提交目标状态")
    id: str = Field(default="", description="已有库的固定标识，新增时留空")
    name: str = Field(default="", max_length=100, description="用户可见的库名")
    root: str = Field(default="", description="存储内绝对路径")
    cover_data: str | None = Field(default=None, repr=False, max_length=4 * ((_COVER_BYTES + 2) // 3),
                                   description="保存时上传的 Base64 图片，空串移除，省略保留")
    storage: str | None = Field(default=None, min_length=1, description="省略时沿用已有存储，新目录默认为本地")
    merge_group: str = Field(default="", description="按 TMDB 编号合并版本的库组")
    convert: StrictBool = Field(default=False, description="是否允许按需转换")
    users: list[StrictInt] = Field(default_factory=list, description="授权成员编号")
    allowed_ratings: dict[int, list[str]] = Field(default_factory=dict, description="分级白名单，空列表禁止全部")


class LibrarySettings(BaseModel):
    """
    管理员可见的配置快照，成员列表仅含登录名与编号。
    """

    revision: str = Field(description="配置版本")
    enabled: bool = Field(description="管理员设置的总开关，还须配置目录才会启用本地服务")
    folders: list[LocalFolder] = Field(description="已配置的媒体库")
    members: dict[int, str] = Field(description="成员编号与用户名")
    storages: dict[str, str] = Field(default_factory=dict, description="存储实例编号与显示名，不含连接配置")
    storage_types: dict[str, str] = Field(default_factory=dict, description="按编号查询存储提供方图标类型")
    scan: LocalScanStatus = Field(default_factory=LocalScanStatus, description="当前进程最近的扫描状态")

    @property
    def active(self) -> bool:
        """
        只有总开关开启且存在分库时，才允许扫描和提供成员服务。
        """
        return self.enabled and bool(self.folders)


class StaleLibrarySettings(Exception):
    """
    当前配置与编辑时读取的版本不一致。
    """


def _read_settings(path: Path) -> tuple[str, dict[str, Any]]:
    """
    读取配置原文，区分首次创建与损坏的配置，保留未编辑的扩展字段。
    """
    if path.is_symlink():
        raise ValueError("请直接管理配置目录中的文件")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b"[]"
    try:
        document = json.loads(data)
        if isinstance(document, list):
            # 旧版数组中已有目录时保持原有可见性。首次配置和空数组默认关闭。
            document = {"enabled": bool(document), "folders": document}
        if not isinstance(document, dict) or not isinstance(document.get("enabled"), bool):
            raise ValueError
        rows = document.get("folders")
        if not isinstance(rows, list):
            raise ValueError
        ids = {LocalFolder.model_validate(row).id for row in rows}
        if len(ids) != len(rows):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("原有 media-libraries.json 无效，请检查后重试") from exc
    return hashlib.sha256(data).hexdigest(), document


def _validate_root(root: Path, config: Path, others: list[LocalFolder]) -> None:
    """
    仅接受可读且不含软链接的独立目录，避免成员通过父目录看到另一个库。
    """
    if not root.is_absolute() or root == root.parent or root.resolve() != root:
        raise ValueError("请使用不含软链接和上级路径的绝对目录")
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        raise ValueError("目录不可读，请检查服务器路径及挂载权限")
    if config.is_relative_to(root) or root.is_relative_to(config):
        raise ValueError("媒体目录不能与配置目录重叠")
    if any(root.is_relative_to(other.root) or other.root.is_relative_to(root) for other in others):
        raise ValueError("媒体库目录不能重复或相互包含")


def _changed_folder(change: LibraryChange, others: list[LocalFolder], members: dict[int, str],
                    config: Path, previous: LocalFolder | None = None) -> LocalFolder:
    """
    保存前检查目录、成员和分级，避免丢失成员限制或新增无效授权。
    """
    name = change.name.strip()
    if not name or any(row.name == name for row in others):
        raise ValueError("请填写不重复的媒体库名称")
    root = Path(change.root.strip())
    storage = change.storage if change.storage is not None else previous.storage if previous else "local"
    siblings = [row for row in others if row.storage == storage]
    kind = ""
    if storage == "local":
        _validate_root(root, config, siblings)
    else:
        if not validate_storage_path(root) or root.parent == root:
            raise ValueError("请选择存储内的独立子目录")
        if any(root.is_relative_to(row.root) or row.root.is_relative_to(root) for row in siblings):
            raise ValueError("同一存储的媒体库目录不能重复或相互包含")
        try:
            kind = storage_account(storage).type or ""
            directory = StorageDirectory(storage, kind, root)
            if not directory.reader().supports_file_stream(storage):
                raise ValueError("该存储暂不支持在线流式播放")
            directory.get(root, directory=True)
        except OSError as exc:
            raise ValueError("无法访问所选存储目录，请检查存储配置和权限") from exc
    if not set(change.users) <= members.keys() or not change.allowed_ratings.keys() <= set(change.users):
        raise ValueError("请重新选择有效成员及分级")
    ratings = {uid: sorted({rating.strip() for rating in values if rating.strip()})
               for uid, values in change.allowed_ratings.items()}
    try:
        return LocalFolder(id=change.id or uuid4().hex, root=root, name=name, storage=storage, storage_type=kind,
                           cover_id=previous.cover_id if previous else None,
                           merge_group=change.merge_group.strip(),
                           convert=change.convert and (storage == "local" or kind == "smb"),
                           users=sorted(set(change.users)), allowed_ratings=ratings)
    except ValueError as exc:
        raise ValueError("库组仅支持 1 至 48 个英文字母、数字、下划线和短横线") from exc


def _save_settings(path: Path, revision: str, document: dict[str, Any]) -> str:
    """
    先写入同目录的私有临时文件，再复核版本并原子替换，失败保留原文件。
    """
    raw = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()
    output = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(raw)
        if _read_settings(path)[0] != revision:
            raise StaleLibrarySettings
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()


def _edit_settings(document: dict[str, Any], change: LibraryChange, config: Path, members: dict[int, str]) -> None:
    """
    一次只修改开关或一个目录。开关操作不访问实际存储，允许在掉盘时停用服务。

    :param document: 已经校验过版本的配置
    :param change: 本次管理操作
    :param config: 本机配置路径
    :param members: 可授权成员
    """
    if change.action == "set_enabled":
        if change.enabled is None or change.id:
            raise ValueError("请指定本地媒体库总开关状态")
        document["enabled"] = change.enabled
        return
    if change.enabled is not None:
        raise ValueError("请单独修改本地媒体库总开关")
    rows = document["folders"]
    if change.action == "stop":
        return
    if change.action == "refresh":
        if not document["enabled"] or not rows:
            raise ValueError("请先启用本地媒体库并添加目录")
        selected = [entry for entry in rows if not change.id or entry["id"] == change.id]
        if not selected:
            raise StaleLibrarySettings
        return
    index = next((i for i, row in enumerate(rows) if row["id"] == change.id), len(rows))
    if index == len(rows) and (change.id or change.action == "remove"):
        raise StaleLibrarySettings
    if change.action == "remove":
        rows.pop(index)
        return
    others = [LocalFolder.model_validate(row) for i, row in enumerate(rows) if i != index]
    previous = LocalFolder.model_validate(rows[index]) if index < len(rows) else None
    folder = _changed_folder(change, others, members, config, previous)
    if index == len(rows):
        rows.append({})
    if change.cover_data is not None:
        folder.cover_id = uuid4().hex if change.cover_data else None
    rows[index].update(folder.model_dump(mode="json", exclude_computed_fields=True))


def _cover_path(config: Path, cover_id: str) -> Path:
    """
    文件名仅使用服务端生成且经过校验的封面编号，不接收原始文件名或媒体目录。
    """
    if not re.fullmatch(r"[a-f0-9]{32}", cover_id):
        raise ValueError("封面编号无效")
    return config / f"library-cover-{cover_id}.jpg"


def _cover_image(encoded: str) -> bytes:
    """
    限制上传大小和解码像素，校正方向并重新编码，去除原图定位等附加信息。

    :param encoded: 不含数据网址前缀的 Base64 图片
    :return: 长边不超过 1600 像素的静态 JPEG
    """
    from PIL import Image, ImageOps

    try:
        if len(encoded) > ((_COVER_BYTES + 2) // 3) * 4:
            raise ValueError
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > _COVER_BYTES:
            raise ValueError
        with Image.open(BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as source:
            if source.width * source.height > 24_000_000:
                raise ValueError
            source.thumbnail((1600, 1600))
            ImageOps.exif_transpose(source, in_place=True)
            image = source if source.mode == "RGB" else source.convert("RGB")
            image.info.clear()
            output = BytesIO()
            image.save(output, "JPEG", quality=88)
            return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("请上传不超过 5 MB、2400 万像素的 JPG、PNG 或 WebP 图片") from exc


def _save_with_cover(path: Path, revision: str, document: dict[str, Any], change: LibraryChange,
                     members: dict[int, str]) -> str:
    """
    先写新图再提交配置，版本冲突时回收新图。仅在提交成功后移除不再引用的旧封面。
    """
    before = {row["cover_id"] for row in document["folders"] if row.get("cover_id")}
    _edit_settings(document, change, path.parent, members)
    after = {row["cover_id"] for row in document["folders"] if row.get("cover_id")}
    cleanup: set[str] = set()
    try:
        for key in after - before:
            image = _cover_image(change.cover_data or "")
            with _cover_path(path.parent, key).open("xb") as output:
                cleanup.add(key)
                output.write(image)
        revision = _save_settings(path, revision, document)
        cleanup = before - after
        return revision
    finally:
        for key in cleanup:
            with suppress(OSError):
                _cover_path(path.parent, key).unlink(missing_ok=True)


def library_cover_url(cover_id: str | None) -> str | None:
    """
    图片丢失时保留作品海报回退，替换时使用新地址隔离客户端缓存。

    :param cover_id: 配置保存的封面编号，旧版配置可为空
    :return: 需要重新鉴权的站内图片地址
    """
    if not cover_id:
        return None
    config = Path(get_runtime_setting("CONFIG_PATH")).resolve()
    if not contained(config, _cover_path(config, cover_id)):
        return None
    return "/api/v1/mediaserver/chapter-image?" + urlencode({
        "server": LOCAL_MEDIA_SERVER, "itemid": cover_id, "index": COVER_INDEX,
    })


def library_cover(cover_id: str, user_id: int | None, administrator: bool) -> bytes | None:
    """
    每次取图都按当前配置重新核对分库授权，不加载作品索引或访问远程存储。

    :return: 可见分库的封面内容，已撤权、已替换或文件不可用时返回空值
    """
    if not any(folder.cover_id == cover_id for folder in folders(user_id, administrator)):
        return None
    config = Path(get_runtime_setting("CONFIG_PATH")).resolve()
    path = _cover_path(config, cover_id)
    try:
        return path.read_bytes() if contained(config, path) else None
    except OSError:
        return None


def library_config_path() -> Path:
    """
    返回本地库的配置根目录，独立扫描与宿主必须使用同一份配置和文件缓存。
    """
    return Path(get_runtime_setting("CONFIG_PATH")).resolve()


def library_settings(members: dict[int, str], change: LibraryChange | None = None, *,
                     defer_refresh: bool = False) -> LibrarySettings:
    """
    管理员关闭后仍可管理目录，不清除媒体、入库结果或观看记录。

    :param members: 可被授权的本地成员
    :param change: 管理员提交的单项操作，省略时仅读取
    :param defer_refresh: 宿主队列在任务取得执行权后再使缓存失效，管理请求不等待目录锁
    :return: 完整配置及版本
    """
    config = library_config_path()
    path = config / "media-libraries.json"
    with _CONFIG_LOCK:
        revision, document = _read_settings(path)
        if change:
            if change.revision != revision:
                raise StaleLibrarySettings
            if change.action in ("refresh", "stop"):
                _edit_settings(document, change, config, members)
            else:
                revision = _save_with_cover(path, revision, document, change, members)
            if change.action != "stop":
                _nfo.cache_clear()
        result = LibrarySettings(revision=revision, enabled=document["enabled"], folders=document["folders"], members=members)
    if change and change.action == "refresh" and not defer_refresh:
        for folder in result.folders:
            if not change.id or folder.id == change.id:
                folder_tree(folder).invalidate()
    return result


def settings_present() -> bool:
    """
    变更队列和成员权限只认已启用的非空配置，不触发目录遍历。后台查重另行严格校验配置。
    """
    try:
        _, document = _read_settings(Path(get_runtime_setting("CONFIG_PATH")) / "media-libraries.json")
        return bool(document["enabled"] and document["folders"])
    except (ValueError, OSError, RuntimeError):
        return False


def settings_file_exists() -> bool:
    """
    区分管理员明确移除全部目录与配置文件丢失，只有前者允许在同步时清理残留入库结果。
    """
    return (Path(get_runtime_setting("CONFIG_PATH")) / "media-libraries.json").is_file()


def member_folders(user_id: int | None, administrator: bool = False) -> tuple[bool, list[LocalFolder]]:
    """
    用同一份配置判断是否限制独立文件查询和本成员的目录权限，避免开关切换时两次读取不一致。

    :param user_id: 当前成员编号
    :param administrator: 可信登录上下文中的管理员标记
    :return: 是否需要限制未授权的文件查重，以及允许浏览的媒体库
    """
    try:
        _, document = _read_settings(Path(get_runtime_setting("CONFIG_PATH")) / "media-libraries.json")
        if not document["enabled"] or not document["folders"]:
            return False, []
        if not user_id:
            return True, []
        entries = (LocalFolder.model_validate(row) for row in document["folders"])
        return True, [entry for entry in entries if (administrator or user_id in entry.users) and entry.valid_root()]
    except (ValueError, TypeError, OSError, RuntimeError):
        # 错误的配置不能解除普通成员的文件访问限制。
        return True, []


def folders(user_id: int | None, administrator: bool = False) -> list[LocalFolder]:
    """
    每次请求重新核验总开关和成员授权，关闭后旧链接也不能继续取流。
    """
    return member_folders(user_id, administrator)[1]


def identity(*values: object) -> str:
    """
    将库和条目身份压缩成不含私有路径的客户端标识。

    :param values: 参与标识的有序字段
    :return: 定长条目标识
    """
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()[:32]


def directory_fingerprint(folder: LocalFolder, directories: dict[Path, "DirectorySnapshot"],
                          *, music: bool) -> str:
    """
    按目录逐段生成既有指纹。保持旧版 JSON 字节顺序，避免为整库构造列表和编码副本。

    :param folder: 决定指纹格式及存储身份的分库
    :param directories: 已核验的完整目录
    :param music: 本次扫描使用的音乐开关
    :return: 与旧分库回执兼容的指纹
    """
    remote = folder.storage != "local"
    prefix = ("page-v3" if remote else "page-v2", music, folder.root_key(), folder.merge_group)
    digest = hashlib.sha256(json.dumps(prefix, ensure_ascii=False).encode()[:-1])
    keys = sorted(directories)
    rows = ((str(path), entry.stamp, sorted((p.name, modified) for p, modified in entry.videos.items()),
             sorted(entry.sidecars.items())) for path, entry in ((key, directories[key]) for key in keys))
    _hash_directory_rows(digest.update, rows)
    if remote:
        _hash_directory_rows(digest.update, ((str(path), directories[path].metadata) for path in keys))
    digest.update(b"]")
    return digest.hexdigest()[:32]


def _hash_directory_rows(update: Callable[[bytes], None], rows: Iterable[object]) -> None:
    """
    每次仅编码一行，保留 json.dumps 默认分隔符及空数组格式。
    """
    update(b", [")
    separator = b""
    for row in rows:
        update(separator)
        update(json.dumps(row, ensure_ascii=False).encode())
        separator = b", "
    update(b"]")


def contained(root: Path, path: Path) -> bool:
    """
    拒绝软链接及非普通文件，读取流和缓存命中时再次校验。

    :param root: 已授权根目录
    :param path: 待访问的绝对文件名
    :return: 是否可以读取
    """
    try:
        return path.is_relative_to(root) and path.resolve(strict=True) == path and path.is_file()
    except (OSError, RuntimeError):
        return False


# 目录改名和增删通常更新目录时间，原地写入 NFO 或部分挂载不更新，定期重查。
_CALIBRATION_MINUTES = 15
type _Stamp = tuple[int, int, int, int, int]


def _stamp(info: os.stat_result) -> _Stamp:
    """
    文件被原子替换时，即便保留原修改时间也要识别新文件。

    :param info: 不跟随符号链接取得的属性
    :return: 设备、文件编号、修改时间、状态变更时间和大小
    """
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


@dataclass(frozen=True, slots=True)
class DirectorySnapshot:
    """
    已验证目录的直接子项，发布后只读，供同一根目录下多个库复用。

    :param stamp: 目录自身的身份和时间戳
    :param children: 非隐藏的直接子目录
    :param videos: 视频文件及其修改时间
    :param sidecars: 描述文件和海报的变更标记
    :param metadata: 远端枚举时核对的 NFO 字段，本机目录为空
    """

    stamp: _Stamp
    children: tuple[Path, ...]
    videos: dict[Path, int]
    sidecars: dict[str, _Stamp]
    metadata: dict[str, dict[str, str]] | None = None


def _read_directory(directory: Path, stamp: _Stamp) -> DirectorySnapshot:
    """
    只枚举一层，忽略隐藏项、链接及设备文件。扫描异常时由调用者舍弃该目录。

    :param directory: 已通过边界检查的目录
    :param stamp: 枚举前的目录属性
    :return: 供后续增量比较的快照
    """
    return _directory_entries(directory, stamp, local_children(directory, extensions=_MEDIA | _SIDECAR_EXTS))


def _file_stamp(item: FileItem) -> _Stamp:
    """只保留识别文件变更所需的时间、大小和不可逆的对象编号摘要。"""
    if item.storage == "local":
        device, inode = (item.fileid or "").split(":", 1)
        return int(device), int(inode), item.modify_time_ns or 0, item.change_time_ns or 0, item.size or 0
    modified = item.modify_time_ns or int((item.modify_time or 0) * 1_000_000_000)
    return (int(identity(item.storage, item.drive_id)[:15], 16), int(identity(item.fileid or item.path)[:15], 16),
            modified, item.change_time_ns or 0, item.size or 0)


# 缩略图与转码分开计费。最多同时处理两张，繁忙时沿用原图路径。
_artwork_slots = BoundedSemaphore(2)
_artwork_cache = _RenderedMedia(byte_limit=6 * 1024 * 1024)
_POSTER_MAX_PIXELS = 16_000_000


def _share_revision(directory: StorageDirectory, item: FileItem) -> tuple[object, ...] | None:
    """
    将已鉴权的 SMB 实例配置、分库根和精确文件版本绑定，不在缓存中持有连接信息。

    :param directory: 已授权的根目录
    :param item: 本次严格查询返回的文件
    :return: 可供短期复用的身份，时间精度不足则禁用
    """
    if directory.kind != "smb" or not item.modify_time_ns or not item.change_time_ns or not item.size:
        return None
    account = storage_account(directory.storage, directory.kind)
    return directory.storage, str(directory.root), identity(account.model_dump_json()), _file_stamp(item)


def _vips_posters(data: bytes, source: tuple[int, int], sizes: dict[int, int],
                  profile: bytes | None, stopped: Callable[[], bool]) -> dict[int, bytes] | None:
    """
    用独立的 libvips 进程逐档顺序缩放，标准输入和输出只传 JPEG，不传路径和账号。

    :param data: 已鉴权、限制字节数和像素数的 JPEG
    :param source: 原图宽高
    :param sizes: 服务端核定的目标宽高
    :param profile: 必须保留的原图色彩配置
    :param stopped: 宿主关闭或扫描代已过期
    :return: 小于原图的有效缩略图，命令不可用或结果异常时返回 None
    """
    from PIL import Image

    binary = shutil.which("vips")
    if not binary:
        return None
    # 保持普通图原有的 JPEG 质量，大幅海报保留高密度屏的文字细节。
    quality = 97 if source[0] * source[1] >= 8_000_000 else 94
    metadata = "keep=icc" if profile else "strip"
    output = f".jpg[Q={quality},{metadata},optimize-coding,subsample-mode=off]"
    results = {}
    deadline = time.monotonic() + 4
    try:
        for width, height in sizes.items():
            if stopped():
                return {}
            command = [
                binary, "resize", "stdin[access=sequential,fail-on=error]", output,
                str(width / source[0]), "--vscale", str(height / source[1]), "--gap", "2",
                "--vips-concurrency=1",
            ]
            content = subprocess.run(
                command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**os.environ, "VIPS_BLOCK_UNTRUSTED": "1"}, check=True, timeout=deadline - time.monotonic(),
            ).stdout
            if stopped():
                return {}
            if not content.endswith(b"\xff\xd9"):
                return None
            if len(content) >= len(data):
                continue
            with Image.open(BytesIO(content), formats=("JPEG",)) as image:
                if image.size != (width, height) or image.mode != "RGB" or image.info.get("icc_profile") != profile:
                    return None
            results[width] = content
        return results
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _poster_variants(data: bytes, widths: Iterable[int], stopped: Callable[[], bool]) -> dict[int, bytes]:
    """
    一次读取压缩原图，各尺寸独立缩小。正常路径只在宿主检查文件头，命令失效时兼容旧环境。

    :param data: 已限制大小的 JPEG 内容
    :param widths: 缓存缺失的像素宽度
    :param stopped: 生成下一档之前的停止检查
    :return: 有收益的缩略图，缺少的档位沿用原图
    """
    from PIL import Image

    results = {}
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            pixels = image.width * image.height
            if (image.mode != "RGB" or pixels > _POSTER_MAX_PIXELS
                    or image.height > image.width * 3 or image.getexif().get(274, 1) != 1):
                return {}
            profile = image.info.get("icc_profile")
            sizes = {width: max(1, round(image.height * width / image.width))
                     for width in sorted(widths, reverse=True) if width in (512, 768, 1280) and width < image.width}
            if not sizes or stopped():
                return {}
            encoded = _vips_posters(data, image.size, sizes, profile, stopped)
            if encoded is not None:
                return encoded
            # 先做最大档，以便后续较小档复用大块分配。写入顺序仍由调用方决定。
            for width, height in sizes.items():
                if stopped():
                    break
                # Pillow 的上下文管理器只处理文件句柄。下一档缩放前显式释放像素缓冲。
                resized = image.resize((width, height), Image.Resampling.LANCZOS, reducing_gap=2.0)
                with closing(resized), BytesIO() as output:
                    resized.save(output, format="JPEG", quality=94, subsampling=0, icc_profile=profile)
                    if output.tell() < len(data):
                        results[width] = output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return {}
    return results


def _resize_poster(data: bytes, width: int) -> bytes:
    """
    按需生成单档缩略图，无收益、格式不符或解码失败时返回原始字节。

    :param data: 已限制大小的源图
    :param width: 卡片需要的像素宽度
    :return: JPEG 缩略图或原图
    """
    return _poster_variants(data, (width,), lambda: False).get(width, data)


def _poster_key(folder: LocalFolder, path: Path, revision: tuple[object, ...]) -> str:
    """
    使用分库根、相对路径及文件版本生成本机缓存键，避免同名媒体串图。

    :param folder: 已授权分库
    :param path: 图片路径
    :param revision: 源文件版本
    :return: 分库范围的缓存标识
    """
    return identity(folder.root_key(), str(path.relative_to(folder.root)), revision)


def _poster_revision(directory: StorageDirectory, item: FileItem) -> tuple[object, ...] | None:
    """
    网盘缩略图按实例、文件编号、修改版本及大小隔离，临时下载地址不参与索引或缓存。

    :param directory: 当前分库授权的存储目录
    :param item: 已由存储驱动严格查询的文件
    :return: 可安全复用的图片版本，缺少文件标识或修改时间时直接沿用原图
    """
    if directory.kind == "smb":
        return _share_revision(directory, item)
    if not item.fileid or not item.size or not (item.modify_time_ns or item.modify_time):
        return None
    account = storage_account(directory.storage, directory.kind)
    return directory.storage, str(directory.root), identity(account.model_dump_json()), _file_stamp(item)


def _poster_source(
    folder: LocalFolder, path: Path, remote_item: FileItem | None = None,
) -> tuple[tuple[object, ...], Callable[[], bytes]] | None:
    """
    每次取图先复核源文件身份。只有缓存未命中时才打开文件，并检查读取期间的变化。

    :param folder: 已授权分库
    :param path: 图片路径
    :param remote_item: 当前取流请求已经严格核验的远端文件，避免回退原图时重复查询
    :return: 文件身份和受限读取函数，无法确认身份时返回 None
    """
    remote = folder.remote
    if remote:
        item = remote_item or remote.get(path)
        if (item.storage != remote.storage or item.type != "file" or Path(item.path or "") != path
                or not path.is_relative_to(remote.root) or not validate_storage_path(path)):
            return None
        shared = _poster_revision(remote, item)
        if not shared or not 128 * 1024 <= (item.size or 0) <= _COVER_BYTES:
            return None

        def read_shared() -> bytes:
            """
            一次读取所有档位共用的共享源文件。
            """
            data = remote.read_small(item, item.size or 0)
            return data if _poster_revision(remote, remote.get(path)) == shared else b""

        return shared, read_shared
    if not contained(folder.root, path):
        return None
    info = path.stat()
    if not 128 * 1024 <= info.st_size <= _COVER_BYTES:
        return None
    stamp = _stamp(info)

    def read_local() -> bytes:
        """
        读取本地普通文件并比对实际句柄版本。
        """
        with path.open("rb") as handle:
            data = handle.read(info.st_size + 1)
            return data if len(data) == info.st_size and _stamp(os.fstat(handle.fileno())) == stamp else b""

    return stamp, read_local


def poster_image(folder: LocalFolder, path: Path, width: int, *, remote_item: FileItem | None = None) -> bytes | None:
    """
    先查当前源版本的本机缩略图，未就绪时按需补齐；无收益时由调用方直接流式返回原图。

    :param folder: 当前成员已授权的图片分库
    :param path: 从卡片索引解析的图片路径
    :param width: 固定的像素档位
    :param remote_item: 本次请求已确认的远端文件，仅在网盘或 SMB 浏览时传入
    :return: 可直接返回的图片内容，无法处理时回退原有取流逻辑
    """
    if width not in (512, 768, 1280) or path.suffix.lower() not in (".jpg", ".jpeg"):
        return None
    try:
        source = _poster_source(folder, path, remote_item)
        if not source:
            return None
        revision, read = source
        key = _poster_key(folder, path, revision)
        target = artwork_cache.location(key, width)

        def load() -> bytes:
            """
            磁盘命中不占用解码名额，繁忙时不阻塞原图。
            """
            cached = artwork_cache.read(target)
            if cached is not None:
                return cached
            if not _artwork_slots.acquire(blocking=False):
                return b""
            try:
                data = read()
                if not data.startswith(bytes.fromhex("ffd8ff")):
                    return b""
                resized = _resize_poster(data, width)
                artwork_cache.save(target, resized if resized is not data else b"", warm=False)
                return resized
            finally:
                _artwork_slots.release()

        return _artwork_cache.run((key, width), load) or None
    except (OSError, ValueError):
        return None


def _directory_entries(directory: Path, stamp: _Stamp, items: Iterable[FileItem], *,
                       remote: bool = False) -> DirectorySnapshot:
    """把文件管理提供的完整清单归一为只读索引，不保留下载地址、账号配置或提取码。"""
    children: list[Path] = []
    videos: dict[Path, int] = {}
    sidecars: dict[str, _Stamp] = {}
    disc = directory.name.upper() == "STREAM" and directory.parent.name.upper() == "BDMV"
    main_clip: tuple[int, Path, int] | None = None
    for item in items:
        if not item.name or item.name.startswith("."):
            continue
        path = directory / item.name
        if item.type == "dir":
            children.append(path)
            continue
        suffix = path.suffix.lower()
        if item.type != "file":
            continue
        if disc and suffix == ".m2ts":
            if not main_clip or (item.size or 0) > main_clip[0]:
                main_clip = (item.size or 0, path, _file_stamp(item)[2])
        elif suffix in _MEDIA:
            videos[path] = _file_stamp(item)[2]
        elif suffix in _SIDECAR_EXTS or (remote and suffix in {".srt", ".ass", ".ssa", ".vtt", ".lrc"}):
            sidecars[path.name] = _file_stamp(item)
    if main_clip:
        videos[main_clip[1]] = main_clip[2]
    return DirectorySnapshot(stamp, tuple(children), videos, sidecars)


def _unchanged_files(directory: Path, entry: DirectorySnapshot) -> bool:
    """
    周期检查补查原地写入的文件，父目录时间不变时也能发现新元数据和替换的影片。
    """
    try:
        return (all(_stamp((directory / name).lstat()) == stamp for name, stamp in entry.sidecars.items())
                and all(path.lstat().st_mtime_ns == modified for path, modified in entry.videos.items()))
    except OSError:
        return False


def _directory_snapshot(directory: Path, previous: Optional[DirectorySnapshot],
                        calibrate: bool, check_files: bool = False) -> Optional[DirectorySnapshot]:
    """
    每轮仅检查已知目录本身。挂载离线、访问被拒或目录替换为链接时立即排除整棵子树。

    :param directory: 本轮从根目录向下到达的路径
    :param previous: 同一路径的旧快照
    :param calibrate: 是否强制重新枚举并检查文件属性
    :param check_files: 周期检查时复核已知文件，处理不改变父目录时间的原地更新
    :return: 未变化时复用原快照，无法验证时返回空
    """
    try:
        info = directory.lstat()
        if not S_ISDIR(info.st_mode):
            return None
        stamp = _stamp(info)
        if (not calibrate and previous and previous.stamp == stamp
                and (not check_files or _unchanged_files(directory, previous))):
            return previous
        if directory.resolve(strict=True) != directory:
            return None
        current = _read_directory(directory, stamp)
        if _stamp(directory.lstat()) != stamp or directory.resolve(strict=True) != directory:
            return None
        return previous if previous == current else current
    except (OSError, RuntimeError):
        return None


_LARGE_TREE = 256


def _cache_file(root: Path, category: str) -> Path:
    """
    按根目录隔离索引文件，缓存不包含成员、权限或播放记录。
    """
    return Path(get_runtime_setting("CONFIG_PATH")) / "cache" / "local-media" / (identity(category, str(root)) + ".json")


def index_cache(root: Path, category: str) -> IndexCache:
    """
    使用宿主生成的路径摘要定位本地可再生数据，挂载保护标记单独持久化。

    :param root: 当前库授权的根目录
    :param category: 数据种类和版本，远端实例还包括存储摘要
    :return: 宿主缓存访问入口
    """
    return IndexCache(_cache_file(root, category))


def _read_cache(path: Path) -> dict[str, Any]:
    """
    冷启动缓存不可用时回退到正常扫描。
    """
    try:
        data = json.loads(path.read_bytes())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    """
    原子替换可再生的扫描缓存，不要求配置目录可写。
    """
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(data, output, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, path)
    except (OSError, ValueError):
        if temporary:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


class IndexCheckpoint:
    """
    只将最后一次提交的槽号和摘要留在配置目录。大清单由宿主文件缓存保存。
    """

    def __init__(self, folder: LocalFolder, music: bool):
        """
        按库、存储实例、路径、合并规则及音乐开关隔离版本，不包含成员或观看状态。
        """
        self.root = folder.root
        self.key = identity("committed-v2", folder.root_key(), folder.id, folder.merge_group, music)
        self._path = _cache_file(self.root, self.key)

    def needs_confirmation(self) -> bool:
        """
        丢失本机回执或上次扫描未完成时，仅恢复浏览，不允许旧目录判断缺失。
        """
        receipt = _read_cache(self._path)
        return not receipt.get("digest") or bool(receipt.get("pending"))

    def pending(self) -> None:
        """
        校准期间保留旧清单供浏览。若进程中途退出，重启后不能凭旧清单推断缺失。
        """
        receipt = _read_cache(self._path)
        if receipt and not receipt.get("pending"):
            _write_cache(self._path, dict(receipt, pending=True))

    def confirm(self) -> None:
        """
        校准已复核同一发布代时清除中断标记，继续复用原清单槽及摘要。
        """
        receipt = _read_cache(self._path)
        if receipt.get("pending") and receipt.get("digest"):
            _write_cache(self._path, {key: value for key, value in receipt.items() if key != "pending"})

    def save(self, slot: int, manifest: dict[str, Any]) -> None:
        """
        先写完整清单，最后原子切换本地摘要。中途退出仍可恢复上一次已提交的版本。

        :param slot: 本次发布清单使用的缓存位置
        :param manifest: 分块定位信息与目录回执
        """
        if receipt := self.prepare(slot, manifest):
            self.activate(receipt)

    def prepare(self, slot: int, manifest: dict[str, Any]) -> dict[str, Any]:
        """
        将定位表预写到备用槽，只返回小回执。数据库提交前不改变读者使用的清单。
        """
        data = to_json(manifest)
        digest = hashlib.sha256(data).digest()
        previous = _read_cache(self._path)
        if previous.get("slot") == slot:
            if previous.get("digest") == digest.hex() and index_cache(self.root, f"{self.key}-{slot}").verified(digest):
                return {"slot": slot, "digest": digest.hex()}
            slot = 1 - slot
        if index_cache(self.root, f"{self.key}-{slot}").write(data):
            return {"slot": slot, "digest": digest.hex()}
        return {}

    def activate(self, receipt: dict[str, Any]) -> None:
        """
        由提交事务的进程切换已校验的清单，保留原子替换语义。
        """
        _write_cache(self._path, receipt)

    def load(self) -> dict[str, Any]:
        """
        只接受本机成功发布的对应字节，缓存丢失或校验失败按尚未建立索引处理。
        """
        receipt = _read_cache(self._path)
        slot = receipt.get("slot")
        if type(slot) is not int or slot not in (0, 1):
            return {}
        data = index_cache(self.root, f"{self.key}-{slot}").read()
        if not data or hashlib.sha256(data).hexdigest() != receipt.get("digest"):
            return {}
        manifest: dict[str, Any] = from_json(data, cache_strings=False)
        manifest["pending"] = bool(receipt.get("pending"))
        return manifest


def _restore_directory(path: Path, cache: dict[str, Any]) -> Optional[DirectorySnapshot]:
    """
    从缓存恢复单层文件名，拒绝跨目录、隐藏项及非法记录。调用者仍须核验目录属性。
    """
    try:
        stamp, children, videos, sidecars = cache[identity(str(path))]
        if not isinstance(children, list) or not isinstance(videos, dict) or not isinstance(sidecars, dict):
            return None
        if path.name.upper() == "STREAM" and path.parent.name.upper() == "BDMV" and len(videos) > 1:
            return None
        for name in (*children, *videos, *sidecars):
            if not isinstance(name, str) or not name or name.startswith(".") or "\x00" in name or Path(name).name != name:
                return None
        if any(Path(name).suffix.lower() not in _MEDIA or type(value) is not int for name, value in videos.items()):
            return None
        if any(not isinstance(v, list) or len(v) != 5 or any(type(n) is not int for n in v)
               for v in (stamp, *sidecars.values())):
            return None
        return DirectorySnapshot(tuple(stamp), tuple(path / name for name in children),
                                 {path / name: value for name, value in videos.items()},
                                 {name: tuple(value) for name, value in sidecars.items()})
    except (KeyError, TypeError, ValueError):
        return None


class _DirectoryState:
    """
    仅常驻本代身份、根属性和校验摘要。清单按需读回，任何缺失都要求重新核对真实存储。
    """

    def __init__(self, root: Path, category: str, *, partitioned: bool = False):
        """
        初始化单个根目录的清单状态，状态受具体扫描器的刷新锁保护。

        :param root: 当前存储内的绝对目录
        :param category: 本地兼容版本或包含远端实例摘要的版本号
        :param partitioned: 远端目录采用按目录摘要寻址的可独立验证分块
        """
        self.root = root
        self._category = category
        self._partitioned = partitioned
        self._parts: dict[str, tuple[int, bytes]] | None = None
        self._slot = -1
        self._destination: int | None = None
        self.cache = index_cache(root, category)
        self.version = object()
        self.stamp: _Stamp | None = None
        self.count = 0
        self._digest: bytes | None = None
        self._pending: dict[Path, DirectorySnapshot] | None = None

    def checkpoint(self) -> dict[str, Any]:
        """
        提交卡片时记录对应的目录摘要，目录明细只在刷新或使用附属文件时加载。
        """
        if not self._digest or not self.stamp:
            return {}
        result = dict(slot=self._slot, digest=self._digest.hex(), stamp=list(self.stamp), count=self.count)
        if self._parts is not None:
            result["parts"] = [[prefix, slot, digest.hex()] for prefix, (slot, digest) in self._parts.items()]
        return result

    def resume(self, manifest: dict[str, Any]) -> None:
        """
        从已核验清单恢复目录位置和属性，不访问远端子目录。
        """
        self._slot = manifest["slot"]
        if self._slot >= 0:
            self.cache = index_cache(self.root, f"{self._category}-{self._slot}")
        self._digest = bytes.fromhex(manifest["digest"])
        self.stamp = cast(_Stamp, tuple(manifest["stamp"]))
        self.count = manifest["count"]
        self._parts = ({prefix: (slot, bytes.fromhex(digest)) for prefix, slot, digest in manifest["parts"]}
                       if "parts" in manifest else None)

    def stage(self) -> Self:
        """
        新任务从上一次完整清单比较，只在内容改变时写入另一份目录缓存。
        """
        candidate = copy(self)
        candidate._destination = 0 if self._slot != 0 else 1
        return candidate

    def committed(self) -> Self:
        """
        清除后台写入标记，已发布清单的成员读取不能改写。
        """
        self._destination = None
        return self

    def publish(self, entries: dict[Path, DirectorySnapshot], *, changed: frozenset[Path] | None = None) -> None:
        """
        以不可变回执替换旧目录，目录变化才切换版本。缓存故障不能阻止当次扫描。

        :param entries: 完整、身份已验证的清单，空字典表示根目录已失效
        :param changed: 从当前完整清单实际比较得到的增删改路径，跨代或无法比较时重新编码全部分块
        """
        if not entries:
            self.version = object()
            self.stamp = self._digest = self._pending = None
            self.count = 0
            self._parts = None
            return
        if self._partitioned:
            self._publish_parts(entries, changed)
            return
        data = to_json({identity(str(path)): self._row(entry) for path, entry in entries.items()})
        digest = hashlib.sha256(data).digest()
        if digest == self._digest:
            return
        self.version = object()
        self.stamp = entries[self.root].stamp
        self.count = len(entries)
        self._pending = entries
        if self._destination is not None:
            self._slot = self._destination
            self.cache = index_cache(self.root, f"{self._category}-{self._slot}")
            self._destination = None
        self._digest = digest if self.cache.write(data) else None

    @staticmethod
    def _row(entry: DirectorySnapshot) -> list[Any]:
        """
        保存单层相对文件名，目录边界由枚举阶段核对。
        """
        row: list[Any] = [entry.stamp, [child.name for child in entry.children],
                          {video.name: modified for video, modified in entry.videos.items()}, entry.sidecars]
        if entry.metadata is not None:
            row.append(entry.metadata)
        return row

    def _part(self, prefix: str, slot: int) -> IndexCache:
        """
        每个分块独立交替写入，校准过程中保持已发布分块可读。
        """
        return index_cache(self.root, f"{self._category}-part-{prefix}-{slot}")

    def _publish_parts(self, entries: dict[Path, DirectorySnapshot], changed: frozenset[Path] | None) -> None:
        """
        仅重编码变化或无法核验的目录分块。复用前仍须校验原文件，避免发布前丢失缓存。

        :param entries: 本轮完整目录
        :param changed: 已核对的同代差异，不能直接使用上游的刷新提示
        """
        previous = self._parts or {}
        reuse = {}
        if previous and self._digest and changed is not None and len(changed) < len(entries):
            dirty = {identity(str(path))[:2] for path in changed}
            reuse = {key: (slot, digest) for key, (slot, digest) in previous.items()
                     if key not in dirty and self._part(key, slot).verified(digest)}
            if not changed and len(reuse) == len(previous):
                self._destination = None
                return
        buckets: dict[str, list[tuple[str, Path]]] = defaultdict(list)
        for path in entries:
            key = identity(str(path))
            if key[:2] not in reuse:
                buckets[key[:2]].append((key, path))
        parts: dict[str, tuple[int, bytes]] = reuse
        for prefix, bucket in sorted(buckets.items()):
            data = to_json({key: [str(path.relative_to(self.root)), self._row(entries[path])]
                            for key, path in sorted(bucket)})
            digest = hashlib.sha256(data).digest()
            old = previous.get(prefix)
            if old and old[1] == digest and self._part(prefix, old[0]).verified(digest):
                parts[prefix] = old
            else:
                slot = 1 - old[0] if old else 0
                if not self._part(prefix, slot).write(data):
                    self.version = object()
                    self._pending = entries
                    self._digest = None
                    self.stamp, self.count = entries[self.root].stamp, len(entries)
                    return
                parts[prefix] = slot, digest
        parts = dict(sorted(parts.items()))
        digest = hashlib.sha256(to_json([(key, value[1].hex()) for key, value in parts.items()])).digest()
        if digest != self._digest:
            self.version = object()
            self._pending = entries
        self._parts, self._digest = parts, digest
        self.stamp, self.count = entries[self.root].stamp, len(entries)
        self._destination = None

    def _rows(self, paths: set[Path] | None = None) -> dict[str, Any] | None:
        """
        只读取所需路径所在的已发布分块。旧版单块清单兼容读取，后台校准后转为分块。
        """
        if not self._digest:
            return None
        if self._parts is None:
            data = self.cache.verified(self._digest)
            if not data:
                return None
            if paths is None:
                return cast(dict[str, Any], from_json(data, cache_strings=False))
            return self._legacy_rows(data, paths)
        prefixes = self._parts.keys() if paths is None else {identity(str(path))[:2] for path in paths}
        result = {}
        for prefix in prefixes:
            if part := self._parts.get(prefix):
                data = self._part(prefix, part[0]).verified(part[1])
                if not data:
                    return None
                result.update(from_json(data, cache_strings=False))
        return result

    @staticmethod
    def _legacy_rows(data: bytes, paths: set[Path]) -> dict[str, Any]:
        """
        旧缓存已通过摘要核对。按顶层目录键定位，只解码指定行，扫描提交后自然迁移。
        """
        rows = {}
        # 顶层的值固定以属性数组开头。引号转义、子目录文件名和 NFO 值不会匹配该边界。
        boundaries = re.compile(rb'[,{]"([a-f0-9]{32})":(?=\[\[)')
        keys = {identity(str(path)).encode() for path in paths}
        if len(keys) <= 4:
            for key in keys:
                marker = b'"' + key + b'":[['
                start = data.find(marker)
                if start < 1 or data[start - 1] not in (44, 123):
                    continue
                start += len(marker) - 2
                end = boundaries.search(data, start)
                rows[key.decode()] = from_json(data[start:end.start() if end else -1], cache_strings=False)
            return rows
        previous = None
        for match in boundaries.finditer(data):
            if previous is not None and previous[1] in keys:
                rows[previous[1].decode()] = from_json(data[previous.end():match.start()], cache_strings=False)
            previous = match
        if previous is not None and previous[1] in keys:
            rows[previous[1].decode()] = from_json(data[previous.end():-1], cache_strings=False)
        return rows

    @staticmethod
    def _entry(path: Path, row: list[Any]) -> DirectorySnapshot:
        """
        仅为调用者需要的目录还原路径对象。
        """
        stamp, children, videos, sidecars = row[:4]
        return DirectorySnapshot(tuple(stamp), tuple(path / name for name in children),
                                 {path / name: value for name, value in videos.items()},
                                 {name: tuple(value) for name, value in sidecars.items()},
                                 row[4] if len(row) == 5 else None)

    def select(self, paths: set[Path]) -> dict[Path, DirectorySnapshot]:
        """
        附属文件与 STRM 只查看已提交的目录，不因读请求扫库或替换正在发布的代号。
        """
        if self._pending is not None:
            return {path: entry for path in paths if (entry := self._pending.get(path)) is not None}
        rows = self._rows(paths)
        if rows is None:
            raise OSError("本地媒体目录分块不可用")
        return {path: self._entry(path, row[1] if self._parts is not None else row)
                for path in paths if (row := rows.get(identity(str(path))))}

    def restore(self) -> dict[Path, DirectorySnapshot]:
        """
        仅复用已核验摘要的同代字节，禁止从部分缓存推断删除。

        :return: 可用于增量比较的完整快照，未命中返回空字典
        """
        if self._pending is not None:
            return self._pending
        if self._parts is not None and self._digest:
            return self._restore_parts()
        rows = self._rows()
        if rows is None:
            # 同样的目录内容也必须补写已丢失的缓存。
            self._digest = None
            return {}
        result = {}
        pending = [self.root]
        while pending:
            path = pending.pop()
            row = rows.get(identity(str(path)))
            if not row or path in result:
                return {}
            entry = self._entry(path, row)
            result[path] = entry
            pending.extend(reversed(entry.children))
        return result if len(result) == self.count else {}

    def _restore_parts(self) -> dict[Path, DirectorySnapshot]:
        """
        校准时逐块还原目录。新分块含同代相对路径，避免反序列化后的原始目录字典和快照同时驻留。
        """
        try:
            return dict(self.iter_parts())
        except OSError:
            self._digest = None
            return {}

    def iter_parts(self) -> Iterator[tuple[Path, DirectorySnapshot]]:
        """
        按已验证的分块顺序还原目录。全部读完后核对根目录与数量，禁止把半份清单当成删除。
        """
        seen = set()
        for prefix, (slot, digest) in (self._parts or {}).items():
            data = self._part(prefix, slot).verified(digest)
            if not data:
                raise OSError("本地媒体目录分块不可用")
            for key, (relative, row) in from_json(data, cache_strings=False).items():
                path = self.root / relative
                if key != identity(str(path)) or key in seen:
                    raise OSError("本地媒体目录分块身份不符")
                seen.add(key)
                yield path, self._entry(path, row)
        if len(seen) != self.count or identity(str(self.root)) not in seen:
            raise OSError("本地媒体目录分块不完整")

    def release(self, entries: dict[Path, DirectorySnapshot] | None = None) -> None:
        """
        消费完成后移除强引用，过期的读请求不能释放新任务待发布的清单。

        :param entries: 读者持有的目录对象，省略表示由本次扫描主动归还
        """
        if entries is None or (self._pending is entries and self._digest):
            self._pending = None


type _DirectoryProgress = Callable[[int, float], None]


class _SnapshotReader:
    """
    本机与公共存储共用快照恢复和释放逻辑，具体实现负责来源复核与扫描。
    """

    _state: _DirectoryState
    _lock: RLock
    _refreshing: bool
    _complete: bool
    _attempted: bool = False
    _unconfirmed: bool = False
    _interrupted: bool = False
    _generation: int = -1
    _calibrated: int = -1
    _forced: bool = False
    _base_version: object | None = None
    _changed_directories: frozenset[Path] | None = None

    def directory_changes(self, version: object | None) -> frozenset[Path] | None:
        """
        只返回从指定发布代开始确认的目录差异。多个分库可共用目录树，但各自的卡片代号可能不同。

        :param version: 上次生成分库卡片时用的目录代号
        :return: 变化目录。原清单缺失或跨代时为空值
        """
        return self._changed_directories if version is self._base_version else None

    def _record_directory_changes(self, previous: dict[Path, DirectorySnapshot],
                                  current: dict[Path, DirectorySnapshot]) -> None:
        """
        保存新增、已删除及内容变化的路径，供候选关系批次裁剪。
        """
        if self._base_version is not self._state.version or not previous or not current:
            self._changed_directories = None
            return
        self._changed_directories = frozenset((previous.keys() - current.keys()) |
                                              {path for path, row in current.items() if previous.get(path) != row})

    @staticmethod
    def _reuse_branch(path: Path, previous: dict[Path, DirectorySnapshot],
                      current: dict[Path, DirectorySnapshot]) -> None:
        """
        按已验证的子目录关系复用未受事件影响的分支，避免每个兄弟目录都遍历一次整库。

        :param path: 上级目录已确认仍存在的分支
        :param previous: 上一次发布的完整目录清单
        :param current: 本次待提交的清单
        """
        pending = [path]
        while pending:
            child = pending.pop()
            entry = previous[child]
            current[child] = entry
            pending.extend(reversed(entry.children))

    def checkpoint(self) -> dict[str, Any]:
        """
        只返回本次写入的完整清单摘要，不持久化任务状态。
        """
        return self._state.checkpoint()

    def resume(self, manifest: dict[str, Any], *, pending: bool) -> object | None:
        """
        恢复已提交目录的代号。已有新目录时不可回退到不同版本。

        :param manifest: 上一次成功提交的目录清单摘要
        :param pending: 上一次后台校准未完成，严格查重继续暂缓
        :return: 可用目录版本，其他读者已发布不同版本时返回空
        """
        with self._lock:
            if self._state.stamp is not None:
                return self._state.version if self.checkpoint() == manifest else None
            self._state.resume(manifest)
            self._unconfirmed = pending
            self._generation = self._calibrated = int(time.monotonic() // 60)
            self._complete = True
            return self._state.version

    def suspend_confirmation(self) -> None:
        """
        独立进程校准期间保留浏览清单，禁止拿上一代判断缺失。
        """
        with self._lock:
            self._unconfirmed = True

    def stage(self) -> Self:
        """
        扫描使用独立的工作副本。未通过最终复核之前，旧清单只能用于浏览，不能判断缺失。
        """
        with self._lock:
            candidate = copy(self)
            candidate._interrupted = self._unconfirmed
            self._attempted = self._unconfirmed = True
            candidate._lock = RLock()
            candidate._state = self._state.stage()
            candidate._unconfirmed = False
            candidate._base_version = self._state.version
            candidate._changed_directories = None
            return candidate

    @property
    def interrupted(self) -> bool:
        """
        前一批未提交时，后续单个文件事件不能证明其他分支完整，需同时补做一次周期检查。
        """
        return self._interrupted

    def commit(self, candidate: "_SnapshotReader") -> object:
        """
        数据库提交后再切换读取位置，停止、掉线和数据库失败都不会进入这里。
        """
        with self._lock:
            self._state = candidate._state.committed()
            self._generation, self._calibrated = candidate._generation, candidate._calibrated
            self._complete = True
            self._unconfirmed = self._forced = False
            return self._state.version

    @property
    def attempted(self) -> bool:
        """区分本进程从未校准的分库与已经检查但离线的分库，不等待正在枚举的目录。"""
        return self._attempted

    @property
    def complete(self) -> bool:
        """仅用于确定是否需要等待后台任务，授权及提交仍须核实目录身份。"""
        return self._complete

    def readable(self) -> bool:
        """
        确认已发布的目录仍能以原存储身份读取。
        """
        raise NotImplementedError

    def version(self, generation: int) -> object:
        """
        核对来源后取得当前代号，由具体存储实现。
        """
        raise NotImplementedError

    def refresh(self, *, calibrate: bool = False, changed_paths: frozenset[Path] = frozenset(),
                progress: _DirectoryProgress | None = None) -> None:
        """
        重新读取真实存储并发布校准结果，由具体存储实现。

        :param progress: 依次报告已检查目录数和本轮预计完成比例
        """
        raise NotImplementedError

    def _report_directories(self, progress: _DirectoryProgress, checked: int, pending: int,
                            completed: float) -> None:
        """
        优先用最近完整清单估算。初扫或目录增长时按已处理子树估算，队列清空时按实际数量收尾。

        :param progress: 本轮扫描回调
        :param checked: 已确认或复用的目录数
        :param pending: 已发现但尚未处理的目录数，包含本层剩余项和下一层子目录
        :param completed: 已检查的子树占整库的比例
        """
        if not pending:
            progress(checked, 1.0)
        elif self._state.count >= checked + pending:
            progress(checked, checked / self._state.count)
        else:
            progress(checked, min(completed, 1.0))

    def snapshot(self, generation: int) -> tuple[object, dict[Path, DirectorySnapshot]]:
        """
        在同一锁内取得清单和代号，缓存已失效时重新枚举，不能返回残缺内容。

        :param generation: 本次读取的时间桶
        :return: 同一代目录及其身份
        """
        with self._lock:
            self.version(generation)
            entries = self._state.restore()
            if not entries and self._complete and not self._refreshing:
                self.refresh(calibrate=True)
                entries = self._state.restore()
            return self._state.version, entries

    def restore_records(self, records: dict[Path, bytes], *, pending: bool) -> object:
        """
        在缓存丢失时重建同代的目录树，核对所有路径只能指向本层直接子项。
        """
        entries = {}
        for path, data in records.items():
            row = from_json(data, cache_strings=False)
            for names in row[1:4]:
                if any(not name or name in (".", "..") or Path(name).name != name for name in names):
                    raise ValueError("目录清单含无效子项")
            entries[path] = _DirectoryState._entry(path, row)
        if set(entries) != {self._state.root} | {child for entry in entries.values() for child in entry.children}:
            raise ValueError("目录清单不完整")
        with self._lock:
            if self._state.stamp and self._state.stamp != entries[self._state.root].stamp:
                raise ValueError("已发布根目录发生变化")
            self._state.publish(entries)
            self._state.release(entries)
            self._complete = True
            self._unconfirmed = self._unconfirmed or pending
            self._generation = self._calibrated = int(time.monotonic() // 60)
            return self._state.version

    @property
    def directory_count(self) -> int:
        """
        返回本轮目录总数，局部写入仍保留完整分库规模。
        """
        return self._state.count

    def publication_directories(self) -> Iterator[tuple[Path, DirectorySnapshot]]:
        """
        同代候选按目录交付。已分块的清单逐块校验，避免在完整卡片之外再次恢复整库目录树。
        """
        with self._lock:
            state = self._state
            if state._pending is None and state._parts is not None and state._digest:
                yield from state.iter_parts()
                return
            entries = state.restore()
            if not entries:
                raise OSError("本地媒体库候选目录不完整")
            try:
                yield from entries.items()
            finally:
                state.release(entries)

    def matches_version(self, version: object) -> bool:
        """
        已校准工作副本仍引用原目录代时，无需重新读取该代的作品卡片。
        """
        with self._lock:
            return self._state.version is version

    def read(self, generation: int) -> dict[Path, DirectorySnapshot]:
        """
        为附属文件或播放授权临时取回目录，读取结束不保留整库路径。
        """
        _, entries = self.snapshot(generation)
        self.release(entries)
        return entries

    def select(self, paths: set[Path]) -> dict[Path, DirectorySnapshot]:
        """
        将身份校验和定点读取绑定在同一代目录上，查询期间不获取未发布清单。
        """
        with self._lock:
            if not self.readable():
                return {}
            return self._state.select(paths)

    def release(self, entries: dict[Path, DirectorySnapshot]) -> None:
        """
        消费本次校验过的目录后，保留轻量根属性与索引版本。
        """
        with self._lock:
            self._state.release(entries)


class _DirectoryTree(_SnapshotReader):
    """
    每个授权根目录保留最新一代，按需检查目录。不同根目录更新互不等待。
    """

    def __init__(self, root: Path):
        """
        初始化空快照和本目录专用的刷新锁。

        :param root: 授权绝对路径
        """
        self._root = root
        self._lock = RLock()
        self._refreshing = False
        self._forced = False
        self._complete = False
        self._mount = _read_cache(_cache_file(root, "mount-v1"))
        self._generation = -1
        self._calibrated = -1
        self._state = _DirectoryState(root, "directories-v1")

    def commit(self, candidate: _SnapshotReader) -> object:
        """
        同步已确认的挂载身份，避免下一次查询使用提交前的卷标记。
        """
        if not isinstance(candidate, _DirectoryTree) or candidate._root != self._root:
            raise ValueError("本地目录与本次索引不匹配")
        with self._lock:
            self._mount = candidate._mount
            return super().commit(candidate)

    def inventory(self, generation: int) -> tuple[Path, ...]:
        """
        同一批目录只合并一次完整路径列表。

        :param generation: 来自单调时钟的分钟数
        :return: 当前可用的路径
        """
        entries = self.read(generation)
        return tuple(sorted(path for entry in entries.values() for path in entry.videos))

    def invalidate(self) -> None:
        """
        保留上一次已发布的目录供浏览，下一次扫描必须重新枚举文件。
        """
        with self._lock:
            self._forced = True

    def readable(self) -> bool:
        """目录身份和挂载状态仍然匹配时，读请求可在复核期间使用上次的完整清单。"""
        with self._lock:
            return self._same_root()

    def refresh(self, *, calibrate: bool = False, changed_paths: frozenset[Path] = frozenset(),
                progress: _DirectoryProgress | None = None) -> None:
        """
        管理和整理任务同步复查目录，避免同一分钟内使用过期快照。并发扫描时保留未确认状态。

        :param calibrate: 手动校准时即使目录时间不变也检查文件属性
        :param changed_paths: 已变更的文件或目录，忽略目录树之外的提示
        :param progress: 仅本次任务接收已核对目录数及预计完成比例
        """
        with self._lock:
            if self._refreshing:
                raise OSError("本地媒体目录正在扫描")
            self._attempted = True
            self._refreshing = True
            calibrate = calibrate or self._forced
            self._forced = False
            if calibrate:
                self._calibrated = -_CALIBRATION_MINUTES
            dirty = frozenset(path for path in changed_paths if path.is_relative_to(self._root))
        self._refresh(int(time.monotonic() // 60), calibrate=calibrate, dirty=dirty, progress=progress)

    def _same_root(self) -> bool:
        """
        每次打开视图都核对根目录身份，避免在同一分钟里继续使用已卸载卷的卡片及路径。
        """
        stamp = self._state.stamp
        try:
            return (stamp is not None and _stamp(self._root.lstat())[:2] == stamp[:2]
                    and (not self._mount.get("mounted") or self._root.is_mount()))
        except OSError:
            return False

    def confirmed(self) -> bool:
        """
        后台仅在根挂载仍有效且所有子树均已完成检查后才能推断缺失或清理缓存。
        """
        with self._lock:
            stamp = self._state.stamp
            if not self._complete or not stamp or self._refreshing or self._forced or self._unconfirmed:
                return False
            try:
                info = self._root.lstat()
                return (S_ISDIR(info.st_mode) and self._root.resolve(strict=True) == self._root
                        and _stamp(info) == stamp)
            except (OSError, RuntimeError):
                return False

    def version(self, generation: int) -> object:
        """
        先核验根目录，已有完整快照时不为常规翻页读取全库文件名。

        :param generation: 当前单调时钟的分钟数
        :return: 仅在目录内容变化后切换的代号
        """
        with self._lock:
            if self._state.stamp and not self._same_root():
                self._generation = -1
                self._state.publish({})
                self._complete = False
            if (self._forced or generation > self._generation) and not self._refreshing:
                if self._complete and self._state.count >= _LARGE_TREE and self.confirmed():
                    return self._state.version
                self._refreshing = True
                forced, self._forced = self._forced, False
                self._refresh(generation, calibrate=forced)
            return self._state.version

    def _accept_root(self, entries: dict[Path, DirectorySnapshot], complete: bool) -> bool:
        """
        卸载后原路径可能仍可访问。拒绝挂载点下暴露的目录及身份变化后的空目录。

        :param entries: 本轮实际读取的目录集合
        :param complete: 所有子目录是否均已验证
        :return: 是否可以将本次结果作为原库内容，失败时保留上次有效的挂载指纹
        """
        root = entries.get(self._root)
        if root is None:
            return False
        try:
            mounted = self._root.is_mount()
        except (OSError, RuntimeError):
            return False
        if self._mount.get("mounted") and not mounted:
            return False
        identity_stamp = list(root.stamp[:2])
        if not any(entry.videos for entry in entries.values()):
            return bool(self._mount.get("identity", identity_stamp) == identity_stamp)
        marker = {"identity": identity_stamp, "mounted": mounted}
        if complete and marker != self._mount:
            self._mount = marker
            _write_cache(_cache_file(self._root, "mount-v1"), marker)
        return True

    def _walk(self, previous: dict[Path, DirectorySnapshot], cache: dict[str, Any],
              full: bool, dirty: frozenset[Path], progress: _DirectoryProgress | None = None,
              ) -> tuple[dict[Path, DirectorySnapshot], bool]:
        """
        父目录校验成功才进入子目录。子目录失败不能通过部分清单推断整库缺失。

        :param previous: 上次扫描的内存快照
        :param cache: 冷启动复用的目录属性与文件名
        :param full: 是否强制重新枚举所有文件
        :param dirty: 本轮事件回执中的变更路径，未涉及的子树可直接复用
        :param progress: 每批目录检查结束后更新进度
        :return: 已通过检查的目录及全库完整性
        """
        complete = True
        check_files = progress is not None and not full and not dirty
        touched = {parent for path in dirty for parent in (path, *path.parents)}
        pending = [(self._root, 1.0)]
        completed = 0.0
        current: dict[Path, DirectorySnapshot] = {}
        with OwnedThreadPoolExecutor(max_workers=8, thread_name_prefix="local-media-dir") as pool:
            while pending:
                children: list[tuple[Path, float]] = []
                # 大库按批次提交，避免一层数万目录同时持有 Future、上下文和目录属性。
                for start in range(0, len(pending), 128):
                    targets = pending[start:start + 128]
                    batch = [path for path, _ in targets]
                    old = [previous.get(path) or (_restore_directory(path, cache) if cache else None) for path in batch]
                    if len(batch) < 8:
                        entries = [_directory_snapshot(path, before, full or path in touched, check_files)
                                   for path, before in zip(batch, old)]
                    else:
                        futures = [submit_with_context(pool, _directory_snapshot, path, before, full or path in touched,
                                                       check_files)
                                   for path, before in zip(batch, old)]
                        entries = [future.result() for future in futures]
                    for (path, weight), entry in zip(targets, entries):
                        if entry:
                            current[path] = entry
                            share = weight / (1 + len(entry.children))
                            completed += share
                            children.extend(self._branches(entry, share, previous, current, touched, dirty))
                        else:
                            complete = False
                    if progress:
                        remaining = len(pending) - start - len(batch) + len(children)
                        self._report_directories(progress, len(current), remaining, completed)
                pending = children
        return current, complete

    def _branches(self, entry: DirectorySnapshot, share: float, previous: dict[Path, DirectorySnapshot],
                  current: dict[Path, DirectorySnapshot], touched: set[Path], dirty: frozenset[Path]) -> list[tuple[Path, float]]:
        """
        文件事件只深入目标的祖先、新出现的目录和移动后的目录。周期校准仍检查每个已知子目录。
        """
        result = []
        for child in entry.children:
            if dirty and child in previous and child not in touched and dirty.isdisjoint(child.parents):
                self._reuse_branch(child, previous, current)
            else:
                result.append((child, share))
        return result

    def _refresh(self, generation: int, *, calibrate: bool = False, dirty: frozenset[Path] = frozenset(),
                 progress: _DirectoryProgress | None = None) -> None:
        """
        分层并发检查网络目录，父目录通过后才检查子项。发布前保留上一次完整快照。
        """
        version = self._state.version
        self._complete = False
        try:
            cold = self._generation < 0
            previous = self._state.restore() if self._same_root() else {}
            cache = self._state.cache.load() if cold and not calibrate else {}
            full = calibrate or (not progress and not cold and not dirty and len(previous) < _LARGE_TREE
                                 and generation - self._calibrated >= _CALIBRATION_MINUTES)
            current, complete = self._walk(previous, cache, full, dirty, progress)
            del cache
            if not self._accept_root(current, complete):
                current, complete = {}, False
            elif not complete:
                # 子目录读取失败不能发布残缺清单，也不能将旧卷的数据带到新卷。
                current = previous if self._same_root() else {}
            with self._lock:
                if version is not self._state.version:
                    return
                self._complete = complete
                self._record_directory_changes(previous, current if complete else {})
                if (complete and current != previous) or (not current and not self._same_root()):
                    before = self._state.version
                    self._state.publish(current)
                    if self._state.version is before:
                        self._state.release()
                if full or cold:
                    self._calibrated = generation
                self._generation = max(generation, int(time.monotonic() // 60))
        finally:
            with self._lock:
                self._refreshing = False


@LiveIndexCache
def scan(root: Path) -> _DirectoryTree:
    """
    以实际目录为键复用文件层快照，不保存可访问该目录的账号。

    :param root: 已授权的绝对目录
    :return: 对应目录的增量扫描器
    """
    return _DirectoryTree(root)


class StorageTree(_SnapshotReader):
    """按存储实例隔离的只读目录快照。目录和 NFO 全部确认后才替换上一代，失败时不能视为空库。"""

    def __init__(self, directory: StorageDirectory):
        """只持有提供方类型、实例编号和根路径，不缓存上游链接或登录信息。"""
        self.directory = directory
        self._lock = RLock()
        self._state = _DirectoryState(directory.root, identity("storage-v1", directory.storage, directory.kind),
                                      partitioned=True)
        self._complete = False
        self._forced = False
        self._refreshing = False

    def readable(self) -> bool:
        """仅当当前配置仍授权原实例时允许在后台扫描期间复用目录。"""
        storage_account(self.directory.storage, self.directory.kind)
        with self._lock:
            return self._state.stamp is not None

    def invalidate(self) -> None:
        """保留最近清单，管理员强制校准时重新读取同大小同时间的描述文件。"""
        with self._lock:
            self._forced = True

    def confirmed(self) -> bool:
        """
        后台查重和发布前向原存储核对目录身份，拒绝离线、移除或同名替换的根目录。
        """
        with self._lock:
            root = self.directory.root
            stamp = self._state.stamp
            if not self._complete or not stamp or self._refreshing or self._forced or self._unconfirmed:
                return False
            try:
                return _file_stamp(self.directory.get(root, directory=True)) == stamp
            except OSError:
                return False

    def version(self, generation: int) -> object:
        """
        首次访问建立清单，以后由定时、整理或手动刷新更新，翻页不重复遍历网盘。
        """
        del generation
        with self._lock:
            storage_account(self.directory.storage, self.directory.kind)
            if not self._refreshing and (not self._complete or self._forced):
                self.refresh(calibrate=True)
            return self._state.version

    def _read_tags(self, entry: FileItem, previous: DirectorySnapshot | None,
                   dirty: frozenset[Path]) -> dict[str, str]:
        """按存储提供的文件编号、时间与大小复用描述文件，传输失败中止扫描，格式错误回退文件名。"""
        name = entry.name or ""
        stamp = _file_stamp(entry)
        if (not self._forced and stamp[2] and previous and previous.metadata is not None
                and previous.sidecars.get(name) == stamp and name in previous.metadata
                and Path(entry.path or "") not in dirty):
            return previous.metadata[name]
        try:
            return _parse_nfo(self.directory.read_small(entry, 1024 * 1024))
        except (ValueError, etree.XMLSyntaxError):
            return {}

    def _layer(self, folder: FileItem, path: Path, before: DirectorySnapshot | None,
               dirty: frozenset[Path]) -> tuple[DirectorySnapshot, list[FileItem]]:
        """
        批量核对直接子项及其精确属性。逐层枚举也能发现父目录时间未变时改写的 NFO 或深层文件。
        """
        directories: list[FileItem] = []
        tags: dict[str, dict[str, str]] = {}

        def children() -> Iterator[FileItem]:
            """
            单次消费直接子项，目录保留到递归时，其余文件仅保留快照字段。
            """
            for item in self.directory.iter_children(folder):
                if not item.name or item.name.startswith("."):
                    continue
                if item.type == "dir":
                    directories.append(item)
                elif item.type == "file" and item.name.lower().endswith(".nfo"):
                    tags[item.name] = self._read_tags(item, before, dirty)
                yield item

        entry = _directory_entries(path, _file_stamp(folder), children(), remote=True)
        layer = DirectorySnapshot(entry.stamp, entry.children, entry.videos, entry.sidecars, tags)
        return (before if before == layer else layer), directories

    def _walk(self, root: FileItem, dirty: frozenset[Path],
              progress: _DirectoryProgress | None, *,
              previous: dict[Path, DirectorySnapshot]) -> dict[Path, DirectorySnapshot]:
        """
        分层读取已验证的直接子项。变更路径以外的子树复用已发布清单，不信任目录时间能代表子项。

        :param root: 已核验的存储根目录
        :param dirty: 本次变更涉及的路径
        :param progress: 目录及其描述文件读取完成后更新进度
        :param previous: 本轮工作副本起始时核对过的完整清单
        :return: 本次完整遍历或复用的目录清单
        """
        pending = [(root, 1.0)]
        completed = 0.0
        current: dict[Path, DirectorySnapshot] = {}
        while pending:
            folder, weight = pending.pop()
            path = Path(folder.path or "")
            if path in current or len(path.parts) > len(self.directory.root.parts) + 128:
                raise OSError("存储目录层级异常")
            before = previous.get(path)
            if (dirty and before and _file_stamp(folder) == before.stamp
                    and not any(target.is_relative_to(path) or path.is_relative_to(target) for target in dirty)):
                self._reuse_branch(path, previous, current)
                completed += weight
                if progress:
                    self._report_directories(progress, len(current), len(pending), completed)
                continue
            entry, directories = self._layer(folder, path, before, dirty)
            # 深度优先时待访问列表只包含每棵子树的根，不能把未展开的整棵子树算成一个目录。
            share = weight / (1 + len(entry.children))
            pending.extend((item, share) for item in directories)
            current[path] = entry
            completed += share
            if progress:
                self._report_directories(progress, len(current), len(pending), completed)
        return current

    def refresh(self, *, calibrate: bool = False, changed_paths: frozenset[Path] = frozenset(),
                progress: _DirectoryProgress | None = None) -> None:
        """
        使用存储根目录的查询回执和完整枚举，目标消失或中途更换时不提交部分结果。

        :param calibrate: 强制重新枚举全库
        :param changed_paths: 本次变更涉及的路径
        :param progress: 仅本次任务接收已核对目录数及预计完成比例
        """
        with self._lock:
            if self._refreshing:
                raise OSError("存储目录正在扫描")
            self._attempted = True
            self._refreshing = True
            self._complete = False
        try:
            root = self.directory.get(self.directory.root, directory=True)
            dirty = frozenset() if calibrate or self._forced else changed_paths
            previous = self._state.restore()
            current = self._walk(root, dirty, progress, previous=previous)
            if _file_stamp(self.directory.get(self.directory.root, directory=True)) != _file_stamp(root):
                raise OSError("存储目录扫描期间发生变化")
            with self._lock:
                self._record_directory_changes(previous, current)
                before = self._state.version
                self._state.publish(current, changed=self._changed_directories)
                if self._state.version is before:
                    self._state.release()
                self._complete = True
                self._forced = False
        finally:
            with self._lock:
                self._refreshing = False


@LiveIndexCache
def _storage_tree(storage: str, kind: str, root: Path) -> StorageTree:
    """
    同一存储实例中的相同路径共用一份目录清单，不跨账号或提供方复用。
    """
    return StorageTree(StorageDirectory(storage, kind, root))


type FolderTree = _DirectoryTree | StorageTree


def folder_tree(folder: LocalFolder) -> FolderTree:
    """
    根据分库选择本机或公共存储的扫描器，旧配置沿用本机挂载校验。

    :param folder: 已授权的分库配置
    :return: 按根目录和存储实例复用的扫描器
    """
    directory = folder.remote
    if directory is None:
        return scan(folder.root)
    return _storage_tree(directory.storage, directory.kind, directory.root)


def verified_tree(folder: LocalFolder, directories: dict[str, Any]) -> FolderTree:
    """
    主进程用新建的只读目录对象重新核对挂载身份，期间不修改正在为成员服务的目录树。
    """
    directory = folder.remote
    candidate: FolderTree = StorageTree(directory) if directory else _DirectoryTree(folder.root)
    candidate.resume(directories, pending=False)
    if not candidate.confirmed() or not candidate.readable():
        raise OSError("媒体库根目录已变化")
    return candidate


def _artwork_widths(root: Path, path: Path, name: str, stamp: _Stamp) -> tuple[int, ...]:
    """
    从已提交目录条目识别常见海报与横版图，排除越界路径和无需缩小的文件。

    :param root: 分库授权根
    :param path: 清单内的图片路径
    :param name: 清单内的单个文件名
    :param stamp: 索引时记录的文件版本
    :return: 该类型的预热宽度，空元组表示按需读取
    """
    if (path.suffix.lower() not in (".jpg", ".jpeg") or not 128 * 1024 <= stamp[-1] <= _COVER_BYTES
            or not path.is_relative_to(root) or path.name != name or ".." in path.parts):
        return ()
    stem = path.stem.lower()
    if stem.endswith(("-thumb", "-fanart", "-backdrop")) or stem in ("backdrop", "fanart", "thumb"):
        return 1280, 768
    if stem.endswith("-poster") or stem in ("poster", "cover", "folder"):
        return 768, 512, 1280
    return ()


def _missing_artwork(key: str, widths: tuple[int, ...], full: set[Path]) -> dict[int, Path]:
    """
    打开共享原图之前排除已有缩略图和本批次放不下的分区。

    :param key: 已提交的源文件版本摘要
    :param widths: 本次需要的图片宽度
    :param full: 当前批次已满的分区
    :return: 仍需生成的尺寸及其缓存路径
    """
    missing = {}
    for width in widths:
        target = artwork_cache.location(key, width)
        if target.parent in full or target.is_file():
            continue
        if artwork_cache.deferred(target):
            full.add(target.parent)
        else:
            missing[width] = target
    return missing


def _warm_variants(data: bytes, missing: dict[int, Path], full: set[Path], stopped: Callable[[], bool]) -> int:
    """
    共用同一份压缩原图生成缺失的尺寸，预热不会驱逐已经生成的图片。

    :param data: 已核对版本的源图
    :param missing: 待写入的宽度及缓存路径
    :param full: 当前批次已满的分区
    :param stopped: 宿主停止或批次过期信号
    :return: 本次实际写入的缩略图数量
    """
    if not data.startswith(bytes.fromhex("ffd8ff")):
        return 0
    with _artwork_slots:
        variants = _poster_variants(data, missing, stopped)
    written = 0
    for width, target in missing.items():
        if stopped():
            break
        if not artwork_cache.save(target, variants.get(width, b""), warm=True):
            full.add(target.parent)
        elif width in variants:
            written += 1
    return written


def warm_artwork(folder: LocalFolder, manifest: dict[str, Any], revision: str, stopped: Callable[[], bool]) -> int:
    """
    从已提交清单预热海报和剧照。单独的读者不占用在线目录锁，也不再列举共享目录。

    :param folder: 本次成功发布的分库
    :param manifest: 只包含已提交目录位置和摘要的回执
    :param revision: 发布时生效的配置版本
    :param stopped: 宿主退出或批次过期信号
    :return: 已生成的有效缩略图数量
    """
    remote = folder.remote
    if remote and remote.kind != "smb":
        return 0
    tree = StorageTree(remote) if remote else _DirectoryTree(folder.root)
    tree.resume(manifest, pending=False)
    account = identity(storage_account(remote.storage, remote.kind).model_dump_json()) if remote else ""
    config = library_config_path() / "media-libraries.json"
    generated = 0
    full: set[Path] = set()
    failures = 0
    for directory, entry in tree.publication_directories():
        if stopped():
            break
        for name, stamp in entry.sidecars.items():
            path = directory / name
            if not (widths := _artwork_widths(folder.root, path, name, stamp)):
                continue
            expected = (remote.storage, str(remote.root), account, stamp) if remote else stamp
            key = _poster_key(folder, path, expected)
            missing = _missing_artwork(key, widths, full)
            if failures >= 3 or (len(full) == 64 and not missing):
                return generated
            if not missing:
                continue
            if stopped() or _read_settings(config)[0] != revision:
                return generated
            try:
                source = _poster_source(folder, path)
                if not source or source[0] != expected:
                    continue
                generated += _warm_variants(source[1](), missing, full, stopped)
                # 单个后台任务让出处理时间，前台始终有独立的解码名额。
                time.sleep(0.05)
                failures = 0
            except (OSError, ValueError):
                failures += 1
                continue
    return generated


def inventory(root: Path) -> tuple[Path, ...]:
    """
    返回授权目录的媒体清单，供本地 STRM 复核。

    :param root: 已授权根目录
    :return: 按完整相对路径排序的媒体路径
    """
    return scan(root).inventory(int(time.monotonic() // 60))


def _read_provider_ids(root: etree._Element, tags: dict[str, str]) -> None:
    """
    兼容通用刮削的标准来源名和 Kodi 简写。遇到同一来源的多个不同编号时不猜测。

    :param root: 已经在本地安全解析的文档根元素
    :param tags: 本文件提取出的元数据，明确的单独字段优先
    """
    sources = (MediaSource.TMDB, MediaSource.Douban, MediaSource.Bangumi, MediaSource.AniList,
               MediaSource.IMDb, MediaSource.TVDB)
    ids: dict[MediaSource, set[str]] = {}
    for entry in root.findall("uniqueid"):
        source = normalize_media_source(entry.get("type"))
        value = (entry.text or "").strip()
        if not source or source not in sources or not value or value == "0":
            continue
        if source == MediaSource.TMDB and not re.fullmatch(r"[1-9][0-9]*", value):
            continue
        ids.setdefault(source, set()).add(value)
    for source in sources:
        values = ids.get(source)
        if not values or len(values) != 1:
            continue
        value = next(iter(values))
        if source == MediaSource.TMDB:
            tags.setdefault("tmdbid", value)
        elif source == MediaSource.IMDb:
            tags.setdefault("imdbid", value)
        if "media_id" not in tags:
            tags.update(media_source=source.value, media_id=value)


@lru_cache(maxsize=128)
def _nfo(path: Path, stamp: _Stamp) -> dict[str, str]:
    """
    只读取已整理的本地描述字段，禁止解析外部实体。

    :param path: 同目录描述文件
    :param stamp: 文件修改时间
    :return: 非空元数据字段
    """
    del stamp
    with path.open("rb") as handle:
        return _parse_nfo(handle.read(1024 * 1024))


def _parse_nfo(data: bytes) -> dict[str, str]:
    """本地文件和存储流共用同一套元数据、整剧身份和分级解析规则。"""
    root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True))
    tags = {
        key: stripped
        for key in (
            "title", "originaltitle", "year", "showtitle", "plot", "tagline",
            "season", "episode", "tmdbid", "showtmdbid", "imdbid", "runtime",
            "premiered", "aired", "rating",
        )
        if (value := root.findtext(key)) and (stripped := value.strip())
    }
    genres = [entry.text.strip() for entry in root.findall("genre") if entry.text and entry.text.strip()]
    if genres:
        tags["genre"] = "\n".join(dict.fromkeys(genres))
    studios = [entry.text.strip() for entry in root.findall("studio") if entry.text and entry.text.strip()]
    if studios:
        tags["studio"] = "\n".join(dict.fromkeys(studios))
    if not tags.get("rating"):
        default_rating = root.find("ratings/rating[@default='true']/value")
        fallback_rating = root.find("ratings/rating/value")
        rating_node = default_rating if default_rating is not None else fallback_rating
        if rating_node is not None and rating_node.text and rating_node.text.strip():
            tags["rating"] = rating_node.text.strip()
    _read_provider_ids(root, tags)
    ratings = root.findall("mpaa")
    if len(ratings) == 1 and len(ratings[0]) == 0 and ratings[0].text:
        tags["mpaa"] = ratings[0].text.strip()
    return tags


def show_metadata(root: Path, directory: Path) -> dict[str, str]:
    """
    分级筛选重建剧集时，同样从允许访问的剧集目录读取整剧信息。
    """
    nfo = directory / "tvshow.nfo"
    if contained(root, nfo):
        try:
            return _nfo(nfo, _stamp(nfo.lstat()))
        except (OSError, etree.XMLSyntaxError, ValueError):
            pass
    return {}


def directory_record(entry: DirectorySnapshot) -> bytes:
    """
    将已核对的一层目录序列化为数据库和缓存共用的相对名称清单。
    """
    return bytes(to_json(_DirectoryState._row(entry)))


def classification(entry: DirectorySnapshot, video: Path) -> str:
    """
    仅记录同名描述文件在本次扫描时的唯一分级，播放时仍需核验当前授权。
    """
    nfo = video.with_suffix(".nfo")
    stamp = entry.sidecars.get(nfo.name)
    if not stamp:
        return ""
    if entry.metadata is not None:
        return entry.metadata.get(nfo.name, {}).get("mpaa", "").casefold()
    try:
        if _stamp(nfo.lstat()) == stamp and contained(video.parent, nfo):
            return _nfo(nfo, stamp).get("mpaa", "").casefold()
    except (OSError, etree.XMLSyntaxError, ValueError):
        return ""
    return ""


def rating_allowed(root: Path, path: Path, allowed: set[str]) -> bool:
    """
    只信任当前版本同名 NFO 的单一分级。不得借用目录内其他影片的分级来授权。

    :param root: 已授权的媒体库目录
    :param path: 当前媒体文件
    :param allowed: 已去掉空值并规范大小写的分级集合
    :return: 当前版本是否符合家庭成员的限制
    """
    candidate = path.with_suffix(".nfo")
    if not allowed or not contained(root, candidate):
        return False
    try:
        return _nfo(candidate, _stamp(candidate.lstat())).get("mpaa", "").casefold() in allowed
    except (OSError, etree.XMLSyntaxError, ValueError):
        return False


def storage_contains(folder: LocalFolder, path: Path) -> bool:
    """
    STRM 只能打开当前存储目录清单内可播放的目标，不可跨目录或再次解析指针文件。
    """
    if path.suffix.lower() == ".strm" or not validate_storage_path(path) or not path.is_relative_to(folder.root):
        return False
    try:
        entry = folder_tree(folder).select({path.parent}).get(path.parent)
        return bool(entry and path in entry.videos)
    except OSError:
        return False


def storage_sidecars(folder: LocalFolder, path: Path) -> list[Path]:
    """
    从已确认的直接子项提取字幕或歌词候选，不允许客户端提供存储路径。
    """
    try:
        entry = folder_tree(folder).select({path.parent}).get(path.parent)
        return [path.parent / name for name in entry.sidecars] if entry else []
    except OSError:
        return []


def verify_storage_rating(folder: LocalFolder, nfo: Path, allowed: set[str]) -> bool:
    """访问单个远端作品前重新核验同名 NFO，存储不可用或分级已变更时拒绝。"""
    try:
        directory = folder.remote
        if directory is None:
            return False
        data = directory.read_small(directory.get(nfo), 1024 * 1024)
        return _parse_nfo(data).get("mpaa", "").casefold() in allowed
    except (OSError, ValueError, etree.XMLSyntaxError):
        return False


class Sidecars:
    """
    仅在生成一批卡片期间复用本地元数据。访问分级和播放文件始终单独检查。
    """

    def __init__(self, root: Path, directories: dict[Path, DirectorySnapshot], *,
                 remote: bool = False, progress: Callable[[int, int], None] | None = None):
        """
        按文件版本复用描述信息，并发读取尚未收录的 NFO。
        """
        self.directories = directories
        self._entries: dict[Path, dict[str, str]] = {}
        if remote or (directories.get(root) and directories[root].metadata is not None):
            return
        location = IndexCache(_cache_file(root, "nfo-v1"))
        cache = location.load()
        current: dict[str, dict[str, str]] = {}
        pending: list[tuple[Path, _Stamp, str]] = []
        for directory, entry in directories.items():
            for name, stamp in entry.sidecars.items():
                if not name.endswith(".nfo"):
                    continue
                path = directory / name
                key = identity("provider-v2", str(path), stamp)
                tags = cache.get(key)
                if isinstance(tags, dict) and all(isinstance(value, str) for value in tags.values()):
                    self._entries[path] = current[key] = tags
                else:
                    pending.append((path, stamp, key))
        if pending:
            with OwnedThreadPoolExecutor(max_workers=8, thread_name_prefix="local-media-nfo") as pool:
                for start in range(0, len(pending), 128):
                    batch = pending[start:start + 128]
                    futures = [submit_with_context(pool, self._load, root, item) for item in batch]
                    for (path, _, key), future in zip(batch, futures):
                        tags = future.result()
                        if tags is not None:
                            self._entries[path] = current[key] = tags
                    if progress:
                        progress(start + len(batch), len(pending))
        if current != cache:
            location.save(current)

    @staticmethod
    def _load(root: Path, entry: tuple[Path, _Stamp, str]) -> Optional[dict[str, str]]:
        """
        读取当前快照对应的普通文件，仅保留展示字段。
        """
        path, stamp, _ = entry
        try:
            if contained(root, path) and _stamp(path.lstat()) == stamp:
                return {key: value for key, value in _nfo(path, stamp).items() if key != "mpaa"}
        except (OSError, etree.XMLSyntaxError, ValueError):
            pass
        return None

    def get(self, path: Path) -> Optional[dict[str, str]]:
        """
        仅匹配这批已验证目录内的描述文件。
        """
        if (entry := self.directories.get(path.parent)) and entry.metadata is not None:
            return entry.metadata.get(path.name)
        return self._entries.get(path)

    def has_art(self, path: Path) -> bool:
        """
        通过目录清单选择海报，实际打开时还会检查文件边界。
        """
        entry = self.directories.get(path.parent)
        return bool(entry and path.name in entry.sidecars)


def metadata(root: Path, path: Path, sidecars: Optional[Sidecars] = None) -> dict[str, str]:
    """
    优先文件同名信息，缺失时读取同目录电影信息。

    :param root: 当前库目录
    :param path: 媒体路径
    :param sidecars: 建立索引时可复用的同批元数据
    :return: 本地元数据或空映射
    """
    for candidate in (path.with_suffix(".nfo"), path.with_name("movie.nfo")):
        if sidecars:
            if (tags := sidecars.get(candidate)) is not None:
                return tags
            continue
        if contained(root, candidate):
            try:
                return _nfo(candidate, _stamp(candidate.lstat()))
            except (OSError, etree.XMLSyntaxError, ValueError):
                continue
    return {}


def _pick_image(root: Path, candidates: list[Path], sidecars: Optional[Sidecars]) -> Path | None:
    """
    在候选图片列表中返回首个位于授权目录内的本地图片。
    """
    if sidecars:
        return next((candidate for candidate in candidates if sidecars.has_art(candidate)), None)
    return next((candidate for candidate in candidates if candidate.is_file() and contained(root, candidate)), None)


def _image_variants(directory: Path, stems: tuple[str, ...]) -> list[Path]:
    """
    按常见图片后缀展开同目录候选文件。
    """
    return [directory / f"{stem}{ext}" for stem in stems for ext in _IMAGE_EXTS]


def artwork(root: Path, path: Path, kind: str, sidecars: Optional[Sidecars] = None) -> Path | None:
    """
    只读同名或同目录本地海报，剧集、季和分集允许读取上级剧目录海报。

    :param root: 当前授权目录
    :param path: 索引中的文件
    :param kind: 卡片类型
    :param sidecars: 已完成边界检查的目录清单
    :return: 位于授权范围内的图片
    """
    names = _image_variants(path.parent, (f"{path.stem}-poster", "poster", "folder"))
    is_season_dir = bool(_SEASON_DIR.fullmatch(path.parent.name))
    parent = path.parent.parent if path.parent != root else None
    if kind in ("Series", "Season", "Episode") and parent is not None and parent.is_relative_to(root):
        if kind == "Season":
            season_stems: list[str] = []
            if number := re.fullmatch(r"(?i)(?:season[ ._-]*|s)([0-9]+)", path.parent.name):
                season_stems.append(f"season{int(number[1]):02d}-poster")
            elif path.parent.name.casefold() == "specials":
                season_stems.extend(("season-specials-poster", "season00-poster"))
            if season_stems:
                names = [*_image_variants(parent, tuple(season_stems)), *names]
        if kind == "Series" and is_season_dir:
            names = [*_image_variants(parent, ("poster", "folder")), *names]
        else:
            names.extend(_image_variants(parent, ("poster", "folder")))
    if kind in ("MusicAlbum", "Audio"):
        names = [*_image_variants(path.parent, ("cover", path.stem)), *names]
    if kind == "Episode":
        names = [*_image_variants(path.parent, (f"{path.stem}-thumb",)), *names]
    return _pick_image(root, names, sidecars)


def episode_thumb(root: Path, path: Path, sidecars: Optional[Sidecars] = None) -> Path | None:
    """
    仅读取单集横版剧照缩略图，供分集列表与继续观看展示。

    :param root: 当前授权目录
    :param path: 索引中的单集文件
    :param sidecars: 已完成边界检查的目录清单
    :return: 位于授权范围内的单集缩略图
    """
    return _pick_image(root, _image_variants(path.parent, (f"{path.stem}-thumb",)), sidecars)


def backdrop_artwork(root: Path, path: Path, kind: str, sidecars: Optional[Sidecars] = None) -> Path | None:
    """
    读取同目录或上级剧目录的横版背景图（fanart / backdrop），供详情页与 TV 背景展示。

    :param root: 当前授权目录
    :param path: 索引中的文件
    :param kind: 卡片类型
    :param sidecars: 已完成边界检查的目录清单
    :return: 位于授权范围内的背景图
    """
    names = _image_variants(path.parent, (f"{path.stem}-fanart", f"{path.stem}-backdrop", "fanart", "backdrop"))
    if kind in ("Series", "Season", "Episode") and path.parent != root and path.parent.parent.is_relative_to(root):
        parent = path.parent.parent
        parent_art = _image_variants(parent, ("fanart", "backdrop"))
        if kind in ("Series", "Season") and _SEASON_DIR.fullmatch(path.parent.name):
            names = [*parent_art, *names]
        else:
            names.extend(parent_art)
    return _pick_image(root, names, sidecars)


def _parse_bit_depth(row: dict[str, Any]) -> int | None:
    """
    从原始采样位深、像素格式或编码档位推断视频轨道位深。

    :param row: 探测到的原始视频流字典
    :return: 像素位深（8、10、12、16），无法判定时为空
    """
    raw_bits = row.get("bits_per_raw_sample")
    if isinstance(raw_bits, (str, int)) and raw_bits not in ("", "0", 0):
        with suppress(ValueError):
            parsed = int(raw_bits)
            if parsed in (8, 10, 12, 16):
                return parsed
    pix_fmt = str(row.get("pix_fmt") or "").lower()
    if any(token in pix_fmt for token in ("p12", "12le", "12be")):
        return 12
    if any(token in pix_fmt for token in ("p10", "10le", "10be")):
        return 10
    if pix_fmt.startswith(("yuv", "nv12", "gbrp", "rgb", "bgr")):
        return 8
    if "10" in str(row.get("profile") or ""):
        return 10
    return None


def _parse_frame_rate(raw: object) -> float | None:
    """
    将 ffprobe 有理数或浮点帧率归一化为有限正数。

    :param raw: avg_frame_rate 原始字段，如 24000/1001
    :return: 保留三位小数的平均帧率，无效时为空
    """
    if not isinstance(raw, (str, int, float)) or not raw:
        return None
    text = str(raw).strip()
    try:
        if "/" in text:
            num_text, den_text = text.split("/", 1)
            numerator, denominator = float(num_text), float(den_text)
            if numerator <= 0 or denominator <= 0:
                return None
            fps = numerator / denominator
        else:
            fps = float(text)
    except ValueError:
        return None
    return round(fps, 3) if 0 < fps <= 240 else None


def _track(row: dict[str, Any]) -> MediaServerMediaStream:
    """
    归一化视频、音频与字幕信息，不转发可能含路径的附件。

    :param row: 探测到的原始流
    :return: 轨道数据
    """
    tags = row.get("tags", {})
    flags = row.get("disposition", {})
    is_video = row.get("codec_type") == "video"
    raw_profile = row.get("profile")
    profile = str(raw_profile) if raw_profile not in (None, "", "unknown") else None
    dynamic_range = {"smpte2084": "PQ", "arib-std-b67": "HLG", "bt709": "SDR"}.get(row.get("color_transfer", ""))
    return MediaServerMediaStream(
        index=row.get("index"), type=row["codec_type"], codec=row.get("codec_name"),
        language=tags.get("language"), title=tags.get("title"), width=row.get("width"), height=row.get("height"),
        channels=row.get("channels"), channel_layout=row.get("channel_layout"), video_range=dynamic_range,
        profile=profile,
        bit_depth=_parse_bit_depth(row) if is_video else None,
        frame_rate=_parse_frame_rate(row.get("avg_frame_rate")) if is_video else None,
        is_default=bool(flags.get("default")), is_forced=bool(flags.get("forced")),
    )


@lru_cache(maxsize=512)
def _probe(path: Path, stamp: int, size: int, smb: Optional[tuple[str, Path]] = None) -> dict[str, Any]:
    """
    限时探测单一文件，文件变化后自动失效。

    :param path: 当前媒体文件
    :param stamp: 文件修订时间
    :param size: 文件字节数
    :param smb: 共享实例和根目录，参与缓存隔离
    :return: 探测信息
    """
    del stamp, size
    with _process_slot(_PROBE_SLOTS):
        if smb is None:
            return _probe_input(str(path), _INPUT)
        directory = StorageDirectory(smb[0], "smb", smb[1])
        with smb_input(directory, path) as location:
            return _probe_input(location, _LOOPBACK_INPUT)


def _probe_input(location: str, options: list[str]) -> dict[str, Any]:
    """
    在同一并发名额和输入生命周期内完成轨道及帧级颜色探测。

    :param location: 本机文件或内部生成的临时地址
    :param options: 相应的协议和容器限制
    :return: 媒体探测结果
    """
    command = ["ffprobe", "-v", "error", *options, "-show_entries",
               "format=duration,bit_rate:stream=index,codec_type,codec_name,profile,bits_per_raw_sample,"
               "avg_frame_rate,width,height,channels,channel_layout,"
               "color_transfer,color_space,pix_fmt:stream_tags=language,title:stream_disposition=default,forced:chapter=start_time:"
               "chapter_tags=title", "-of", "json", location]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            check=True, timeout=12)
    info = dict(json.loads(result.stdout))
    video = next((track for track in info.get("streams", []) if track.get("codec_type") == "video"), None)
    if video and video.get("color_transfer") in (None, "unknown", "unspecified"):
        if video.get("color_space", "").startswith("bt2020") or "10" in video.get("pix_fmt", ""):
            video["color_transfer"] = _frame_transfer(location, options)
    return info


def _frame_transfer(location: str, options: list[str]) -> str | None:
    """
    对只有帧级颜色标记的高位深或广色域文件限量解码，失败仍保留原轨道信息。

    :param location: 经过授权的输入
    :param options: 对应的协议和容器限制
    :return: 首个可识别的传递特性
    """
    command = ["ffprobe", "-v", "error", *options, "-threads", "2", "-select_streams", "v:0",
               "-read_intervals", "%+#12", "-show_frames", "-show_entries", "frame=color_transfer",
               "-of", "json", location]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=6)
        frames = json.loads(result.stdout).get("frames", [])
        return next((str(frame["color_transfer"]) for frame in frames if
                     frame.get("color_transfer") in {"smpte2084", "arib-std-b67", "bt709"}), None)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _window(raw: object, duration: int, intro: bool) -> tuple[int, int] | None:
    """
    丢弃异常时间、越界片段和不符合播控跳过范围的标记。

    :param raw: 离线检测得到的起止毫秒数
    :param duration: 原始版本时长
    :param intro: 是否为片头
    :return: 可用跳过范围或空值
    """
    if not isinstance(raw, list) or len(raw) != 2 or not all(type(value) is int for value in raw):
        return None
    start, end = raw
    if start < 0 or end > duration or not 5000 <= end - start <= 600000:
        return None
    if (intro and end > duration // 2) or (not intro and start < duration // 2):
        return None
    return start, end


def _chapter_record(source_id: str, path: Path) -> dict[str, Any]:
    """
    限制输入为配置目录下的定长版本标识。文件替换后立即使旧标记失效。

    :param source_id: 服务端生成的原始版本标识
    :param path: 受当前成员权限约束的文件
    :return: 当前文件版本的标记记录
    """
    if len(source_id) != 32 or any(char not in "0123456789abcdef" for char in source_id):
        return {}
    root = Path(get_runtime_setting("CONFIG_PATH")) / "media-chapters"
    record = root / f"{source_id}.json"
    if not contained(root, record):
        return {}
    try:
        with record.open("rb") as handle:
            raw = json.loads(handle.read(4096))
        stat = path.stat()
        if isinstance(raw, dict) and raw.get("size") == stat.st_size and raw.get("mtime_ns") == stat.st_mtime_ns:
            return raw
    except (OSError, ValueError, RecursionError):
        return {}
    return {}


# 片尾识别与离线章节去重共用标题，避免把「片尾结束」或片头字幕当成正片结束。
_CREDITS_TITLES = frozenset({
    "credits", "end credits", "ending", "ending credits", "closing credits", "ed", "outro", "片尾", "片尾曲", "片尾字幕",
})


def credits_start_ms(source: MediaServerMediaSource) -> int:
    """
    只取所选版本后半段明确命名的片尾，保留片尾后的彩蛋。

    :param source: 已合并内封章节和离线检测结果的播放版本
    :return: 最早的有效片尾起点，单位为毫秒，零表示未识别
    """
    duration = source.duration_ms or 0
    return min((chapter.start_ms for chapter in source.chapters
                if not chapter.preview_only and duration // 2 <= chapter.start_ms < duration
                and chapter.title.strip().casefold() in _CREDITS_TITLES), default=0)


def apply_detected_chapters(path: Path, original: MediaServerMediaSource) -> None:
    """
    将重复片段检测结果转换为各端已支持的命名章节，优先保留片源已有边界和片尾彩蛋。

    :param path: 已验证文件
    :param original: 仅当前请求使用的真实来源
    """
    if not original.duration_ms:
        return
    raw = _chapter_record(original.id, path)
    if not raw:
        return
    by_time = {chapter.start_ms: chapter for chapter in original.chapters}
    names = {chapter.title.strip().casefold() for chapter in original.chapters}
    kinds = (
        ("intro", "片头", {"opening", "intro", "op", "opening credits", "片头", "片头曲", "片頭"}),
        ("credits", "片尾", _CREDITS_TITLES),
    )
    for key, title, aliases in kinds:
        window = _window(raw.get(key), original.duration_ms, key == "intro")
        if not window or names & aliases:
            continue
        start, end = window
        if any(start <= ms < end for ms in by_time):
            continue
        by_time[start] = MediaServerChapter(start_ms=start, title=title)
        by_time.setdefault(end, MediaServerChapter(start_ms=end, title="正片" if key == "intro" else "片尾结束"))
    original.chapters = [by_time[ms] for ms in sorted(by_time)]


def source(path: Path, source_id: str) -> MediaServerMediaSource:
    """
    提取版本、音轨、章节，缺少探测工具时仍提供原画。

    :param path: 已复核的文件
    :param source_id: 媒体版本标识
    :return: 只包含文件名的版本说明
    """
    stat = path.stat()
    info = MediaServerMediaSource(id=source_id, container=path.suffix[1:].lower(), size=stat.st_size, name=path.stem)
    return _populate_source(info, path, stat.st_mtime_ns)


def smb_source(folder: LocalFolder, item: FileItem, source_id: str) -> MediaServerMediaSource:
    """
    仅对允许转码的共享按文件修订探测，不读取宿主机同名路径。

    :param folder: 已授权分库
    :param item: 当前共享文件回执
    :param source_id: 原画版本编号
    :return: 可供兼容播放使用的原画信息
    """
    path = Path(item.path or "")
    info = MediaServerMediaSource(id=source_id, container=path.suffix[1:].lower(), size=item.size, name=path.stem)
    stamp = item.modify_time_ns or int((item.modify_time or 0) * 1_000_000_000)
    return _populate_source(info, path, stamp, (folder.storage, folder.root))


def _populate_source(info: MediaServerMediaSource, path: Path, stamp: int,
                     smb: Optional[tuple[str, Path]] = None) -> MediaServerMediaSource:
    """
    复用两种输入的轨道映射，探测失败时保留原画信息。

    :param info: 当前文件基础信息
    :param path: 已校验路径
    :param stamp: 文件修订时间
    :param smb: 共享实例和根目录
    :return: 当前版本和探测到的轨道
    """
    if info.container in ("strm", "iso"):
        return info
    try:
        raw = _probe(path, stamp, info.size or 0, smb)
        fmt = raw.get("format", {})
        info.duration_ms = int(float(fmt.get("duration") or 0) * 1000) or None
        info.bitrate = int(fmt.get("bit_rate") or 0) or None
        info.streams = [_track(row) for row in raw.get("streams", [])
                        if row.get("codec_type") in {"video", "audio", "subtitle"}]
        info.chapters = [MediaServerChapter(start_ms=int(float(row["start_time"]) * 1000),
                                            title=row.get("tags", {}).get("title", ""))
                         for row in raw.get("chapters", [])[:500]]
    except (OSError, ValueError, TypeError, KeyError, OverflowError, subprocess.SubprocessError):
        pass
    return info


@lru_cache(maxsize=4)
def _ffmpeg_capabilities(binary: str, stamp: int) -> frozenset[str]:
    """
    读取当前可执行文件编入的编码器、滤镜和复用器。替换程序后自动重新检查。

    :param binary: 已定位的 FFmpeg 路径
    :param stamp: 程序最后修改时间
    :return: 可用于兼容播放的能力名称
    """
    del stamp
    names = set()
    with _process_slot(_PROBE_SLOTS):
        for option in ("-encoders", "-filters", "-muxers"):
            result = subprocess.run(
                [binary, "-nostdin", "-hide_banner", option], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, check=True, timeout=5,
            )
            for line in result.stdout.decode("utf-8", errors="replace").splitlines():
                columns = line.split()
                if len(columns) > 1:
                    names.add(columns[1])
    return frozenset(names)


def conversion_capabilities() -> frozenset[str]:
    """
    探测失败时只保留直接播放，不对客户端承诺不能生成的格式。

    :return: 当前服务器可以使用的编码器和滤镜
    """
    binary = shutil.which("ffmpeg")
    if not binary:
        return frozenset()
    try:
        return _ffmpeg_capabilities(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, subprocess.SubprocessError):
        return frozenset()


def supports_adaptive(duration: int, hdr: bool) -> bool:
    """
    本地和媒体服务器视频共用点播时长上限、编码器与动态范围转换要求。

    :param duration: 服务端取得的版本时长，单位为毫秒
    :param hdr: 是否需要映射到标准动态范围
    :return: 能否生成两档 H.264 和 AAC 兼容分片
    """
    if not 0 < duration <= 43200000:
        return False
    required = {"libx264", "scale", "format", "aac"}
    if hdr:
        required.update({"zscale", "tonemap"})
    return required <= conversion_capabilities()


def default_audio_track(streams: list[MediaServerMediaStream]) -> MediaServerMediaStream | None:
    """
    按播放器默认选轨顺序定位首条音轨，优先使用显式标记为默认的音频流。

    :param streams: 媒体源探测到的全部轨道
    :return: 默认音频轨道，无音轨时为空
    """
    audios = [track for track in streams if track.type == "audio"]
    return next((track for track in audios if track.is_default), audios[0]) if audios else None


def compatible(original: MediaServerMediaSource) -> list[MediaServerMediaSource]:
    """
    为可转换视频列出副本，原画始终在前。支持分段 MP4 复用时提供保留原视频码流的直通档以启用客户端硬件解码。

    :param original: 经过探测的源信息
    :return: 可按需生成的兼容版本
    """
    video = next((track for track in original.streams if track.type == "video"), None)
    if not video or not 0 < (original.duration_ms or 0) <= 43200000:
        return []
    features = conversion_capabilities()
    if not features:
        return []
    audio = default_audio_track(original.streams)
    options: list[tuple[str, str]] = []
    video_codec = (video.codec or "").lower()
    audio_codec = (audio.codec or "").lower() if audio else ""
    if "mp4" in features and video_codec in _FMP4_VIDEO_CODECS:
        if not audio or audio_codec == "aac":
            options.append(("fmp4", "原画直通 (fMP4) · 保留音画"))
        elif "aac" in features:
            options.append(("fmp4", "原画直通 (fMP4) · AAC 音频"))
    hdr = video.video_range in {"HLG", "PQ"}
    if video.codec == "h264" and not hdr and 0 < (original.bitrate or 0) < 16000000:
        if not audio or audio.codec == "aac":
            options.append(("remux", "仅转换封装 · 保留音画"))
        elif "aac" in features:
            options.append(("aac", "保留视频 · AAC 音频"))
    if supports_adaptive(original.duration_ms or 0, hdr):
        options.append(("auto", "自适应 · 480p / 720p"))
        options.append(("720", "兼容 720p · H.264 + AAC"))
    return [MediaServerMediaSource(id=f"{original.id}_{profile}", name=name, container="hls",
                                   duration_ms=original.duration_ms, chapters=original.chapters)
            for profile, name in options]


@lru_cache(maxsize=48)
def segment_times(duration: int) -> tuple[float, ...]:
    """
    为重编码的各档生成对齐的时间轴。过短的尾片并入前一片，保留完整播放时长。

    :param duration: 已核验的视频时长，单位为毫秒
    :return: 从零开始的分片秒数边界
    """
    starts = range(0, math.ceil(duration / 1000), SEGMENT_SECONDS)
    if len(starts) > 1 and duration - starts[-1] * 1000 <= _MERGE_TAIL_MS:
        starts = starts[:-1]
    return (*starts, duration / 1000)


def _keyframe_timestamp(line: bytes) -> float | None:
    """
    解析数据包头中的关键帧解码时间，兼容旧版单列帧时间戳探测结果。

    :param line: ffprobe CSV 单行输出
    :return: 关键帧起始秒数，非关键帧或无效行返回空值
    """
    stripped = line.strip()
    if not stripped:
        return None
    columns = stripped.split(b",")
    if len(columns) >= 3:
        if b"K" not in columns[2]:
            return None
        for index in (1, 0):
            token = columns[index].strip()
            if token and (token[:1].isdigit() or token[:1] in (b"+", b"-")):
                with suppress(ValueError):
                    return max(0.0, float(token))
        return None
    if not stripped[:1].isdigit():
        return None
    with suppress(ValueError):
        return float(columns[0])
    return None


@lru_cache(maxsize=48)
def boundaries(path: Path, stamp: int, duration: int, copy_video: bool) -> tuple[float, ...]:
    """
    保留视频时必须从关键帧开始。通过数据包头限时扫描关键帧而不逐帧软解，失败时不输出无法独立解码的片段。

    :param path: 已校验的源文件
    :param stamp: 文件变更标识
    :param duration: 媒体总毫秒数
    :param copy_video: 是否直接复制视频
    :return: 含起点和终点的分片时间表
    """
    del stamp
    if not copy_video:
        return segment_times(duration)
    command = ["ffprobe", "-v", "error", *_INPUT, "-threads", "2", "-select_streams", "v:0",
               "-show_packets", "-show_entries", "packet=pts_time,dts_time,flags",
               "-of", "csv=p=0", str(path)]
    with _process_slot(_PROBE_SLOTS):
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=25)
    points = [0.0]
    min_step = SEGMENT_SECONDS - 0.25
    for line in result.stdout.splitlines():
        stamp_seconds = _keyframe_timestamp(line)
        if stamp_seconds is None:
            continue
        if points[-1] + min_step <= stamp_seconds < duration / 1000 - 0.25:
            points.append(stamp_seconds)
    points.append(duration / 1000)
    if max(end - start for start, end in zip(points, points[1:])) > 15:
        raise ValueError("关键帧间隔过长")
    return tuple(points)


def fmp4_playlist(url: str, points: tuple[float, ...]) -> bytes:
    """
    生成携带初始化段映射的分段 MP4（HLS v7 / CMAF）同源点播清单，供客户端原画直通硬件解码。

    :param url: 不含身份凭据的同源相对地址
    :param points: 含起点与终点的关键帧分片时间表
    :return: UTF-8 编码的 HLS 媒体清单
    """
    lengths = [end - start for start, end in zip(points, points[1:])]
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{math.ceil(max(lengths))}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-MAP:URI="{url}&segment=init.mp4"',
    ]
    for index, seconds in enumerate(lengths):
        lines.extend([f"#EXTINF:{seconds:.6f},", f"{url}&segment={index}.m4s"])
    return ("\n".join([*lines, "#EXT-X-ENDLIST", ""])).encode()


def playlist(url: str, points: tuple[float, ...]) -> bytes:
    """
    生成可按时间寻址的同源点播清单。每个分片单独经过资源鉴权。

    :param url: 不含身份凭据的相对地址
    :param points: 含起点与终点的时间表
    :return: 播放列表
    """
    lengths = [end - start for start, end in zip(points, points[1:])]
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(max(lengths))}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for index, seconds in enumerate(lengths):
        lines.extend([f"#EXTINF:{seconds:.6f},", f"{url}&segment={index}.ts"])
    return ("\n".join([*lines, "#EXT-X-ENDLIST", ""])).encode()


def master_playlist(url: str) -> bytes:
    """
    提供两档对齐的 ABR 清单，不包含令牌和物理路径。

    :param url: 已核验的同源相对地址
    :return: 由播放器按带宽切换的主清单
    """
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH=4800000,AVERAGE-BANDWIDTH=3850000\n{url}&quality=720.m3u8\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH=1900000,AVERAGE-BANDWIDTH=1400000\n{url}&quality=480.m3u8\n").encode()


class BurnTrack(BaseModel):
    """
    由服务端枚举的字幕轨，客户端不能传递文件名、滤镜或轨道编号。
    """

    title: str = Field(description="展示给播放器的字幕轨标题")
    path: Path = Field(description="服务端已授权的字幕或视频路径")
    index: int | None = Field(default=None, description="内封字幕流下标，外挂字幕为空")
    bitmap: bool = Field(default=False, description="是否为图像字幕轨道")

    @property
    def profile(self) -> str:
        """
        绑定当前文件和字幕轨道。文件改名或切集后不能沿用同一档位标识。

        :return: 可公开的短标识
        """
        return "burn" + identity(self.path.name, self.index)[:12]


_SIDECAR_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "webvtt"}
_CAPTION_LIMIT = 8 * 1024 * 1024


def burn_tracks(path: Path, source_info: MediaServerMediaSource, sidecars: list[Path]) -> list[BurnTrack]:
    """
    按本机滤镜能力列出可单独手选的内封和外挂字幕，限制异常目录返回量。

    :param path: 播放版本的原始文件
    :param source_info: 已探测轨道信息
    :param sidecars: 同目录、已授权且与视频匹配的字幕
    :return: 当前版本允许烧录的字幕
    """
    features = conversion_capabilities()
    can_text = {"ass", "setpts"} <= features
    tracks = []
    if can_text:
        for candidate in sidecars:
            if candidate.suffix.lower() in _SIDECAR_FORMATS and candidate.stat().st_size <= _CAPTION_LIMIT:
                tracks.append(BurnTrack(title=candidate.name, path=candidate))
    for track in source_info.streams:
        if track.type != "subtitle" or track.index is None or track.index < 0:
            continue
        bitmap = track.codec in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
        if bitmap and "overlay" not in features:
            continue
        if not bitmap and (not can_text or track.codec not in {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}):
            continue
        label = track.title or track.language or track.codec
        tracks.append(BurnTrack(title=f"内封 {track.index} · {label}", path=path, index=track.index, bitmap=bitmap))
    return tracks[:32]


@lru_cache(maxsize=8)
def _captions(path: Path, index: int | None, stamp: int, size: int) -> bytes:
    """
    将已授权字幕强制按指定格式转成 ASS。原始文件名不会进入滤镜表达式。

    :param path: 视频或匹配的独立字幕
    :param index: 内封轨道，外挂时为空
    :param stamp: 文件修订时间
    :param size: 文件大小
    :return: 限长的 ASS 字幕数据
    """
    del stamp
    if index is None and size > _CAPTION_LIMIT:
        raise ValueError("外挂字幕过大")
    options = _INPUT if index is not None else [
        "-protocol_whitelist", "file", "-f", _SIDECAR_FORMATS[path.suffix.lower()],
    ]
    command = ["ffmpeg", "-nostdin", "-v", "error", *options, "-i", str(path),
               "-map", f"0:{index}" if index is not None else "0:s:0",
               "-c:s", "ass", "-f", "ass", "-fs", str(_CAPTION_LIMIT), "pipe:1"]
    data = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=20).stdout
    if len(data) >= _CAPTION_LIMIT or b"Dialogue:" not in data:
        raise ValueError("无法转换字幕")
    return data


def _video_options(mode: str, hdr: bool, start: float, burn: BurnTrack | None) -> list[str]:
    """
    两个码率的分片从同一时间点独立编码。字幕按原片时间轴合成。

    :param mode: 编码档位
    :param hdr: 是否需要映射至 SDR
    :param start: 当前分片起始秒数
    :param burn: 可选字幕
    :return: FFmpeg 输出视频参数
    """
    if mode in ("aac", "remux"):
        return ["-map", "0:v:0", "-c:v", "copy"]
    low = mode == "480"
    height, rate, peak = (480, 1150, 1400) if low else (720, 3500, 4000)
    filters = []
    if hdr:
        filters.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable,"
                       "zscale=t=bt709:m=bt709:r=tv")
    filters.append(f"scale=-2:min({height}\\,trunc(ih/2)*2),format=yuv420p")
    if burn and not burn.bitmap:
        filters.append(f"setpts=PTS+{start}/TB,ass=captions.ass,setpts=PTS-{start}/TB")
    if burn and burn.bitmap:
        graph = f"[0:v:0][0:{burn.index}]overlay=eof_action=pass," + ",".join(filters) + "[out]"
        options = ["-filter_complex", graph, "-map", "[out]"]
    else:
        options = ["-map", "0:v:0", "-vf", ",".join(filters)]
    return [*options, "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{rate}k",
            "-maxrate", f"{peak}k", "-bufsize", f"{peak * 2}k"]


def _split_fmp4_boxes(data: bytes) -> tuple[bytes, bytes]:
    """
    拆分分段 MP4 输出中的初始化头（ftyp/moov）与媒体片段（moof/mdat），剔除尾部随机访问索引。

    :param data: FFmpeg 输出的分段 MP4 字节流
    :return: (初始化段字节, 媒体分片字节)
    """
    init = bytearray()
    media = bytearray()
    offset = 0
    total = len(data)
    while offset + 8 <= total:
        size, box_type = struct.unpack(">I4s", data[offset : offset + 8])
        header = 8
        if size == 1:
            if offset + 16 > total:
                raise ValueError("分段 MP4 扩展长度头不完整")
            size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
            header = 16
        elif size == 0:
            size = total - offset
        if size < header or offset + size > total:
            raise ValueError("分段 MP4 盒子长度越界")
        chunk = data[offset : offset + size]
        if box_type in (b"ftyp", b"moov"):
            init.extend(chunk)
        elif box_type != b"mfra":
            media.extend(chunk)
        offset += size
    if offset != total:
        raise ValueError("分段 MP4 尾部存在未闭合字节")
    return bytes(init), bytes(media)


def _fmp4_command(path: Path, options: list[str], start: float, length: float, mode: str,
                  video_codec: str | None, copy_audio: bool, audio_index: int | None) -> tuple[list[str], int]:
    """
    构造按需生成分段 MP4 初始化段或媒体分片的 FFmpeg 命令，保留原始视频码流供客户端硬件解码。

    :param path: 已授权的本地媒体路径
    :param options: 输入协议与封装白名单参数
    :param start: 分片解码时间起点（秒）
    :param length: 分片持续时长（秒）
    :param mode: fmp4_init 或 fmp4
    :param video_codec: 源视频轨道编码名，HEVC 需补齐 hvc1 标签以兼容浏览器与 Apple 解码器
    :param copy_audio: 默认音轨是否已为可直接封装的 AAC
    :param audio_index: 默认音轨在输入文件中的流序号
    :return: (FFmpeg 参数列表, 输出字节上限)
    """
    audio_map = f"0:{audio_index}" if audio_index is not None and audio_index >= 0 else "0:a:0?"
    video_args = ["-map", "0:v:0", "-c:v", "copy"]
    if (video_codec or "").lower() in {"hevc", "h265"}:
        video_args.extend(["-tag:v", "hvc1"])
    audio_args = ["-map", audio_map, *(["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"])]
    if mode == "fmp4_init":
        command = [
            "ffmpeg", "-nostdin", "-v", "error", *options, "-threads", "2",
            "-i", str(path), "-t", "0.1", *video_args, *audio_args, "-threads", "2",
            "-movflags", _FMP4_MOVFLAGS, "-f", "mp4", "-fs", str(_INIT_RENDER_BYTES), "pipe:1",
        ]
        return command, _INIT_RENDER_BYTES
    pre_seek = max(0.0, start - 10.0)
    seek_start = max(0.0, start - 0.0005)
    seek_end = max(seek_start + 0.001, start + length - 0.0005)
    movflags = f"{_FMP4_MOVFLAGS}+frag_discont" if start > 0 else _FMP4_MOVFLAGS
    command = [
        "ffmpeg", "-nostdin", "-v", "error", *options, "-threads", "2",
        "-ss", f"{pre_seek:.6f}", "-copyts", "-i", str(path),
    ]
    if start > 0:
        command.extend(["-ss", f"{seek_start:.6f}"])
    command.extend([
        "-to", f"{seek_end:.6f}", *video_args, *audio_args, "-threads", "2",
        "-avoid_negative_ts", "disabled", "-output_ts_offset", f"{start:.6f}",
        "-movflags", movflags, "-f", "mp4", "-fs", str(_DIRECT_RENDER_BYTES), "pipe:1",
    ])
    return command, _DIRECT_RENDER_BYTES


def render(path: Path | AbstractContextManager[str], start: float, mode: str, hdr: bool = False, length: float = SEGMENT_SECONDS,
           burn: BurnTrack | None = None, *, remote: Optional[StorageDirectory] = None,
           disconnect: Future[None] | None = None, video_codec: str | None = None,
           copy_audio: bool = False, audio_index: int | None = None) -> bytes:
    """
    限并发、时长和输出大小，按需生成单张预览或独立媒体分片。

    :param path: 已校验的原始视频或绑定单个授权媒体的回环输入
    :param start: 服务端核对过的起始秒数
    :param mode: 预览或受支持的转换档位
    :param length: 当前分片时长
    :param hdr: 是否需要映射到标准动态范围
    :param burn: 需要合成到画面的已授权字幕
    :param remote: SMB 来源，仅允许固定时间轴的视频重编码
    :param disconnect: 当前请求断连时停止无人使用的转码
    :param video_codec: fMP4 直通时的源视频编码名
    :param copy_audio: fMP4 直通时是否直接复制默认 AAC 音轨
    :param audio_index: fMP4 直通时默认音轨的流序号
    :return: 本次请求的数据
    """
    if not isinstance(path, Path):
        if mode not in ("480", "720") or burn:
            raise ValueError("远程输入不支持当前转换档位")
        # 外部服务器的临时授权流不具备稳定的文件版本，仅供当前请求使用。
        return _render_process(path, start, mode, hdr, length, None, MediaRender(disconnect))
    if remote:
        if mode not in ("480", "720") or burn:
            raise ValueError("共享文件不支持当前转换档位")
        revision = _share_revision(remote, remote.get(path))
        if revision is None:
            return _render_process(smb_input(remote, path), start, mode, hdr, length, None, MediaRender(disconnect))

        def render_shared(job: MediaRender) -> bytes:
            """
            仅在确实需要转码时打开共享文件，复核版本后才交付缓存和等待者。

            :param job: 共享当前输出的转码任务
            :return: 本次请求的固定时间轴分片
            """
            data = _render_process(smb_input(remote, path), start, mode, hdr, length, None, job)
            if _share_revision(remote, remote.get(path)) != revision:
                raise OSError("共享文件已变化")
            return data

        return _rendered_media.segment((path, revision, start, mode, hdr, length, None), render_shared, disconnect)
    stamp = _stamp(path.stat())
    caption = (burn.path, burn.index, burn.bitmap, _stamp(burn.path.stat())) if burn else None
    direct = ((video_codec or "").lower(), copy_audio, audio_index) if mode in ("fmp4", "fmp4_init") else None
    return _rendered_media.segment(
        (path, stamp, start, mode, hdr, length, caption, direct),
        lambda job: _render_process(
            path, start, mode, hdr, length, burn, job,
            video_codec=video_codec, copy_audio=copy_audio, audio_index=audio_index,
        ),
        disconnect,
    )


def _render_process(path: Path | AbstractContextManager[str], start: float, mode: str, hdr: bool,
                    length: float, burn: BurnTrack | None, job: MediaRender, *,
                    video_codec: str | None = None, copy_audio: bool = False,
                    audio_index: int | None = None) -> bytes:
    """
    对已授权输入执行限并发、限时和限制输出大小的单次渲染。

    :param path: 已授权的源文件或临时回环输入
    :param start: 本次转码的起始秒数
    :param mode: 预览或转码档位
    :param hdr: 是否转换动态范围
    :param length: 本片时长秒数
    :param burn: 需要合成的字幕轨
    :param job: 本片共享的转码进程及断连状态
    :param video_codec: fMP4 直通时的源视频编码名
    :param copy_audio: fMP4 直通时是否直接复制默认音轨
    :param audio_index: fMP4 直通时默认音轨的流序号
    :return: 生成的完整分片或预览图
    """
    job.check()
    options = _INPUT if isinstance(path, Path) else _LOOPBACK_INPUT
    fmp4_mode = mode in ("fmp4", "fmp4_init")
    if fmp4_mode:
        if not isinstance(path, Path):
            raise ValueError("远程输入不支持当前转换档位")
        command, byte_limit = _fmp4_command(path, options, start, length, mode, video_codec, copy_audio, audio_index)
    else:
        byte_limit = _RENDER_BYTES
        command = ["ffmpeg", "-nostdin", "-v", "error", *options, "-threads", "2",
                   "-ss", str(start), "-i", str(path)]
        if mode == "preview":
            command.extend(["-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "mjpeg"])
        else:
            command.extend(["-t", str(length), *_video_options(mode, hdr, start, burn), "-map", "0:a:0?", "-threads", "2"])
            command.extend(["-c:a", "copy"] if mode == "remux" else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
            command.extend(["-avoid_negative_ts", "disabled", "-output_ts_offset", str(start), "-f", "mpegts"])
        command.extend(["-fs", str(byte_limit), "pipe:1"])
    with _process_slot(_RENDER_SLOTS), ExitStack() as stack:
        job.check()
        directory = None
        if not isinstance(path, Path):
            command[command.index("-i") + 1] = stack.enter_context(path)
        if burn and not burn.bitmap and not fmp4_mode:
            stat = burn.path.stat()
            captions = _captions(burn.path, burn.index, stat.st_mtime_ns, stat.st_size)
            directory = stack.enter_context(TemporaryDirectory(prefix="mp-captions-"))
            (Path(directory) / "captions.ass").write_bytes(captions)
        data = job.run(command, directory, _RENDER_TIMEOUT)
    if len(data) >= byte_limit:
        raise ValueError("分片超过大小限制")
    if fmp4_mode:
        init_data, segment_data = _split_fmp4_boxes(data)
        payload = init_data if mode == "fmp4_init" else segment_data
        if not payload:
            raise ValueError("分段 MP4 输出为空")
        return payload
    return data
