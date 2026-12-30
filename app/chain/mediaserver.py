"""
媒体服务器目录、条目、播放状态、图片访问与本地数据同步。
"""

import hashlib
import threading
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any, Callable, ContextManager, Dict, Generator, Iterable, List, Optional, Tuple, Union, cast

from app.application.mediaserver import (
    LibraryChangePath,
    LocalIndexBatch,
    MediaLibraryScope,
    MediaServerBrowseIndexUnavailable,
    MediaServerBrowseName,
    MediaServerQueryError,
    MediaServerRepository,
    MediaServerSyncItem,
    build_media_server_browse_index,
    cached_media_server_browse_index,
    current_library_scope,
    get_builtin_media_config,
    get_mediaserver_configs,
    library_change_path,
    media_library_scope,
)
from app.application.security.url import SecurityUtils
from app.chain.base import ChainBase
from app.runtime.events import Event, eventmanager
from app.runtime.features import media_enabled, music_enabled
from app.runtime.gc import release_task_memory
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.event import AuthCredentials
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER,
    LocalScanStatus,
    MediaServerBrowseIndex,
    MediaServerBrowseIndexQuery,
    MediaServerBrowseItem,
    MediaServerBrowsePage,
    MediaServerField,
    MediaServerFilterOptions,
    MediaServerItem,
    MediaServerItemDetail,
    MediaServerLibrary,
    MediaServerPlayItem,
    MediaServerProgressReportRequest,
    MediaServerQueryOptions,
    MediaServerSeasonInfo,
    WebhookEventInfo,
)
from app.schemas.token import TokenPayload
from app.schemas.types import EventType, MediaType

lock = threading.Lock()
_local_scan_lock = threading.Lock()

# 同步只保存本地缓存实际使用的业务内容；播放状态和展示资源不进入同步写端。
_SYNC_QUERY = MediaServerQueryOptions(fields=frozenset({
    MediaServerField.LIBRARY, MediaServerField.ORIGINAL_TITLE, MediaServerField.YEAR,
    MediaServerField.IDENTITY, MediaServerField.PATH, MediaServerField.MUSIC,
}))
_LIBRARY_SYNC_QUERY = MediaServerQueryOptions(fields=frozenset({MediaServerField.PATH, MediaServerField.COUNTS}))
_EPISODE_SYNC_QUERY = MediaServerQueryOptions(fields=frozenset())


class MediaServerChain(ChainBase):
    """
    媒体服务器处理链
    """

    def member_scope(self, user: TokenPayload, *, paged: bool = False) -> ContextManager[None]:
        """
        绑定当前成员和可选的数据库分页读取器。仓储只通过宿主上下文提供，不作为模块参数传给插件。

        :param user: 经宿主验证的本机成员
        :param paged: 分页列表开启持久化索引读取，单条查询无需绑定仓储
        :return: 离开调用后立即失效的成员上下文
        """
        return media_library_scope(member=user, page_reader=self.media_server_repository.local_page if paged else None)

    def member_source(self, user: TokenPayload, server: str | None = None, *, legacy_item: str | None = None,
                      children: bool = False) -> tuple[bool, Any]:
        """
        由宿主模块按成员身份解析保留来源及无来源的历史链接，未加载时拒绝外部服务接替保留名称。

        :param user: 已认证的本机成员
        :param server: 请求明确指定的来源
        :param legacy_item: 旧链接中的条目标识
        :param children: 是否需要选集子项
        :return: 内建媒体服务是否接管以及本次查询可复用的视图
        """
        result = self.run_module_strict(
            "mediaserver_member_source", user=user, server=server, legacy_item=legacy_item, children=children,
        )
        if result is None:
            return server == LOCAL_MEDIA_SERVER, None
        return cast(tuple[bool, Any], result)

    def user_library(self, user: TokenPayload, item_id: str | None = None, *, history: bool = True,
                     paged: bool = False, candidates: bool = False) -> Any:
        """
        由宿主模块创建当前请求的目录视图，成员身份不经过插件分发。
        """
        return self.run_module_strict(
            "mediaserver_user_library", user=user, item_id=item_id, history=history,
            page_reader=self.media_server_repository.local_page if paged else None,
            candidate_reader=self.media_server_repository.local_candidates if candidates else None,
        )

    @staticmethod
    def _sign_image_url(url: Optional[str]) -> Optional[str]:
        """
        为返回前端的媒体服务器图片 URL 添加代理签名。
        """
        return SecurityUtils.sign_url(url) if url else url

    @staticmethod
    def _normalize_item_type(item_type: Optional[str]) -> str:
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

    def _sign_library_images(
        self, libraries: Optional[List[MediaServerLibrary]]
    ) -> Optional[List[MediaServerLibrary]]:
        """
        给媒体库列表中的封面和封面组添加代理签名，并保留提供方失败状态。
        """
        if libraries is None:
            return None
        libraries = [library for library in libraries
                     if media_enabled(self._normalize_item_type(getattr(library, "type", None)))]
        for library in libraries:
            if library.image:
                library.image = self._sign_image_url(library.image)
            if library.image_list:
                signed_images: list[str] = []
                for image in library.image_list:
                    signed = self._sign_image_url(image)
                    if signed:
                        signed_images.append(signed)
                library.image_list = signed_images
        return libraries

    def _sign_play_item_images(
        self, items: Optional[List[MediaServerPlayItem]], *, server: Optional[str] = None
    ) -> Optional[List[MediaServerPlayItem]]:
        """
        给媒体服务器播放条目中的图片 URL 添加代理签名，并补充服务器配置名。

        :param items: 媒体服务器播放条目列表
        :param server: 可选服务器配置名称，补全缺失的 `item.server`
        :return: 签名后的条目列表，输入为 None 时原样返回
        """
        if items is None:
            return None
        items = [item for item in items if media_enabled(self._normalize_item_type(item.type))]
        for item in items:
            if server and not item.server:
                item.server = server
            if item.image:
                item.image = self._sign_image_url(item.image)
        return items

    def _sign_browse_item_images(self, item: MediaServerBrowseItem) -> MediaServerBrowseItem:
        """
        为媒体服务器浏览卡片或详情条目中的图片 URL 添加代理签名。

        :param item: 浏览卡片或详情对象
        :return: 原地签名后的对象
        """
        if item.poster:
            item.poster = self._sign_image_url(item.poster)
        if item.backdrop:
            item.backdrop = self._sign_image_url(item.backdrop)
        if item.thumb:
            item.thumb = self._sign_image_url(item.thumb)
        if isinstance(item, MediaServerItemDetail):
            for person in item.people:
                if person.image:
                    person.image = self._sign_image_url(person.image)
        return item

    def librarys(
        self,
        server: str,
        username: Optional[str] = None,
        hidden: bool = False,
        *,
        query: Optional[MediaServerQueryOptions] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[List[MediaServerLibrary]]:
        """
        获取媒体服务器所有媒体库

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :param user_token: 可选当前用户绑定的媒体服务器访问令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        """
        return self._sign_library_images(cast(
            Optional[List[MediaServerLibrary]],
            self.run_module(
                "mediaserver_librarys",
                server=server,
                username=username,
                hidden=hidden,
                **({"query": query} if query is not None else {}),
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        ))

    def items(
        self,
        server: str,
        library_id: Union[str, int],
        start_index: Optional[int] = 0,
        limit: Optional[int] = -1,
        *,
        query: Optional[MediaServerQueryOptions] = None,
    ) -> Generator[Any, None, None]:
        """
        委托具体客户端枚举媒体条目，由客户端处理协议分页、类型过滤与目录展开。

        :param server: 媒体服务器名称
        :param library_id: 媒体库ID，用于标识要获取的媒体库
        :param start_index: 服务端原始条目的起始索引，默认为 0
        :param limit: 单页请求上限；None 或 -1 表示读取全部，由支持内部分页的客户端分批请求
        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :yields: 统一媒体条目；结果数量可能因过滤或子目录展开与原始页长不同
        """
        yield from self.run_module(
            "mediaserver_items",
            server=server,
            library_id=library_id,
            start_index=start_index,
            limit=limit,
            **({"query": query} if query is not None else {}),
        )

    def items_count(self, server: str, library_id: Union[str, int]) -> Optional[int]:
        """
        获取指定媒体库可同步的媒体条目总数

        :param server: 媒体服务器名称
        :param library_id: 媒体库ID
        :return: 媒体条目总数，无法获取时返回None
        """
        return cast(Optional[int], self.run_module(
            "mediaserver_items_count",
            server=server,
            library_id=library_id,
        ))

    def media_count(self, server: str) -> Optional[int]:
        """
        获取指定媒体服务器可同步的电影、电视剧和音乐总数

        :param server: 媒体服务器名称
        :return: 电影、电视剧和音乐总数，无法获取时返回None
        """
        statistics = self.run_module("media_statistic", server=server)
        if not statistics:
            return None
        return sum(
            (statistic.movie_count or 0)
            + (statistic.tv_count or 0)
            + (statistic.music_count or 0)
            for statistic in statistics
        )

    def iteminfo(
        self, server: str, item_id: Union[str, int], *, query: Optional[MediaServerQueryOptions] = None
    ) -> MediaServerItem:
        """
        获取媒体服务器项目信息

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        """
        return cast(MediaServerItem, self.run_module(
            "mediaserver_iteminfo", server=server, item_id=item_id, **({"query": query} if query is not None else {})
        ))

    def find_item(
        self,
        item_id: str,
        *,
        server: Optional[str] = None,
        query: Optional[MediaServerQueryOptions] = None,
    ) -> Optional[Tuple[str, MediaServerItem]]:
        """
        在已启用的媒体服务器中按条目标识查找首个匹配项。

        :param item_id: 媒体服务器条目标识
        :param server: 可选的媒体服务器配置名称，用于避免跨服务器条目标识冲突
        :param query: 可选查询内容投影
        :return: 配置名称和匹配条目；未找到时返回 None
        """
        if not item_id:
            return None
        servers = [server] if server else [config.name for config in get_mediaserver_configs() if config.name]
        for server_name in servers:
            if not server_name:
                continue
            item = self.iteminfo(server=server_name, item_id=item_id, query=query)
            if item and str(item.item_id or item.id or "") == item_id:
                return server_name, item
        return None

    def search_library(
        self,
        keyword: str,
        types: Optional[List[str]] = None,
        limit: int = 30,
        *,
        server: Optional[str] = None,
        library_id: Optional[str] = None,
    ) -> List[MediaServerPlayItem]:
        """
        在已配置媒体服务器中搜索电影、电视剧和音乐单曲，并代理签名海报地址。

        :param keyword: 用户输入的搜索词
        :param types: 允许的业务类型；省略时搜索电影、电视剧和音乐
        :param limit: 返回的最大结果数，服务端适配器也会按此限制请求
        :param server: 可选媒体服务器配置名，省略时跨所有已启用实例搜索
        :param library_id: 可选媒体库标识，仅在指定媒体库内检索
        :return: 带媒体服务器配置名的海报结果
        """
        query = keyword.strip()
        if not query:
            return []
        default_types = [MediaType.MOVIE.value, MediaType.TV.value, MediaType.MUSIC.value]
        selected_types = [value for value in (types or default_types) if value and media_enabled(value)]
        if not selected_types:
            return []
        extra_kwargs: Dict[str, Any] = {}
        if server:
            extra_kwargs["server"] = server
        if library_id:
            extra_kwargs["library_id"] = library_id
        items = cast(
            List[MediaServerPlayItem],
            self.run_module(
                "mediaserver_search",
                keyword=query,
                types=selected_types,
                limit=max(1, min(limit, 50)),
                **extra_kwargs,
            ),
        )
        filtered = [item for item in items or [] if item.type in selected_types and item.item_id]
        seen: set[tuple[Optional[str], str]] = set()
        results: List[MediaServerPlayItem] = []
        for item in filtered:
            key = (item.server, str(item.item_id))
            if key in seen:
                continue
            seen.add(key)
            if item.image:
                item.image = self._sign_image_url(item.image)
            results.append(item)
        return results[:max(1, min(limit, 50))]

    def browse_items(
        self,
        server: str,
        *,
        library_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        item_type: Optional[str] = None,
        genre: Optional[str] = None,
        year: Optional[int] = None,
        played_filter: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        keyword: Optional[str] = None,
        start_index: int = 0,
        limit: int = 30,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[MediaServerBrowsePage]:
        """
        分页浏览指定媒体服务器媒体库，并签名返回图片地址。

        :param server: 媒体服务器配置名称
        :param library_id: 可选媒体库标识
        :param parent_id: 可选父目录标识
        :param item_type: 可选条目维度过滤
        :param genre: 可选风格过滤
        :param year: 可选年份过滤
        :param played_filter: 可选观看状态过滤
        :param sort_by: 排序键
        :param sort_order: 排序方向
        :param keyword: 库内关键词搜索
        :param start_index: 零基分页偏移
        :param limit: 单页数量上限
        :param username: 当前请求用户名
        :param user_token: 可选绑定令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 分页浏览结果；服务器不可用时返回 None
        """
        page = cast(
            Optional[MediaServerBrowsePage],
            self.run_module(
                "mediaserver_browse_items",
                server=server,
                library_id=library_id,
                parent_id=parent_id,
                item_type=item_type,
                genre=genre,
                year=year,
                played_filter=played_filter,
                sort_by=sort_by,
                sort_order=sort_order,
                keyword=keyword,
                start_index=start_index,
                limit=limit,
                username=username,
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        )
        if page:
            for item in page.items:
                if not item.server:
                    item.server = server
                self._sign_browse_item_images(item)
        return page

    def browse_index(
        self,
        query: MediaServerBrowseIndexQuery,
        *,
        account: int | str,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[MediaServerBrowseIndex]:
        """
        在现有媒体库浏览鉴权范围内获取全库名称索引。

        :param query: 媒体库范围、筛选和名称排序
        :param account: 已认证 MoviePilot 账号，用于隔离索引缓存
        :param username: 当前浏览的媒体服务器用户
        :param user_token: 严格限定到绑定用户的可选令牌
        :param remote_user_id: 持久化绑定的媒体服务器账号标识
        :return: 索引快照，找不到服务器时为 None
        :raises MediaServerBrowseIndexUnavailable: 当前媒体服务器查询失败
        """
        # 名称页的权限由上游查询决定。本地同步缓存仅补充上游已返回条目的拼音。
        def load() -> MediaServerBrowseIndex:
            """
            读取轻量名称页并结合已同步的拼音首字母。
            """
            pages = cast(Optional[Iterable[list[MediaServerBrowseName]]], self.run_module(
                "mediaserver_browse_names",
                server=query.server,
                query=query,
                username=username,
                user_token=user_token,
                remote_user_id=remote_user_id,
            ))
            return build_media_server_browse_index(
                pages if pages is not None else self._iter_browse_names(query, username, user_token, remote_user_id),
                lambda item_ids: self.media_server_repository.get_browse_initials(query.server, item_ids),
            )

        # 内建服务没有远端账号令牌，同一账号的目录与分级可随时变化，必须重新取得可见名称。
        if query.server == LOCAL_MEDIA_SERVER:
            return load() if current_library_scope() else None
        config = next((entry for entry in get_mediaserver_configs() if entry.name == query.server), None)
        if config is None:
            return None
        config_digest = hashlib.sha256(config.model_dump_json().encode()).digest()
        token_digest = hashlib.sha256(user_token.encode()).digest() if user_token else b""
        scope = (
            tuple(query.model_dump().items()), account, username, remote_user_id,
            token_digest, config_digest, music_enabled(),
        )
        return cached_media_server_browse_index(scope, load, refresh=query.refresh)

    def _iter_browse_names(
        self,
        query: MediaServerBrowseIndexQuery,
        username: Optional[str],
        user_token: Optional[str],
        remote_user_id: Optional[str],
    ) -> Generator[list[MediaServerBrowseName], None, None]:
        """
        为没有轻量名称查询的适配器逐页提取现有浏览结果。

        :param query: 浏览范围、筛选条件及名称排序
        :param username: 当前媒体服务器用户名
        :param user_token: 当前账号绑定令牌
        :param remote_user_id: 当前绑定远端标识
        :yields: 保留上游位置的名称页
        :raises MediaServerBrowseIndexUnavailable: 上游中断或分页偏移无法推进
        """
        start = 0
        while True:
            page = cast(Optional[MediaServerBrowsePage], self.run_module(
                "mediaserver_browse_items", **query.model_dump(), sort_by="name", start_index=start, limit=100,
                username=username, user_token=user_token, remote_user_id=remote_user_id,
            ))
            if not isinstance(page, MediaServerBrowsePage):
                raise MediaServerBrowseIndexUnavailable("媒体服务器未返回浏览内容")
            yield [
                MediaServerBrowseName(start + offset, item.item_id, item.title, item.item_type)
                for offset, item in enumerate(page.items)
            ]
            if not page.has_more:
                return
            next_start = page.next_start_index if page.next_start_index is not None else start + len(page.items)
            if next_start <= start:
                raise MediaServerBrowseIndexUnavailable("媒体服务器分页偏移未推进")
            start = next_start

    def filter_options(
        self,
        server: str,
        *,
        library_id: Optional[str] = None,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[MediaServerFilterOptions]:
        """
        查询指定媒体服务器媒体库可用的风格、年份与排序选项。

        :param server: 媒体服务器配置名称
        :param library_id: 可选媒体库标识
        :param username: 当前请求用户名
        :param user_token: 可选绑定令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 筛选项模型；不支持时返回 None
        """
        return cast(
            Optional[MediaServerFilterOptions],
            self.run_module(
                "mediaserver_filter_options",
                server=server,
                library_id=library_id,
                username=username,
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        )

    def item_detail(
        self,
        server: str,
        item_id: Union[str, int],
        *,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[MediaServerItemDetail]:
        """
        获取单个媒体服务器条目的完整详情并签名图片。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :param username: 当前请求用户名
        :param user_token: 可选绑定令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 完整详情模型；未找到时返回 None
        """
        detail = cast(
            Optional[MediaServerItemDetail],
            self.run_module(
                "mediaserver_item_detail",
                server=server,
                item_id=str(item_id),
                username=username,
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        )
        if detail:
            if not detail.server:
                detail.server = server
            self._sign_browse_item_images(detail)
        return detail

    def seasons(
        self,
        server: str,
        item_id: Union[str, int],
        *,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[List[MediaServerBrowseItem]]:
        """
        查询电视剧的全部季卡片信息并签名图片。

        :param server: 媒体服务器配置名称
        :param item_id: 电视剧条目标识
        :param username: 当前请求用户名
        :param user_token: 可选绑定令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 季卡片列表；失败时返回 None
        """
        items = cast(
            Optional[List[MediaServerBrowseItem]],
            self.run_module(
                "mediaserver_seasons",
                server=server,
                item_id=str(item_id),
                username=username,
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        )
        if items is not None:
            for item in items:
                if not item.server:
                    item.server = server
                self._sign_browse_item_images(item)
        return items

    def season_episodes(
        self,
        server: str,
        item_id: Union[str, int],
        *,
        season_id: Optional[str] = None,
        season: Optional[int] = None,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[List[MediaServerBrowseItem]]:
        """
        查询指定季的全部单集详情卡片并签名图片。

        :param server: 媒体服务器配置名称
        :param item_id: 电视剧或专辑条目标识
        :param season_id: 可选季条目标识
        :param season: 可选季号
        :param username: 当前请求用户名
        :param user_token: 可选绑定令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 单集卡片列表；失败时返回 None
        """
        items = cast(
            Optional[List[MediaServerBrowseItem]],
            self.run_module(
                "mediaserver_season_episodes",
                server=server,
                item_id=str(item_id),
                season_id=season_id,
                season=season,
                username=username,
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
        )
        if items is not None:
            for item in items:
                if not item.server:
                    item.server = server
                self._sign_browse_item_images(item)
        return items

    def get_subtitle_url(self, server: str, item_id: Union[str, int], subtitle_id: str) -> Optional[str]:
        """
        获取媒体服务器托管的外挂或可提取字幕上游流地址。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体条目标识
        :param subtitle_id: 代理字幕标识
        :return: 上游字幕流地址；不支持或未匹配时返回 None
        """
        return cast(
            Optional[str],
            self.run_module(
                "mediaserver_subtitle_url",
                server=server,
                item_id=str(item_id),
                subtitle_id=subtitle_id,
            ),
        )

    def get_chapter_image_url(
        self, server: str, item_id: Union[str, int], index: int, max_width: int = 320
    ) -> Optional[str]:
        """
        获取媒体服务器章节缩略图的上游地址。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体条目标识
        :param index: 章节在媒体服务器中的图片索引
        :param max_width: 请求的最大宽度像素
        :return: 上游章节缩略图地址；不支持或未匹配时返回 None
        """
        return cast(
            Optional[str],
            self.run_module(
                "mediaserver_chapter_image_url",
                server=server,
                item_id=str(item_id),
                index=int(index),
                max_width=max_width,
            ),
        )

    def prepare_playback_session(
        self,
        server: str,
        item_id: Union[str, int],
        *,
        media_source_id: Optional[str] = None,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        client_id: Optional[str] = None,
        device_name: Optional[str] = None,
        platform: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        向目标媒体服务器适配器申请播放会话上下文（含上游 PlaySessionId 与同源流头）。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体条目标识
        :param media_source_id: 可选多版本媒体源标识
        :param username: 可选 MoviePilot 用户名
        :param user_token: 可选用户绑定的访问令牌
        :param client_id: 客户端匿名稳定设备标识
        :param device_name: 客户端设备展示名
        :param platform: 客户端平台标识
        :param app_version: 客户端版本号
        :return: 会话上下文字典；不支持时返回 None
        """
        result = self.run_module(
            "mediaserver_playback_session",
            server=server,
            item_id=str(item_id),
            media_source_id=media_source_id,
            username=username,
            user_token=user_token,
            client_id=client_id,
            device_name=device_name,
            platform=platform,
            app_version=app_version,
        )
        return dict(result) if isinstance(result, dict) else None

    def set_played(
        self, server: str, item_id: str, *, played: bool, user_token: str,
        username: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> bool:
        """
        通过模块契约写入当前绑定账号的已播放状态。

        :param server: 媒体服务器配置名
        :param item_id: 媒体条目标识
        :param played: 目标已播放状态
        :param user_token: 当前绑定账号令牌
        :param username: 绑定时认证的远端用户名
        :param remote_user_id: 可选已持久化的远端用户标识
        :return: 目标模块明确确认成功时为 True
        """
        return self.run_module(
            "mediaserver_set_played", server=server, item_id=item_id,
            played=played, user_token=user_token, username=username,
            **({"remote_user_id": remote_user_id} if remote_user_id else {}),
        ) is True

    def delete_item(
        self,
        server: str,
        item_id: str,
        *,
        user_token: Optional[str] = None,
        username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        通过模块契约删除媒体服务器中的指定条目，确认删除后同步移除本地媒体库缓存记录。

        :param server: 媒体服务器配置名
        :param item_id: 媒体条目标识
        :param user_token: 可选当前绑定账号令牌；为 None 时由目标模块按实例配置处理
        :param username: 可选关联用户名
        :return: 包含 `deleted` 与 `status_code` 的结果字典；目标服务器不支持删除时返回 None
        """
        result = self.run_module(
            "mediaserver_delete_item",
            server=server,
            item_id=item_id,
            **({"user_token": user_token} if user_token is not None else {}),
            **({"username": username} if username else {}),
        )
        if not isinstance(result, dict):
            return None
        normalized = {
            "deleted": bool(result.get("deleted")),
            "status_code": int(result.get("status_code") or 0),
        }
        if normalized["deleted"]:
            try:
                self.media_server_repository.delete_item(server=server, item_id=item_id)
            except Exception as err:
                logger.warning(f"清理本地已删除媒体缓存失败（{server}/{item_id}）：{err}")
        return normalized

    def report_progress_detail(
        self,
        server: str,
        item_id: Union[str, int],
        position_ms: int,
        *,
        media_source_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        is_paused: bool = False,
        state: str = "playing",
        username: Optional[str] = None,
        play_session_id: Optional[str] = None,
        event_name: Optional[str] = None,
        client_id: Optional[str] = None,
        device_name: Optional[str] = None,
        platform: Optional[str] = None,
        app_version: Optional[str] = None,
        play_method: str = "DirectPlay",
        playback_time_ms: Optional[int] = None,
        audio_stream_index: Optional[int] = None,
        subtitle_stream_index: Optional[int] = None,
        user_token: Optional[str] = None,
        started_reported: bool = False,
        allow_userdata_write: bool = True,
        scrobbled: bool = False,
        seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        向媒体服务器回传客户端播放进度与会话生命周期，并返回结构化同步结果。

        :param seq: 客户端提供的会话内递增序号，旧客户端未提供时维持原协议
        :return: 统一包含 `reported`、`mode`、`started_sent`、`scrobbled`、`userdata_written`、
            `token_invalid`、`needs_account_bind` 与 `detail` 的结果字典
        """
        result = self.run_module(
            "mediaserver_report_progress",
            server=server,
            item_id=str(item_id),
            position_ms=position_ms,
            media_source_id=media_source_id,
            duration_ms=duration_ms,
            is_paused=is_paused,
            state=state,
            username=username,
            play_session_id=play_session_id,
            event_name=event_name,
            client_id=client_id,
            device_name=device_name,
            platform=platform,
            app_version=app_version,
            play_method=play_method,
            playback_time_ms=playback_time_ms,
            audio_stream_index=audio_stream_index,
            subtitle_stream_index=subtitle_stream_index,
            user_token=user_token,
            started_reported=started_reported,
            allow_userdata_write=allow_userdata_write,
            scrobbled=scrobbled,
            **({"seq": seq} if seq is not None else {}),
        )
        if isinstance(result, dict):
            event = result.get("playback_event")
            if (result.get("reported") and isinstance(event, tuple) and len(event) == 2
                    and isinstance(event[0], MediaServerItemDetail) and isinstance(event[1], MediaServerProgressReportRequest)
                    and event[1].server == server == LOCAL_MEDIA_SERVER):
                self.notify_local_playback(*event)
            return {
                "reported": bool(result.get("reported")),
                "mode": str(result.get("mode") or "unsupported"),
                "started_sent": bool(result.get("started_sent")),
                "scrobbled": bool(result.get("scrobbled")),
                "userdata_written": bool(result.get("userdata_written")),
                "token_invalid": bool(result.get("token_invalid")),
                "needs_account_bind": bool(result.get("needs_account_bind")),
                "detail": result.get("detail"),
            }
        reported = bool(result)
        return {
            "reported": reported,
            "mode": "session" if reported else "unsupported",
            "started_sent": reported and state in {"started", "playing"},
            "scrobbled": False,
            "userdata_written": False,
            "token_invalid": False,
            "needs_account_bind": False,
            "detail": None,
        }

    def authenticate_user(
        self,
        server: str,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
        token: Optional[str] = None,
    ) -> Optional[AuthCredentials]:
        """
        对指定媒体服务器实例执行一次用户账号或令牌认证，仅用于换取个人访问令牌。

        :param server: 目标媒体服务器配置名称
        :param username: 媒体服务器登录用户名或邮箱
        :param password: 媒体服务器登录密码
        :param token: 可选直接访问令牌（如 Plex 2FA 账号令牌）
        :return: 认证成功时的凭据对象；认证失败或服务不可用时返回 None
        """
        clean_token = (token or "").strip()
        if clean_token:
            creds = AuthCredentials(
                grant_type="token",
                username=username,
                password=None,
                mfa_code=None,
                code=None,
                token=clean_token,
            )
        else:
            creds = AuthCredentials(
                grant_type="password",
                username=username,
                password=password,
                mfa_code=None,
                code=None,
            )
        result = self.run_module("user_authenticate", credentials=creds, service_name=server)
        if isinstance(result, AuthCredentials) and result.token:
            return result
        return None

    def report_progress(
        self,
        server: str,
        item_id: Union[str, int],
        position_ms: int,
        *,
        media_source_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        is_paused: bool = False,
        state: str = "playing",
        username: Optional[str] = None,
    ) -> bool:
        """
        将客户端播放进度回传给媒体服务器。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体条目标识
        :param position_ms: 当前播放位置（毫秒）
        :param media_source_id: 可选媒体源标识
        :param duration_ms: 可选总时长（毫秒）
        :param is_paused: 是否暂停
        :param state: 播放状态
        :param username: 当前用户名
        :return: 回传成功返回 True
        """
        detail = self.report_progress_detail(
            server=server,
            item_id=item_id,
            position_ms=position_ms,
            media_source_id=media_source_id,
            duration_ms=duration_ms,
            is_paused=is_paused,
            state=state,
            username=username,
        )
        return bool(detail.get("reported"))

    def episodes(
        self, server: str, item_id: Union[str, int], *, query: Optional[MediaServerQueryOptions] = None
    ) -> List[MediaServerSeasonInfo]:
        """
        获取媒体服务器剧集信息

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        """
        return cast(List[MediaServerSeasonInfo], self.run_module(
            "mediaserver_tv_episodes", server=server, item_id=item_id, **({"query": query} if query is not None else {})
        ))

    def playing(
        self,
        server: str,
        count: Optional[int] = 20,
        username: Optional[str] = None,
        *,
        query: Optional[MediaServerQueryOptions] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[List[MediaServerPlayItem]]:
        """
        获取媒体服务器正在播放信息

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :param user_token: 可选当前用户绑定的媒体服务器访问令牌，显式指定时禁止回退配置账号
        :param remote_user_id: 可选已持久化的远端用户标识
        """
        return self._sign_play_item_images(
            self.run_module(
                "mediaserver_playing",
                count=count,
                server=server,
                username=username,
                **({"query": query} if query is not None else {}),
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
            server=server,
        )

    def latest(
        self,
        server: str,
        count: Optional[int] = 20,
        username: Optional[str] = None,
        *,
        query: Optional[MediaServerQueryOptions] = None,
        user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
        offset: int = 0,
    ) -> Optional[List[MediaServerPlayItem]]:
        """
        获取媒体服务器最新入库条目

        :param offset: 支持直接分页的服务从该位置开始返回条目
        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :param user_token: 当前用户绑定的媒体服务器访问令牌，供观看状态查询使用
        :param remote_user_id: 可选已持久化的远端用户标识
        """
        return self._sign_play_item_images(
            self.run_module(
                "mediaserver_latest",
                count=count,
                **({"offset": offset} if offset else {}),
                server=server,
                username=username,
                **({"query": query} if query is not None else {}),
                **({"user_token": user_token} if user_token else {}),
                **({"remote_user_id": remote_user_id} if remote_user_id else {}),
            ),
            server=server,
        )

    def get_latest_wallpapers(
        self,
        server: Optional[str] = None,
        count: Optional[int] = 10,
        remote: bool = True,
        username: Optional[str] = None,
        *,
        query: Optional[MediaServerQueryOptions] = None,
    ) -> List[str]:
        """
        获取最新最新入库条目海报作为壁纸，缓存1小时

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        """
        wallpapers = self.run_module(
            "mediaserver_latest_images",
            server=server,
            count=count,
            remote=remote,
            username=username,
            **({"query": query} if query is not None else {}),
        )
        signed_wallpapers: list[str] = []
        for wallpaper in wallpapers or []:
            signed = self._sign_image_url(wallpaper)
            if signed:
                signed_wallpapers.append(signed)
        return signed_wallpapers

    def get_latest_wallpaper(
        self,
        server: Optional[str] = None,
        remote: bool = True,
        username: Optional[str] = None,
        *,
        query: Optional[MediaServerQueryOptions] = None,
    ) -> Optional[str]:
        """
        获取最新最新入库条目海报作为壁纸，缓存1小时

        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        """
        wallpapers = self.get_latest_wallpapers(
            server=server,
            count=1,
            remote=remote,
            username=username,
            **({"query": query} if query is not None else {}),
        )
        return wallpapers[0] if wallpapers else None

    def get_play_url(self, server: str, item_id: Union[str, int]) -> Optional[str]:
        """
        获取播放地址
        """
        return cast(Optional[str], self.run_module("mediaserver_play_url", server=server, item_id=item_id))

    def get_stream_url(
        self,
        server: str,
        item_id: Union[str, int],
        item_type: Optional[str],
        media_source_id: Optional[str] = None,
        *,
        play_session_id: Optional[str] = None,
        user_token: Optional[str] = None,
    ) -> Optional[str]:
        """
        获取媒体服务器支持 HTTP Range 的原始媒体流地址，支持指定多版本媒体源与会话上下文。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :param item_type: 媒体服务器返回的条目类型
        :param media_source_id: 可选指定的多版本媒体源标识
        :param play_session_id: 可选上游播放会话标识
        :param user_token: 可选当前用户绑定的访问令牌
        :return: 原始媒体流地址；当前适配器不支持时返回 None
        """
        extra: Dict[str, Any] = {}
        if media_source_id:
            extra["media_source_id"] = media_source_id
        if play_session_id:
            extra["play_session_id"] = play_session_id
        if user_token:
            extra["user_token"] = user_token
        return cast(
            Optional[str],
            self.run_module(
                "mediaserver_stream_url",
                server=server,
                item_id=item_id,
                item_type=item_type,
                **extra,
            ),
        )

    def get_season_episode_ids(
        self, server: str, item_id: Union[str, int], season: int, *, query: Optional[MediaServerQueryOptions] = None
    ) -> Dict[int, str]:
        """
        获取指定季的集号到媒体服务器条目 ID 映射

        :param server: 媒体服务器名称
        :param item_id: 剧集在媒体服务器中的条目 ID
        :param season: 季号
        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :return: 集号到条目 ID 的映射，无数据时返回空字典
        """
        result = self.run_module(
            "mediaserver_season_episode_ids",
            server=server,
            item_id=item_id,
            season=season,
            **({"query": query} if query is not None else {}),
        )
        return cast(Dict[int, str], result or {})

    def get_image_cookies(
        self, server: Optional[str], image_url: str
    ) -> Optional[str | dict[str, Any]]:
        """
        获取图片的Cookies
        """
        return cast(str | dict[str, Any] | None, self.run_module(
            "mediaserver_image_cookies", server=server, image_url=image_url
        ))

    def _prepare_sync_contexts(
        self,
        mediaservers: List[Any],
        server: Optional[str],
        repository: MediaServerRepository,
    ) -> Tuple[List[Any], int, Dict[str, Any], Optional[int]]:
        """
        准备启用媒体服务器的同步库和进度总量。

        :return: (待同步服务器、服务器数量、服务器同步上下文、全局媒体总数)
        """
        enabled_servers = [
            item.name for item in mediaservers
            if item and item.enabled and isinstance(item.name, str) and item.name
        ]
        repository.delete_excluded_servers(enabled_servers)
        selected_servers = [
            item for item in mediaservers
            if item and item.enabled and isinstance(item.name, str)
            and (music_enabled() or item.type != "navidrome")
            and (not server or item.name == server)
        ]
        total_servers = len(selected_servers)
        contexts: Dict[str, Any] = {}
        global_media_total = 0
        global_counts_available = True
        for mediaserver in selected_servers:
            server_name = str(mediaserver.name or "")
            logger.info(f"正在统计媒体服务器 {server_name} 的待同步媒体数量")
            libraries = self.librarys(server_name, hidden=True, query=_LIBRARY_SYNC_QUERY)
            if not libraries:
                contexts[server_name] = None
                continue
            sync_libraries = mediaserver.sync_libraries or []
            selected_libraries = [
                library
                for library in libraries
                if media_enabled(self._normalize_item_type(getattr(library, "type", None)))
                and (not sync_libraries or "all" in sync_libraries or str(library.id) in sync_libraries)
            ]
            library_media_counts = {}
            for library in selected_libraries:
                if library.id is None:
                    continue
                media_count = getattr(library, "item_count", None)
                if media_count is None:
                    media_count = self.items_count(server=server_name, library_id=library.id)
                library_media_counts[str(library.id)] = media_count
                if media_count is None:
                    global_counts_available = False
                    logger.warning(
                        f"未获取到 {server_name} 媒体库 {library.name} 的媒体总数，同步进度将按媒体库完成度计算"
                    )
                else:
                    global_media_total += media_count
            contexts[server_name] = (selected_libraries, library_media_counts)
        return selected_servers, total_servers, contexts, global_media_total if global_counts_available else None

    def _sync_server_libraries(
        self,
        server_name: str,
        selected_libraries: List[Any],
        library_media_counts: Dict[str, Optional[int]],
        repository: MediaServerRepository,
        sync_time: str,
        progress_callback: Optional[Callable[..., None]],
        server_index: int,
        total_servers: int,
        global_media_total: Optional[int],
        global_media_finished: int,
    ) -> Tuple[int, int]:
        """
        同步单个媒体服务器的媒体库并清理陈旧条目。

        :return: (本服务器写入数量、更新后的全局已完成媒体数)
        """
        total_count = 0
        total_libraries = len(selected_libraries)
        for library_index, library in enumerate(selected_libraries, start=1):
            logger.info(f"正在同步 {server_name} 媒体库 {library.name} ...")
            library_media_total = library_media_counts.get(str(library.id))
            library_count = 0
            if library.id is None:
                continue
            for item in self.items(server=server_name, library_id=library.id, query=_SYNC_QUERY):
                if runtime_stop_state.is_system_stopped:
                    return total_count, global_media_finished
                if not item or not item.item_id or not media_enabled(self._normalize_item_type(item.item_type)):
                    continue
                logger.debug(f"正在同步 {item.title} ...")
                library_count += 1
                global_media_finished += 1
                seasoninfo = {}
                item_type = self._normalize_item_type(item.item_type)
                if item_type == MediaType.TV.value:
                    for episode in self.episodes(server_name, item.item_id, query=_EPISODE_SYNC_QUERY) or []:
                        if episode.season is None:
                            continue
                        seasoninfo[episode.season] = episode.episodes or []
                repository.upsert(
                    MediaServerSyncItem.from_item(
                        item,
                        item_type=item_type,
                        seasoninfo=seasoninfo,
                        sync_time=sync_time,
                        server=server_name,
                    )
                )
                if progress_callback:
                    if global_media_total:
                        progress_value = min(global_media_finished / global_media_total, 1) * 100
                    else:
                        library_progress = min(library_count / library_media_total, 1) if library_media_total else 0
                        server_progress = (library_index - 1 + library_progress) / total_libraries
                        progress_value = (server_index - 1 + server_progress) / total_servers * 100
                    progress_callback(
                        value=progress_value,
                        text=(
                            f"正在同步 {server_name} 媒体库 {library.name}（{library_count}/{library_media_total}）"
                            if library_media_total is not None
                            else f"正在同步 {server_name} 媒体库 {library.name}"
                        ),
                        data={
                            "total": total_servers,
                            "finished": server_index - 1,
                            "current": server_name,
                            "library_total": total_libraries,
                            "library_finished": library_index - 1,
                            "current_library": library.name,
                            "library_media_total": library_media_total,
                            "library_media_finished": library_count,
                            "media_total": global_media_total,
                            "media_finished": global_media_finished,
                        },
                    )
            logger.info(f"{server_name} 媒体库 {library.name} 同步完成，共同步数量：{library_count}")
            total_count += library_count
            if progress_callback:
                progress_value = (
                    min(global_media_finished / global_media_total, 1) * 100
                    if global_media_total
                    else (server_index - 1 + library_index / total_libraries) / total_servers * 100
                )
                progress_callback(
                    value=progress_value,
                    text=f"{server_name} 媒体库（{library_index}/{total_libraries}）{library.name} 同步完成",
                    data={
                        "total": total_servers,
                        "finished": server_index - 1,
                        "current": server_name,
                        "library_total": total_libraries,
                        "library_finished": library_index,
                        "current_library": library.name,
                        "library_media_total": library_media_total,
                        "library_media_finished": library_count,
                        "media_total": global_media_total,
                        "media_finished": global_media_finished,
                    },
                )
        stale_count = repository.delete_stale(
            server=server_name,
            sync_time=sync_time,
        )
        logger.info(f"媒体服务器 {server_name} 清理陈旧数据完成，删除数量：{stale_count}")
        return total_count, global_media_finished

    def notify_local_playback(self, item: MediaServerItemDetail, report: MediaServerProgressReportRequest) -> None:
        """
        在观看记录已被接受后发送宿主播放事件。仅分享条目编号和状态，不传路径、令牌、用户或标题。

        :param item: 已经成员授权的规范化条目
        :param report: 已通过会话及序号检查的播放状态
        """
        event = {"started": "playback.start", "paused": "playback.pause", "stopped": "playback.stop"}.get(report.state)
        if not event:
            return
        percentage = min(100.0, 100 * report.position_ms / report.duration_ms) if report.duration_ms else None
        info = WebhookEventInfo(event=event, channel="local", server_name=LOCAL_MEDIA_SERVER,
                                item_type=item.item_type, media_type=item.media_type,
                                item_id=item.item_id, percentage=percentage)
        try:
            self.eventmanager.send_event(EventType.WebhookMessage, info)
        except Exception as exc:
            logger.warning("本地播放事件未能通知，已保存观看进度：%s", type(exc).__name__)

    @eventmanager.register(EventType.AudioTransferComplete)
    def refresh_after_audio_transfer(self, event: Event) -> None:
        """
        音乐整理事件与视频整理共用变更合并和授权目录筛选。
        """
        if music_enabled():
            self.refresh_after_transfer(event)

    @eventmanager.register(EventType.TransferComplete)
    def refresh_after_transfer(self, event: Event) -> None:
        """
        整理成功提交后同时检查源、目标目录，覆盖跨库移动和未启用刮削的整理任务。
        """
        data = event.event_data
        source = data.get("fileitem") if isinstance(data, dict) else getattr(data, "fileitem", None)
        transfer = data.get("transferinfo") if isinstance(data, dict) else getattr(data, "transferinfo", None)
        paths = set()
        for item in (source, getattr(transfer, "target_item", None), getattr(transfer, "target_diritem", None)):
            if item and getattr(item, "path", None):
                paths.add(library_change_path(getattr(item, "storage", None), Path(item.path)))
        if paths:
            from app.application.localrefresh import request_local_refresh

            request_local_refresh(paths)

    def refresh_local_paths(self, paths: set[LibraryChangePath]) -> None:
        """
        先定位分库，释放发现作用域后再分库更新。某个目录失败时仍尝试其它目录。
        """
        with media_library_scope(background=True):
            scope = current_library_scope()
            if not scope or not scope.background or not get_builtin_media_config():
                return
            libraries = scope.catalog.affected_libraries(paths)
        failed = False
        for library_id in libraries:
            try:
                self.sync_local(library_id, changed_paths=frozenset(paths))
            except (OSError, MediaServerQueryError):
                failed = True
        if failed:
            raise MediaServerQueryError("部分本地媒体库刷新失败")

    @staticmethod
    def local_index_enabled() -> bool:
        """只在宿主实际装载了本地模块且至少配置一个分库时注册定时服务。"""
        try:
            with media_library_scope(background=True):
                conf = get_builtin_media_config()
                return bool(conf and conf.enabled)
        except MediaServerQueryError:
            logger.warning("本地媒体库配置无效，暂不注册索引任务")
            return False

    async def index_local_library(self, progress_callback: Optional[Callable[..., None]] = None) -> None:
        """保持调度任务所有权到扫描终态，手动启动时立即释放 HTTP 请求线程。"""
        from app.application.localrefresh import run_scheduled_scan
        from app.runtime.thread import ThreadHelper

        # 使用宿主托管的后台线程池。即使调度器关闭，队列也会在写库结束后才归还扫描权。
        await ThreadHelper().run(
            run_scheduled_scan, lambda: self.sync_local(progress_callback=progress_callback, scheduled=True),
        )

    def sync_local(self, library_id: Optional[str] = None,
                   progress_callback: Optional[Callable[..., None]] = None, *,
                   recheck_metadata: bool = False,
                   changed_paths: frozenset[LibraryChangePath] = frozenset(), scheduled: bool = False) -> Optional[tuple[int, int]]:
        """
        在同一后台快照内枚举并原子发布本地作品。未装载模块时保留现有索引。

        :param library_id: 单库刷新同时包含同一合并组，省略时刷新全部
        :param progress_callback: 接收扫描和提交进度
        :param recheck_metadata: 后台取得执行权后再使所选分库的元数据缓存失效
        :param changed_paths: 整理或刮削的增量提示，只核对受影响的存储和目录
        :param scheduled: 定时任务按目录增量检查，已有直接同步在途时跳过本轮
        :return: 更新和删除数量，未配置或停止时返回 None
        :raises MediaServerQueryError: 配置变化、模块响应异常或成员调用试图发布索引
        """
        if not _local_scan_lock.acquire(blocking=not scheduled):
            return None
        try:
            with media_library_scope(background=True, library_id=library_id, refresh=True, changed_paths=changed_paths,
                                    recheck_metadata=recheck_metadata, incremental=scheduled):
                return self._sync_local_scope(library_id, progress_callback)
        finally:
            _local_scan_lock.release()
            # 先退出作用域，断开候选目录、卡片和批次的引用，再归还工作线程的空闲页。
            release_task_memory()

    def _sync_local_scope(self, library_id: Optional[str],
                          progress_callback: Optional[Callable[..., None]]) -> Optional[tuple[int, int]]:
        """只在取得扫描所有权后更新状态，分库手动刷新和独立定时服务共用进度。"""
        from app.application.localrefresh import (
            LocalScanStopped,
            is_local_scan_stopped,
            local_scan_status,
            record_local_scan,
        )

        def progress(value: float, text: str) -> None:
            """
            仅将进度投影给管理员，沿用外层调度器的回调。
            """
            if is_local_scan_stopped():
                raise LocalScanStopped()
            record_local_scan(
                LocalScanStatus(state="running", progress=int(value), library_id=library_id, message=text)
            )
            if progress_callback:
                progress_callback(value=value, text=text)

        try:
            result = self._publish_local_snapshot(library_id, progress)
        except LocalScanStopped:
            record_local_scan(LocalScanStatus(state="stopped", library_id=library_id,
                                              progress=local_scan_status().progress,
                                              message="已停止媒体库索引"))
            return None
        except Exception:
            record_local_scan(LocalScanStatus(state="failed", library_id=library_id, progress=local_scan_status().progress,
                                              message="索引未更新，请检查目录挂载、权限和数据库"))
            raise
        if result is None:
            record_local_scan(LocalScanStatus())
            return None
        changed, removed, skipped = result
        message = f"本地媒体库同步完成，更新 {changed} 部，移除 {removed} 部"
        if skipped:
            message += f"，跳过 {skipped} 个分库，保留原索引"
        record_local_scan(LocalScanStatus(state="complete", library_id=library_id, progress=100,
                                          changed=changed, removed=removed, message=message))
        if progress_callback:
            progress_callback(value=100, text=message)
        return changed, removed

    def _collect_local_items(
        self, libraries: list[MediaServerLibrary], progress_callback: Callable[..., None], *,
        partial_items: Callable[[str], Iterable[MediaServerItem]] | None = None,
    ) -> dict[str, MediaServerSyncItem]:
        """
        逐库收集兼容投影，按稳定作品编号合并重复版本，并在迭代期间响应停止信号。

        :param libraries: 本次扫描确认的候选分库
        :param progress_callback: 管理员进度回调
        :param partial_items: 原索引已复核时，仅读取局部批次涉及的兼容条目
        :return: 尚未提交的顶层作品
        """
        from app.application.localrefresh import LocalScanStopped, is_local_scan_stopped

        rows: dict[str, MediaServerSyncItem] = {}
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        for number, library in enumerate(libraries, start=1):
            if is_local_scan_stopped():
                raise LocalScanStopped()
            progress_callback(
                value=80 + 12 * (number - 1) / len(libraries),
                text=f"正在扫描 {library.name}（{number}/{len(libraries)}）",
            )
            items = partial_items(str(library.id)) if partial_items is not None else self.run_module_strict(
                "mediaserver_items", server=LOCAL_MEDIA_SERVER, library_id=library.id,
                start_index=0, limit=-1, query=_SYNC_QUERY,
            )
            if items is None:
                raise MediaServerQueryError("无法读取本地媒体库条目")
            for item in items:
                if is_local_scan_stopped():
                    raise LocalScanStopped()
                key = str(item.item_id or "")
                if key not in rows:
                    rows[key] = MediaServerSyncItem.from_item(
                        item, item_type=self._normalize_item_type(item.item_type),
                        seasoninfo=item.seasoninfo or {}, sync_time=stamp, server=LOCAL_MEDIA_SERVER,
                    )
            progress_callback(value=80 + 12 * number / len(libraries), text=f"已扫描 {library.name}，共 {len(rows)} 部")
        return rows

    def _publish_local_snapshot(self, library_id: Optional[str],
                                progress_callback: Callable[..., None]) -> Optional[tuple[int, int, int]]:
        """
        只替换本次完整核对的分库，所有存储访问在数据库事务前完成。

        :return: 更新作品、移除作品和跳过分库的数量，未启动或已中止时返回空值
        """
        from app.application.localrefresh import LocalScanStopped, is_local_scan_stopped

        scope = current_library_scope()
        if not scope or not scope.background:
            raise MediaServerQueryError("成员视图不可用于更新媒体库索引")
        conf = get_builtin_media_config()
        if not conf:
            return None
        expected = self.media_server_repository.local_generations()
        if not conf.enabled:
            return (*self.media_server_repository.replace_local([], None, {}, batches=[], expected=expected), 0)
        if is_local_scan_stopped():
            raise LocalScanStopped()
        scope.progress = progress_callback
        started = monotonic()
        progress_callback(value=0, text="正在检查本地媒体目录")
        if self._confirm_unchanged_local_snapshot(scope, library_id, expected, progress_callback):
            logger.debug("本地媒体库目录未变化，校准 %.3f 秒，继续使用已提交索引", monotonic() - started)
            return 0, 0, 0
        libraries = self.run_module_strict(
            "mediaserver_librarys", server=LOCAL_MEDIA_SERVER, username=None, hidden=True,
            query=_LIBRARY_SYNC_QUERY,
        )
        if libraries is None or not scope.catalog:
            raise MediaServerQueryError("未能确认本地媒体库目录")
        revisions = scope.catalog.confirmed_revisions()
        if is_local_scan_stopped():
            raise LocalScanStopped()
        pending = len(scope.catalog.folders) - scope.catalog.reused
        skipped = pending - len(revisions)
        if not revisions:
            return 0, 0, skipped
        if not set(revisions).issubset(str(row.id) for row in libraries):
            raise MediaServerQueryError("未能确认本地媒体库目录")
        # 全量扫描中途掉盘也必须缩小替换范围，否则空结果会清理离线库的条目和指纹。
        selected = set(revisions) if library_id or skipped or scope.catalog.reused else None
        incremental = selected is not None and scope.catalog.can_update_projection()
        bases = self.media_server_repository.local_revisions(expected) if incremental else None
        batches = scope.catalog.prepare_batches(revisions, bases)
        items = self._prepare_local_projection(scope, libraries, batches, revisions, progress_callback)
        progress_callback(value=95, text=f"正在复核本地媒体库索引（本次处理 {len(items)} 部）")
        if is_local_scan_stopped():
            raise LocalScanStopped()
        confirmed = scope.catalog.confirmed_revisions()
        if not confirmed.items() <= revisions.items():
            raise MediaServerQueryError("本地媒体库在准备入库期间发生变化")
        if not confirmed:
            return 0, 0, pending
        if confirmed != revisions:
            # 准备投影时掉盘，保留掉盘分库及其合并组的旧记录。其余已确认的批次仍可发布。
            items, batches = self._retain_confirmed_local_projection(items, batches, confirmed)
            selected = set(confirmed)
            skipped = pending - len(confirmed)
        prepared = monotonic()
        changed, removed = self.media_server_repository.replace_local(
            items, selected, confirmed, batches=batches, expected=expected,
            incremental=incremental,
        )
        committed = monotonic()
        scope.catalog.publish(confirmed)
        logger.debug("本地媒体库索引，分库 %d，作品 %d，变更 %d，移除 %d，跳过 %d，准备 %.3f 秒，写库 %.3f 秒，发布 %.3f 秒",
                     len(confirmed), len(items), changed, removed, skipped, prepared - started,
                     committed - prepared, monotonic() - committed)
        return changed, removed, skipped

    @staticmethod
    def _retain_confirmed_local_projection(items: list[MediaServerSyncItem], batches: list[LocalIndexBatch],
                                           confirmed: dict[str, str]
                                           ) -> tuple[list[MediaServerSyncItem], list[LocalIndexBatch]]:
        """
        所有合并分库已由调用方共同确认，兼容投影和目录批次只保留该确认范围。
        """
        return ([item for item in items if item.library in confirmed], [batch for batch in batches if batch.library in confirmed])

    def _prepare_local_projection(self, scope: MediaLibraryScope, libraries: list[MediaServerLibrary],
                                  batches: list[LocalIndexBatch], revisions: dict[str, str],
                                  progress: Callable[..., None]) -> list[MediaServerSyncItem]:
        """
        单库局部提交只生成受影响作品。完整快照仍按原分库顺序去重，再过滤未确认的分库。
        """
        if len(batches) == 1 and batches[0].base_fingerprint is not None:
            batch = batches[0]
            return list(self._collect_local_items(
                [row for row in libraries if row.id == batch.library], progress,
                partial_items=lambda key: scope.catalog.projection_items(key, batch.works),
            ).values())
        return [row for row in self._collect_local_items(libraries, progress).values() if row.library in revisions]

    def _confirm_unchanged_local_snapshot(self, scope: MediaLibraryScope, library_id: Optional[str],
                                          expected: dict[str, str], progress: Callable[..., None]) -> bool:
        """
        定时或文件事件校准没有改动时，只确认回执。手动刷新仍检查卡片缓存和兼容投影。
        """
        if not expected or not (scope.incremental or scope.changed_paths) or scope.recheck_metadata:
            return False
        catalog = scope.catalog
        unchanged = catalog.unchanged_revisions()
        if not unchanged or (not library_id and {folder.id for folder in catalog.folders} != expected.keys()):
            return False
        current = self.media_server_repository.local_revisions(expected)
        if any(current.get(key) != revision for key, revision in unchanged.items()):
            return False
        complete = len(unchanged) == len(catalog.folders)
        if complete:
            progress(value=95, text="正在确认未变化的本地媒体库索引")
        elif any(folder.merge_group for folder in catalog.folders):
            # 跨库合并的作品需要所有分库一起生成，不能拆开确认。
            return False
        catalog.confirm_unchanged(unchanged)
        return complete

    def sync(
            self,
            progress_callback: Optional[Callable[..., None]] = None,
            server: Optional[str] = None,
    ) -> None:
        """
        兼容媒体库同步公开入口，委托给内部同步执行阶段。

        定时器、API 和插件使用该稳定入口；内部阶段负责统计、逐库读取、写入和陈旧清理，
        以便后续独立演进进度策略而不改变调用方参数。
        """
        if server == LOCAL_MEDIA_SERVER:
            self.sync_local(progress_callback=progress_callback)
            return
        if server is None:
            try:
                local = self.sync_local()
            except MediaServerQueryError:
                # 后台全局任务仍要允许其它服务完成；本地失败必须向任务调用者传播。
                self._execute_sync(progress_callback=progress_callback, server=server)
                raise
            if local is not None and not get_mediaserver_configs(include_disabled=True):
                if progress_callback:
                    progress_callback(value=100, text=f"本地媒体库同步完成，更新 {local[0]} 部，移除 {local[1]} 部")
                return
        return self._execute_sync(
            progress_callback=progress_callback,
            server=server,
        )

    def _execute_sync(
            self,
            progress_callback: Optional[Callable[..., None]] = None,
            server: Optional[str] = None,
    ) -> None:
        """
        同步全部或指定媒体服务器的媒体库数据到本地数据库

        :param progress_callback: 定时服务进度更新回调
        :param server: 指定媒体服务器名称，为空时同步全部已启用服务器
        """
        mediaservers = get_mediaserver_configs(include_disabled=True)
        if not mediaservers:
            if progress_callback:
                progress_callback(value=100, text="未配置媒体服务器，跳过同步")
            return
        with lock:
            total_count = 0
            repository = self.media_server_repository
            mediaservers, total_servers, server_sync_contexts, global_media_total = (
                self._prepare_sync_contexts(mediaservers, server, repository)
            )
            if progress_callback:
                progress_callback(
                    value=0,
                    text=f"开始同步媒体服务器，共 {total_servers} 个 ...",
                    data={"total": total_servers, "finished": 0},
                )
            if not total_servers:
                if progress_callback:
                    progress_callback(
                        value=100,
                        text=(
                            f"媒体服务器 {server} 未启用或不存在"
                            if server else "没有已启用的媒体服务器"
                        ),
                    )
                return

            server_index = 0
            global_media_finished = 0
            for mediaserver in mediaservers:
                if not mediaserver:
                    continue
                logger.info(f"正在准备同步媒体服务器 {mediaserver.name} 的数据")
                if not mediaserver.enabled:
                    logger.info(f"媒体服务器 {mediaserver.name} 未启用，跳过")
                    continue
                server_index += 1
                server_name = str(mediaserver.name or "")
                if progress_callback:
                    progress_value = (
                        global_media_finished / global_media_total * 100
                        if global_media_total else
                        (server_index - 1) / total_servers * 100
                    )
                    progress_callback(
                        value=progress_value,
                        text=(
                            f"正在同步媒体服务器"
                            f"（{server_index}/{total_servers}）{server_name} ..."
                        ),
                        data={
                            "total": total_servers,
                            "finished": server_index - 1,
                            "current": server_name,
                            "media_total": global_media_total,
                            "media_finished": global_media_finished,
                        },
                    )
                logger.info(f"开始同步媒体服务器 {server_name} 的数据 ...")
                sync_context = server_sync_contexts.get(server_name)
                if sync_context is None:
                    logger.info(f"没有获取到媒体服务器 {server_name} 的媒体库，跳过")
                    if progress_callback:
                        progress_value = (
                            global_media_finished / global_media_total * 100
                            if global_media_total else
                            server_index / total_servers * 100
                        )
                        progress_callback(
                            value=progress_value,
                            text=f"媒体服务器 {server_name} 无可同步媒体库",
                            data={
                                "total": total_servers,
                                "finished": server_index,
                                "media_total": global_media_total,
                                "media_finished": global_media_finished,
                            },
                        )
                    continue
                sync_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
                selected_libraries, library_media_counts = sync_context
                server_count, global_media_finished = self._sync_server_libraries(
                    server_name=server_name,
                    selected_libraries=selected_libraries,
                    library_media_counts=library_media_counts,
                    repository=repository,
                    sync_time=sync_time,
                    progress_callback=progress_callback,
                    server_index=server_index,
                    total_servers=total_servers,
                    global_media_total=global_media_total,
                    global_media_finished=global_media_finished,
                )
                if runtime_stop_state.is_system_stopped:
                    return
                total_count += server_count
                logger.info(f"媒体服务器 {server_name} 数据同步完成，总同步数量：{total_count}")
                if progress_callback:
                    progress_value = (
                        min(global_media_finished / global_media_total, 1) * 100
                        if global_media_total else
                        server_index / total_servers * 100
                    )
                    progress_callback(
                        value=progress_value,
                        text=(
                            f"媒体服务器（{server_index}/{total_servers}）"
                            f"{server_name} 同步完成"
                        ),
                        data={
                            "total": total_servers,
                            "finished": server_index,
                            "media_total": global_media_total,
                            "media_finished": global_media_finished,
                        },
                    )
            if progress_callback:
                progress_callback(value=100, text="媒体服务器同步完成")
