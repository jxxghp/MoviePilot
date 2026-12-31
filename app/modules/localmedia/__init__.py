"""
MoviePilot 自有媒体库宿主模块。启动时不触碰挂载点，按请求建立独立视图。
"""

from collections.abc import Iterator
from typing import Any, Optional, Union

from app.application.localrefresh import request_local_refresh
from app.application.mediaserver import MediaServerBrowseName, current_library_scope, library_change_path
from app.domain.context import MediaInfo, MusicInfo
from app.modules import _ModuleBase
from app.modules.localmedia.library import LocalCatalog, LocalLibrary, _index
from app.schemas.dashboard import Statistic
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER as SERVER,
)
from app.schemas.mediaserver import (
    ExistMediaInfo,
    MediaServerBrowseIndexQuery,
    MediaServerBrowseItem,
    MediaServerBrowsePage,
    MediaServerFilterOptions,
    MediaServerItem,
    MediaServerItemDetail,
    MediaServerLibrary,
    MediaServerPlayItem,
    MediaServerProgressReportRequest,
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
        聚合搜索优先显示当前成员的内建库，未绑定身份时跳过。
        """
        return 0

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
        if not catalog and not (scope and scope.background and scope.catalog.clear_empty):
            return None
        return MediaServerConf(name=SERVER, type="local", enabled=bool(catalog))

    @staticmethod
    def _member_view(server: str | None, credentials: dict[str, Any], *, history: bool = True,
                     item_id: str | None = None, paged: bool = False, overview: bool = False,
                     resume_limit: int = 0) -> LocalLibrary | None:
        """
        仅使用本次宿主请求中的成员身份，拒绝以远端账号参数替代本机授权。

        :param server: 指定服务名，聚合搜索时可以为空
        :param credentials: 标准模块调用携带的可选账号参数
        :param history: 需要观看状态时才读取成员历史
        :param item_id: 仅加载该作品及必要的下级条目
        :param resume_limit: 正数时按最新断点装入指定数量的可播放条目
        :param paged: 列表分页时允许从持久化索引读取本页
        :param overview: 仅使用分库统计，分级与合并库仍按成员重新计算
        :return: 本次请求的成员视图，未建立成员作用域时不提供
        """
        scope = current_library_scope()
        if not scope or not scope.member or not scope.member.sub or server not in (None, SERVER):
            return None
        if any(credentials.get(key) for key in ("username", "user_token", "remote_user_id")):
            return None
        return LocalLibrary(scope.member, item_id, history=history, overview=overview, resume_limit=resume_limit,
                            deferred=paged, page_reader=scope.page_reader if paged else None)

    def mediaserver_browse_items(self, server: str, *, start_index: int = 0, limit: int = 30,
                                 **options: Any) -> MediaServerBrowsePage | None:
        """
        按授权和分级进行分页，优先使用已发布的持久化索引。

        :param server: 目标服务器名称
        :param start_index: 首个结果位置
        :param limit: 本页条数上限
        :param options: 标准的筛选、排序和账号参数
        :return: 当前成员的可见条目页
        """
        view = self._member_view(server, options, paged=True)
        # 本次视图在返回分页响应后即释放，不再用于定位分集的播放版本。
        return view.browse_items(start_index=start_index, limit=limit, _cards_only=True, **options) if view else None

    def mediaserver_browse_names(self, server: str, query: MediaServerBrowseIndexQuery,
                                 **options: Any) -> list[list[MediaServerBrowseName]] | None:
        """
        从与列表相同的成员视图按名称生成跳转位置，避免复用撤权前的索引。

        :param server: 目标服务器名称
        :param query: 媒体库及筛选条件
        :param options: 可选远端账号参数
        :return: 带原列表位置的首字母候选，旧索引回退为有序的全部名称
        """
        view = self._member_view(server, options, paged=True)
        return [view.browse_index_names(query)] if view else None

    def mediaserver_filter_options(self, server: str, *, library_id: str | None = None,
                                   **options: Any) -> MediaServerFilterOptions | None:
        """
        仅从授权作品收集年份和分类。

        :param server: 目标服务器名称
        :param library_id: 限定的分库
        :param options: 可选远端账号参数
        :return: 与当前目录可见范围一致的筛选项
        """
        view = self._member_view(server, options, history=False, overview=True)
        return view.filters(library_id) if view else None

    def mediaserver_item_detail(self, server: str, item_id: str, **options: Any) -> MediaServerItemDetail | None:
        """
        单条详情按版本复核授权，探测时只接触已获准的来源。

        :param server: 目标服务器名称
        :param item_id: 请求的条目标识
        :param options: 可选远端账号参数
        :return: 合并可见版本后的详情
        """
        view = self._member_view(server, options, item_id=item_id)
        return view.detail(item_id) if view else None

    def mediaserver_seasons(self, server: str, item_id: str, **options: Any) -> list[MediaServerBrowseItem] | None:
        """
        从当前可见的分集汇总各季及其观看状态。

        :param server: 目标服务器名称
        :param item_id: 整剧编号
        :param options: 可选远端账号参数
        :return: 已授权的季卡片
        """
        view = self._member_view(server, options, item_id=item_id)
        return view.seasons(item_id=item_id) if view else None

    def mediaserver_season_episodes(self, server: str, item_id: str, *, season_id: str | None = None,
                                    season: int | None = None, **options: Any) -> list[MediaServerBrowseItem] | None:
        """
        按季标识或季号查询可见分集，兼容特别篇与合并库旧链接。

        :param server: 目标服务器名称
        :param item_id: 整剧编号
        :param season_id: 选中的季编号
        :param season: 可选季号
        :param options: 可选远端账号参数
        :return: 按季集号排序的分集
        """
        view = self._member_view(server, options, item_id=item_id)
        if not view:
            return None
        return list(view.season_episodes(item_id=item_id, season_id=season_id, season=season))

    def mediaserver_playing(self, server: str, count: int | None = 12, username: str | None = None,
                            **options: Any) -> list[MediaServerPlayItem] | None:
        """
        从成员有效断点生成继续观看列表。

        :param server: 目标服务器名称
        :param count: 最大返回数
        :param username: 外部账号名，内建库不接受
        :param options: 查询投影与可选凭据
        :return: 当前成员可见的最近断点
        """
        limit = max(1, min(count or 12, 100))
        view = self._member_view(server, dict(options, username=username), resume_limit=limit)
        return view.playing(count=limit) if view else None

    def mediaserver_set_played(self, server: str, item_id: str, *, played: bool, user_token: str | None,
                               **options: Any) -> bool | None:
        """
        只为当前登录成员更新单条或整季已看记录。

        :param server: 目标服务器名称
        :param item_id: 电影、整剧、季或集编号
        :param played: 新的已看状态
        :param user_token: 外部账号令牌，内建库不接受
        :param options: 可选远端账号参数
        :return: 成功保存后确认，非成员请求不写入
        """
        view = self._member_view(server, dict(options, user_token=user_token), history=False, item_id=item_id)
        if view is None:
            return None
        if not view.history.username:
            return False
        view.mark_played(item_id, played)
        return True

    def mediaserver_report_progress(self, server: str, item_id: str, position_ms: int,
                                    **options: Any) -> dict[str, Any] | None:
        """
        复核条目、版本、播放会话与事件序号。仅接受的事件向宿主返回通知依据。

        :param server: 目标服务器名称
        :param item_id: 可播放的条目编号
        :param position_ms: 播放位置，单位为毫秒
        :param options: 会话、状态、序号等标准上报字段
        :return: 进度回执及本次已核实的事件数据，非成员请求不写入
        """
        view = self._member_view(server, options, item_id=item_id)
        if view is None:
            return None
        if not view.history.username or options.get("allow_userdata_write") is False:
            return {"reported": False, "mode": "userdata", "userdata_written": False}
        payload = MediaServerProgressReportRequest.model_validate({
            **{key: value for key, value in options.items() if key in MediaServerProgressReportRequest.model_fields},
            "server": server, "item_id": item_id, "position_ms": position_ms,
        })
        accepted = view.report(payload)
        result: dict[str, Any] = {"reported": accepted, "mode": "userdata", "userdata_written": accepted}
        if accepted and payload.state != "playing":
            result["playback_event"] = (view.require(item_id), payload)
        return result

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
        if view := self._member_view(server, {}, history=False, overview=True):
            return view.libraries()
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
                           remote_user_id: Optional[str] = None, offset: int = 0) -> Optional[list[MediaServerPlayItem]]:
        """
        按显式作用域返回最新条目，不接受远程账号或插件提供的用户名代替授权。
        """
        del query
        if username or user_token or remote_user_id:
            return None
        if view := self._member_view(server, {}, paged=True):
            return view.home(count or 20, offset=max(0, offset))
        catalog = self.get_instance(server)
        return catalog.view.home(count or 20, offset=max(0, offset)) if catalog else None

    def mediaserver_search(self, keyword: str, types: list[str], limit: int, server: Optional[str] = None,
                           library_id: Optional[str] = None) -> Optional[list[MediaServerPlayItem]]:
        """
        标准搜索与成员浏览共享条目范围及媒体类型过滤。
        """
        if view := self._member_view(server, {}, paged=True):
            return view.search_library(keyword, types, limit, library_id=library_id)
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
        view = self._member_view(server, {}, history=False, paged=True)
        return view.wallpapers(count or 10) if view else None

    def mediaserver_refresh_items(self, items: list[RefreshMediaItem]) -> None:
        """
        接收刮削链或插件的标准刷新提示。仅重新枚举与已配置目录相交的路径。
        """
        request_local_refresh(library_change_path(item.target_storage, item.target_path)
                              for item in items if item.target_path)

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
        del itemid, query
        catalog = self.get_instance(server)
        return catalog.exists(mediainfo, strict=raise_on_query_failure) if catalog else None

    @staticmethod
    def mediaserver_member_source(user: TokenPayload, server: str | None = None, *,
                                  legacy_item: str | None = None, children: bool = False,
                                  ) -> tuple[bool, LocalLibrary | None]:
        """
        统一判断请求是否由内建媒体库处理。明确指定时即使库已关闭，也不能回退到外部同名服务。
        旧链接未指定服务时只按当前成员可见的编号与历史别名匹配。

        :param user: 已核验的本机成员
        :param server: 客户端明确指定的服务名
        :param legacy_item: 未携带服务名的旧链接中的条目编号
        :param children: 保留历史选集调用参数；目标视图已包含子项
        :return: 是否归本模块处理及可供当前请求复用的视图
        """
        del children
        if server:
            return server == SERVER, None
        if not legacy_item or not getattr(user, "sub", None):
            return False, None
        view = LocalLibrary(user, legacy_item, history=False)
        if view.aliases.get(legacy_item, legacy_item) in view.items:
            return True, view
        return False, None

    def mediaserver_user_library(self, user: TokenPayload, item_id: str | None = None,
                                 history: bool = True, page_reader: Any = None,
                                 candidate_reader: Any = None) -> LocalLibrary:
        """
        只接受宿主验证的账号；禁止跨请求保存成员视图、凭据或进度。
        """
        return LocalLibrary(user, item_id, history=history, page_reader=page_reader, candidate_reader=candidate_reader)
