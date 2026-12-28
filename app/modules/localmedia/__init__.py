"""
MoviePilot 自有媒体库宿主模块。启动时不触碰挂载点，按请求建立独立视图。
"""

from collections.abc import Iterator
from typing import Any, Optional, Union

from app.application.localrefresh import request_local_refresh, request_local_scan
from app.application.mediaserver import current_library_scope
from app.domain.context import MediaInfo, MusicInfo
from app.modules import _ModuleBase
from app.modules.localmedia.library import LocalCatalog, LocalLibrary, _index
from app.schemas.dashboard import Statistic
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER as SERVER,
)
from app.schemas.mediaserver import (
    ExistMediaInfo,
    MediaServerItem,
    MediaServerLibrary,
    MediaServerPlayItem,
    MediaServerQueryOptions,
    MediaServerSeasonInfo,
    RefreshMediaItem,
)
from app.schemas.system import MediaServerConf
from app.schemas.token import TokenPayload
from app.schemas.types import MediaServerType, ModuleType


class LocalMediaModule(_ModuleBase):
    """
    以本地登录主体作为访问凭据的只读媒体服务器，无需外部账号或常驻扫描任务。
    """

    @staticmethod
    def get_name() -> str:
        """
        返回本地媒体服务的名称。
        """
        return SERVER

    @staticmethod
    def get_type() -> ModuleType:
        """
        声明媒体服务器能力。
        """
        return ModuleType.MediaServer

    @staticmethod
    def get_subtype() -> MediaServerType:
        """
        区分本地目录与远程媒体服务。
        """
        return MediaServerType.Local

    @staticmethod
    def get_priority() -> int:
        """
        本地库仅响应显式指定的宿主请求。
        """
        return 10

    def init_setting(self) -> None:
        """
        目录配置实时读取，不使用外部媒体服务器的密钥或启用开关。
        """

    def init_module(self) -> None:
        """
        初始化时没有需要建立的远程连接。
        """

    def test(self) -> tuple[bool, str]:
        """
        不主动探测成员目录，路径可读性在保存时验证。
        """
        return True, "使用本地目录，无需连接测试"

    def stop(self) -> None:
        """
        释放可复用索引，用户历史不随模块释放。
        """
        _index.cache_clear()

    @staticmethod
    def get_instance(name: Optional[str] = None) -> Optional[LocalCatalog]:
        """
        只在宿主明确绑定的作用域内创建目录。没有身份或未获任何目录授权时不提供实例。
        """
        scope = current_library_scope()
        if scope is None or name not in (None, SERVER):
            return None
        if scope.catalog is None:
            scope.catalog = LocalCatalog(scope)
        catalog: LocalCatalog = scope.catalog
        return catalog if catalog.folders else None

    @classmethod
    def get_instances(cls) -> dict[Optional[str], Any]:
        """
        返回本次调用可用的只读服务，禁止持有进程级成员实例。
        """
        catalog = cls.get_instance()
        return {SERVER: catalog} if catalog else {}

    @classmethod
    def builtin_media_config(cls) -> Optional[MediaServerConf]:
        """
        仅向服务目录投影保留名称和能力，不写入外部服务器配置。
        """
        catalog = cls.get_instance()
        scope = current_library_scope()
        if not catalog and not (scope and scope.background and scope.catalog.configured):
            return None
        return MediaServerConf(name=SERVER, type="local", enabled=bool(catalog))

    def mediaserver_librarys(
        self, server: str, username: Optional[str] = None, hidden: bool = False, *,
        query: Optional[MediaServerQueryOptions] = None, user_token: Optional[str] = None,
        remote_user_id: Optional[str] = None,
    ) -> Optional[list[MediaServerLibrary]]:
        """
        按授权返回分库。远端账户参数不能代替本机身份，拒绝任何隐式账户回退。
        """
        del hidden, query
        if username or user_token or remote_user_id:
            return None
        catalog = self.get_instance(server)
        return catalog.view.libraries() if catalog else None

    def mediaserver_items(
        self, server: str, library_id: Union[str, int], start_index: Optional[int] = 0,
        limit: Optional[int] = -1, *, query: Optional[MediaServerQueryOptions] = None,
    ) -> Optional[Iterator[MediaServerItem]]:
        """
        返回指定分库的同步迭代器，保留延迟枚举时的异常。
        """
        del query
        catalog = self.get_instance(server)
        return catalog.items(str(library_id), max(0, start_index or 0), limit) if catalog else None

    def mediaserver_items_count(self, server: str, library_id: Union[str, int]) -> Optional[int]:
        """
        按库标识统计可同步作品数，未知分库不伪装为空库。
        """
        catalog = self.get_instance(server)
        if not catalog:
            return None
        return next((row.item_count for row in catalog.view.libraries() if row.id == str(library_id)), None)

    def mediaserver_iteminfo(self, server: str, item_id: Union[str, int], *,
                             query: Optional[MediaServerQueryOptions] = None) -> Optional[MediaServerItem]:
        """
        按当前可见编号或兼容别名返回无路径条目。
        """
        del query
        catalog = self.get_instance(server)
        return catalog.item(str(item_id)) if catalog else None

    def mediaserver_tv_episodes(self, server: str, item_id: Union[str, int], *,
                                query: Optional[MediaServerQueryOptions] = None) -> Optional[list[MediaServerSeasonInfo]]:
        """
        使用同一快照列出已入库季集，保留特别篇和中间缺集。
        """
        row = self.mediaserver_iteminfo(server, item_id, query=query)
        return [MediaServerSeasonInfo(season=k, episodes=v) for k, v in (row.seasoninfo or {}).items()] if row else None

    def mediaserver_season_episode_ids(self, server: str, item_id: Union[str, int], season: int, *,
                                       query: Optional[MediaServerQueryOptions] = None) -> Optional[dict[int, str]]:
        """
        将标准季集映射到当前授权视图的可播放编号。
        """
        del query
        catalog = self.get_instance(server)
        if not catalog or not (item := catalog.item(str(item_id))) or not item.item_id:
            return None
        return dict(catalog.episodes.get(item.item_id, {}).get(season, {}))

    def mediaserver_latest(self, server: Optional[str], count: Optional[int] = 20, username: Optional[str] = None, *,
                           query: Optional[MediaServerQueryOptions] = None, user_token: Optional[str] = None,
                           remote_user_id: Optional[str] = None) -> Optional[list[MediaServerPlayItem]]:
        """
        按显式作用域返回最新条目，不接受远程账号或插件提供的用户名代替授权。
        """
        del query
        if username or user_token or remote_user_id:
            return None
        catalog = self.get_instance(server)
        return catalog.view.home(count or 20) if catalog else None

    def mediaserver_search(self, keyword: str, types: list[str], limit: int, server: Optional[str] = None,
                           library_id: Optional[str] = None) -> Optional[list[MediaServerPlayItem]]:
        """
        标准搜索与成员浏览共享条目范围及媒体类型过滤。
        """
        catalog = self.get_instance(server)
        return catalog.view.search_library(keyword, types, limit, library_id=library_id) if catalog else None

    def mediaserver_latest_images(self, server: Optional[str], count: Optional[int] = 10, remote: bool = True,
                                 username: Optional[str] = None, *,
                                 query: Optional[MediaServerQueryOptions] = None) -> Optional[list[str]]:
        """
        本地壁纸仅提供给已授权成员。登录页、匿名调用和全局后台缓存均不得使用本地封面。
        """
        del query, remote
        scope = current_library_scope()
        if not scope or not scope.member or username:
            return None
        catalog = self.get_instance(server)
        return catalog.view.wallpapers(count or 10) if catalog else None

    def scheduler_job(self) -> None:
        """
        复用宿主每十分钟的公共任务，配置首次保存或移除无需重启调度器。
        """
        request_local_scan()

    def mediaserver_refresh_items(self, items: list[RefreshMediaItem]) -> None:
        """
        接收刮削链或插件的标准刷新提示。仅重新枚举与已配置目录相交的路径。
        """
        request_local_refresh(item.target_path for item in items if item.target_path)

    def mediaserver_play_url(self, server: str, item_id: Union[str, int]) -> Optional[str]:
        """
        返回需要重新登录鉴权的站内链接，剧集先进入详情选择单集。
        """
        item = self.mediaserver_iteminfo(server, item_id)
        if not item:
            return None
        page = "local" if item.item_type in ("Series", "Season", "MusicAlbum") else "play"
        return f"/media-library/{page}?item={item.item_id}"

    def media_statistic(self, server: Optional[str] = None) -> Optional[list[Statistic]]:
        """
        返回作用域内的去重数量。
        """
        catalog = self.get_instance(server)
        return [catalog.statistic()] if catalog else None

    def media_exists(self, mediainfo: Union[MediaInfo, MusicInfo], itemid: Optional[str] = None,
                     server: Optional[str] = None, *, query: Optional[MediaServerQueryOptions] = None,
                     raise_on_query_failure: bool = False) -> Optional[ExistMediaInfo]:
        """
        按实际媒体身份重新查询。缓存编号可能已过期，严格分发时保留扫描失败异常。
        """
        del itemid, query, raise_on_query_failure
        catalog = self.get_instance(server)
        return catalog.exists(mediainfo) if catalog else None

    def mediaserver_user_library(self, user: TokenPayload, item_id: str | None = None,
                                 history: bool = True, page_reader: Any = None) -> LocalLibrary:
        """
        只接受宿主验证的账号；禁止跨请求保存成员视图、凭据或进度。
        """
        return LocalLibrary(user, item_id, history=history, page_reader=page_reader)
