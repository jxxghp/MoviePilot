"""
飞牛影视客户端，协调登录、媒体库权限、刷新、播放链接与图片授权。
"""

import re
import time
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple, Union

import app.modules.trimemedia.api as fnapi
from app.application.mediaserver import MediaServerIdentityHelper
from app.foundation.url import UrlUtils
from app.runtime.log import logger
from app.schemas.dashboard import Statistic as _SchemaStatistic
from app.schemas.mediaserver import (
    MediaServerBrowseItem as _SchemaMediaServerBrowseItem,
)
from app.schemas.mediaserver import (
    MediaServerBrowsePage as _SchemaMediaServerBrowsePage,
)
from app.schemas.mediaserver import (
    MediaServerFilterOptions as _SchemaMediaServerFilterOptions,
)
from app.schemas.mediaserver import MediaServerItem as _SchemaMediaServerItem
from app.schemas.mediaserver import (
    MediaServerItemDetail as _SchemaMediaServerItemDetail,
)
from app.schemas.mediaserver import MediaServerItemUserState as _SchemaMediaServerItemUserState
from app.schemas.mediaserver import MediaServerLibrary as _SchemaMediaServerLibrary
from app.schemas.mediaserver import MediaServerPlayItem as _SchemaMediaServerPlayItem
from app.schemas.mediaserver import RefreshMediaItem as _SchemaRefreshMediaItem
from app.schemas.mediaserver import WebhookEventInfo as _SchemaWebhookEventInfo
from app.schemas.types import MediaSource, MediaType

# 让飞牛 API 有短暂恢复时间，同时限制一次查询额外等待。
_TV_EXISTENCE_QUERY_RETRY_DELAY_SECONDS = 0.5


def _valid_stream_guid(value: object) -> bool:
    """
    只接受单个安全路径段，阻止条目或文件标识改变上游请求地址。

    :param value: 外部提供的条目或文件标识
    :return: 是否可作为飞牛路径段
    """
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", value) is not None


def _select_stream_file(files: object, requested: Optional[str]) -> Optional[str]:
    """
    优先选择明确可播放的文件，旧版飞牛未返回可播标记时保留首个有效候选。

    :param files: 飞牛流列表中的文件集合
    :param requested: 指定的版本标识
    :return: 可播放的文件标识，版本缺失或明确禁止时返回空
    """
    if not isinstance(files, list):
        return None
    fallback = None
    for entry in files:
        if not isinstance(entry, dict):
            continue
        value = entry.get("guid")
        guid = str(value) if type(value) is int and value > 0 else value
        if not _valid_stream_guid(guid) or (requested is not None and guid != requested):
            continue
        if entry.get("can_play") in (True, "1"):
            return guid
        if "can_play" not in entry and fallback is None:
            fallback = guid
    return fallback


class TrimeMedia:
    """
    飞牛影视媒体服务器客户端。
    """

    _username: Optional[str] = None
    _password: Optional[str] = None
    _access_code: Optional[str] = None

    _userinfo: Optional[fnapi.User] = None
    _host: Optional[str] = None
    _playhost: Optional[str] = None

    _libraries: dict[str, fnapi.MediaDb] = {}
    _sync_libraries: List[str] = []

    _api: Optional[fnapi.Api] = None
    _version: Optional[fnapi.Version] = None

    def __init__(
        self,
        host: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        access_code: Optional[str] = None,
        play_host: Optional[str] = None,
        sync_libraries: Optional[list[str]] = None,
        **kwargs: object,
    ) -> None:
        """
        保存飞牛服务配置并登录，同时探测可用的外网播放地址。

        地址、用户名或密码缺失时不连接；连接失败时保留配置供后续重连。

        :param host: 飞牛服务地址；探测时优先补齐 /v 路径
        :param username: 登录用户名
        :param password: 登录密码
        :param access_code: 可选设备访问码，启用后用于登录和图片请求
        :param play_host: 可选外网播放地址，探测失败时保留规整后的配置值
        :param sync_libraries: 同步媒体库标识，空列表或包含 all 表示不限制
        :param kwargs: 通用服务配置的额外参数，当前不读取
        """
        if not host or not username or not password:
            logger.error("飞牛影视配置不完整！！")
            return
        self._username = username
        self._password = password
        self._access_code = access_code
        self._host = host
        self._sync_libraries = sync_libraries or []

        if not self.reconnect():
            logger.error(f"请检查服务端地址 {host}")
            return
        if result := self.__create_api(play_host, access_code):
            self._playhost = result.api.host
            result.api.close()
        elif play_host:
            logger.warning(f"请检查外网播放地址 {play_host}")
            self._playhost = UrlUtils.standardize_base_url(play_host).rstrip("/")

    @property
    def api(self) -> Optional[fnapi.Api]:
        """
        获得飞牛API。
        """
        return self._api

    @property
    def version(self) -> Optional[fnapi.Version]:
        """
        获得飞牛API的版本。
        """
        return self._version

    class _ApiCreateResult:
        """
        已经验证可访问的飞牛 API 与对应版本信息。

        :ivar api: 通过访问码及版本探测的客户端，接管方负责关闭
        :ivar version: 客户端版本接口返回的前后端版本
        """
        api: fnapi.Api
        version: fnapi.Version

    @staticmethod
    def __create_api(
        host: Optional[str], access_code: Optional[str] = None
    ) -> Optional["TrimeMedia._ApiCreateResult"]:
        """
        创建一个飞牛API。

        :param host: 服务端地址
        :param access_code: 访问码，未开启时为空
        :return: 如果地址无效、不可访问则返回None
        """

        if not host:
            return None
        api_key = "16CCEB3D-AB42-077D-36A1-F355324E4237"
        host = UrlUtils.standardize_base_url(host).rstrip("/")

        if not host.endswith("/v"):
            # 尝试补上结尾的/v 测试能否正常访问
            res = TrimeMedia._ApiCreateResult()
            res.api = fnapi.Api(host + "/v", api_key, access_code)
            # 开启访问码后，需先校验才能访问各应用接口
            if res.api.verify_access_code() and (fnver := res.api.sys_version()):
                res.version = fnver
                return res
            res.api.close()
        # 测试用户配置的地址
        res = TrimeMedia._ApiCreateResult()
        res.api = fnapi.Api(host, api_key, access_code)
        if res.api.verify_access_code() and (fnver := res.api.sys_version()):
            res.version = fnver
            return res
        res.api.close()
        return None

    def close(self) -> None:
        """
        登出当前用户并关闭飞牛 API 会话。
        """
        self.disconnect()

    def is_configured(self) -> bool:
        """
        检查是否同时配置服务地址、用户名和密码。

        :return: 三项配置均非空时返回 True，不代表服务当前可达
        """
        return bool(self._host and self._username and self._password)

    def is_authenticated(self) -> bool:
        """
        检查当前实例是否具有完整登录上下文。

        :return: 配置完整且 API、令牌和用户信息均存在时返回 True，不发起远程验证
        """
        return (
            self.is_configured()
            and self._api is not None
            and self._api.token is not None
            and self._userinfo is not None
        )

    def is_inactive(self) -> bool:
        """
        通过用户信息查询验证当前会话，并更新用户缓存。

        :return: 尚未认证或当前用户信息查询失败时返回 True
        """
        if not self.is_authenticated():
            return True
        assert self._api is not None
        self._userinfo = self._api.user_info()
        return self._userinfo is None

    def reconnect(self) -> bool:
        """
        关闭旧连接，重新探测版本、验证访问码并登录。

        成功后刷新媒体库缓存；目录查询失败不会撤销已经建立的认证状态。

        :return: 登录并获取用户信息后返回 True；配置缺失、探测或认证失败时返回 False
        """
        if not self.is_configured():
            return False
        self.disconnect()
        if result := self.__create_api(self._host, self._access_code):
            self._api = result.api
            self._version = result.version
            # 版本号:0.8.53, 服务版本:0.8.23
            # 版本号:0.8.56, 服务版本:0.8.23 接口/memory/user/list改为/manager/user/list
            logger.debug(
                f"版本号:{result.version.frontend}, 服务版本:{result.version.backend}"
            )
        else:
            return False
        if self._username is None or self._password is None:
            return False
        if self._api.login(self._username, self._password) is None:
            return False
        self._userinfo = self._api.user_info()
        if self._userinfo is None:
            return False
        logger.debug(f"{self._username} 成功登录飞牛影视")
        # 刷新媒体库列表
        self.get_librarys()
        return True

    def disconnect(self) -> None:
        """
        退出当前账号、关闭 HTTP 会话并清空客户端及用户状态。
        """
        if self._api:
            self._api.logout()
            self._api.close()
            self._api = None
            self._userinfo = None
            logger.debug(f"{self._username} 已断开飞牛影视")

    def get_librarys(
        self, hidden: Optional[bool] = False
    ) -> Optional[List[_SchemaMediaServerLibrary]]:
        """
        按用户权限读取媒体库，管理员接口同时提供实际目录。

        每次成功查询都会替换实例的媒体库缓存，后续路径匹配使用该缓存。

        :param hidden: 是否隐藏同步范围外的媒体库
        :return: 统一媒体库列表；未认证或查询失败时返回 None，其他分类库始终不返回
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        assert self._userinfo is not None
        if self._userinfo.is_admin == 1:
            mdb_list = self._api.mdb_list()
        else:
            mdb_list = self._api.mediadb_list()
        if mdb_list is None:
            return None
        self._libraries = {lib.guid: lib for lib in mdb_list}
        libraries = []
        for library in self._libraries.values():
            if hidden and self.__is_library_blocked(library.guid):
                continue
            if library.category == fnapi.Category.MOVIE:
                library_type = MediaType.MOVIE.value
            elif library.category == fnapi.Category.TV:
                library_type = MediaType.TV.value
            elif getattr(library.category, "value", "").lower() in ("music", "audio"):
                library_type = MediaType.MUSIC.value
            elif library.category == fnapi.Category.OTHERS:
                # 忽略这个库
                continue
            else:
                library_type = MediaType.UNKNOWN.value
            libraries.append(
                _SchemaMediaServerLibrary(
                    server="trimemedia",
                    id=library.guid,
                    name=library.name,
                    type=library_type,
                    path=library.dir_list,
                    item_count=self.get_items_count(library.guid),
                    image_list=[
                        f"{self._api.host}{img_path}?w=256"
                        for img_path in library.posters or []
                    ],
                    link=f"{self._playhost or self._api.host}/library/{library.guid}",
                    server_type="trimemedia",
                    use_cookies=True,
                )
            )
        return libraries

    def get_user_count(self) -> int:
        """
        查询管理员账号可见的用户数量。

        :return: 用户总数；未认证、非管理员或查询失败时返回 0
        """
        if not self.is_authenticated():
            return 0
        assert self._api is not None
        if not self._userinfo or self._userinfo.is_admin != 1:
            return 0
        return len(self._api.user_list() or [])

    def get_medias_count(self) -> _SchemaStatistic:
        """
        查询电影、电视剧及可用的音乐统计。

        :return: 统一统计对象；未认证或请求失败时返回空统计
        """
        if not self.is_authenticated():
            return _SchemaStatistic()
        assert self._api is not None
        if (info := self._api.mediadb_sum()) is None:
            return _SchemaStatistic()
        return _SchemaStatistic(
            movie_count=info.movie,
            tv_count=info.tv,
            music_count=getattr(info, "music", 0) or getattr(info, "audio", 0) or 0,
        )

    def authenticate(self, username: str, password: str) -> Optional[str]:
        """
        使用独立临时 API 验证用户名和密码。

        验证结束后会登出并关闭临时会话；返回令牌仅用于认证结果，不保证之后仍可访问服务。
        新会话沿用实例访问码，先校验访问权限，再验证待登录用户。

        :param username: 待验证的用户名
        :param password: 待验证的原始密码
        :return: 成功时返回认证令牌，输入不完整或认证失败时返回 None
        """
        if not username or not password:
            return None
        if not self.is_configured():
            return None
        if result := self.__create_api(self._host, self._access_code):
            try:
                return result.api.login(username, password)
            finally:
                result.api.logout()
                result.api.close()
        return None

    def get_movies(
        self, title: str, year: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
    ) -> Optional[List[_SchemaMediaServerItem]]:
        """
        搜索电影并核对名称、年份和来源身份。

        :param title: 需匹配标题或原始标题的电影名称
        :param year: 可选年份，与发行日期前四位比较
        :param media_source: 用于排除身份冲突的来源
        :param media_id: 对应来源内的媒体标识
        :return: 统一电影条目列表；未认证时返回 None，无匹配或搜索失败时返回空列表
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        movies = []
        items = self._api.search_list(keywords=title) or []
        for item in items:
            if item.type != fnapi.Type.MOVIE:
                continue
            item_source, item_media_id = MediaServerIdentityHelper.from_provider_ids(
                {"tmdb_id": item.tmdb_id, "imdb_id": item.imdb_id}
            )
            if (
                MediaServerIdentityHelper.are_compatible(
                    item_source, item_media_id, media_source, media_id
                )
                and title in [item.title, item.original_title]
                and (not year or (item.release_date and item.release_date[:4] == year))
            ):
                movies.append(self.__build_media_server_item(item))
        return movies

    def __get_series_id_by_name(
        self, name: Optional[str], year: Optional[str]
    ) -> Tuple[bool, Optional[str]]:
        """
        从搜索候选中按剧名与首播年份查找电视剧。

        :param name: 目标剧名
        :param year: 可选年份，空值时不限年份
        :return: 搜索是否成功及首个匹配剧集的 guid；成功但无匹配时 guid 为 None
        """
        assert self._api is not None
        items = self._api.search_list(keywords=name)
        if items is None:
            return False, None
        for item in items:
            if item.type != fnapi.Type.TV:
                continue
            # 搜索接口可能不返回 original_title，也不能直接限定分类或年份。
            if name in [item.title, item.original_title]:
                if not year or (item.air_date and item.air_date[:4] == year):
                    return True, item.guid
        return True, None

    def __get_season_episodes(
        self, item_id: str, season: Optional[int]
    ) -> Tuple[Optional[Dict[int, list[int]]], bool]:
        """
        查询电视剧各季分集并保留上游请求失败状态。

        :param item_id: 飞牛电视剧条目标识
        :param season: 目标季号；None 表示查询全部季
        :return: 季集映射与目标季是否存在；请求失败时映射为 None
        """
        assert self._api is not None
        seasons = self._api.season_list(item_id)
        if seasons is None:
            return None, False
        if not seasons:
            return {}, season is None

        season_found = season is None
        if season is not None:
            for item in seasons:
                if item.season_number == season:
                    seasons = [item]
                    season_found = True
                    break
            else:
                return {}, False

        season_episodes: Dict[int, list[int]] = {}
        for item in seasons:
            episodes = self._api.episode_list(item.guid)
            if episodes is None:
                return None, False
            for episode in episodes:
                if episode.season_number is None or episode.episode_number is None:
                    continue
                season_episodes.setdefault(episode.season_number, []).append(episode.episode_number)
        return season_episodes, season_found

    def get_tv_episodes(
        self,
        item_id: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
    ) -> Tuple[Optional[str], Optional[Dict[int, list[int]]]]:
        """
        查询电视剧已入库的季集编号，遇到临时请求失败时重试一次。

        缓存标识失效时按标题重新搜索。请求失败与确认未入库分别返回两项 None 和空集映射，
        首次请求失败会等待 0.5 秒重试；仍失败时保留两项 None，以免订阅把未知集数当作整季缺失。

        :param item_id: 优先使用的缓存电视剧 guid
        :param title: 缺少标识或缓存失效时回退搜索的剧名
        :param year: 搜索时限定的首播年份，空值不限制
        :param media_source: 用于排除身份冲突的来源
        :param media_id: 对应来源内的标识
        :param season: 目标季号，None 表示全部季
        :return: 电视剧 guid 与“季号到集号列表”映射；确认未收录、身份冲突或没有分集时返回空映射，
            连续请求失败时返回两项 None
        """
        if not self.is_authenticated():
            return None, None
        result = self.__get_tv_episodes_once(
            item_id=item_id,
            title=title,
            year=year,
            media_source=media_source,
            media_id=media_id,
            season=season,
        )
        if result != (None, None):
            return result
        logger.warning(
            f"{title or item_id or '未知剧集'} 查询飞牛影视失败，"
            f"{_TV_EXISTENCE_QUERY_RETRY_DELAY_SECONDS}秒后重试"
        )
        time.sleep(_TV_EXISTENCE_QUERY_RETRY_DELAY_SECONDS)
        return self.__get_tv_episodes_once(
            item_id=item_id,
            title=title,
            year=year,
            media_source=media_source,
            media_id=media_id,
            season=season,
        )

    def __get_tv_episodes_once(
        self,
        item_id: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
    ) -> Tuple[Optional[str], Optional[Dict[int, list[int]]]]:
        """
        执行一次电视剧季集查询并区分失败与确认未找到。

        :param item_id: 优先使用的缓存电视剧 guid
        :param title: 缺少标识或缓存失效时使用的剧名
        :param year: 可选首播年份
        :param media_source: 用于排除身份冲突的媒体来源
        :param media_id: 对应来源内的媒体标识
        :param season: 指定查询季号；None 表示查询全部季
        :return: 查询结果；上游请求失败时为两项 None，确认未收录时为空集映射
        """
        if not self.is_authenticated():
            return None, None
        assert self._api is not None

        cached_item_id = item_id
        if not item_id:
            search_succeeded, item_id = self.__get_series_id_by_name(title, year)
            if not search_succeeded:
                return None, None
            if item_id is None:
                return None, {}

        item_info = self.get_iteminfo(item_id)
        if not item_info and cached_item_id and title:
            # 媒体删除后重新入库会导致缓存ID失效，回退到标题搜索避免误判整部剧缺失。
            logger.warning(f"飞牛影视缓存的电视剧媒体ID {cached_item_id} 已失效，尝试按标题重新搜索：{title}")
            search_succeeded, item_id = self.__get_series_id_by_name(title, year)
            if not search_succeeded:
                return None, None
            if item_id is None:
                return None, {}
            item_info = self.get_iteminfo(item_id)
        if not item_info:
            return None, None

        if not MediaServerIdentityHelper.is_compatible(item_info, media_source, media_id):
            return None, {}

        season_episodes, season_found = self.__get_season_episodes(item_id, season)
        if season_episodes is None:
            return None, None
        if not season_found:
            return None, {}
        return item_id, season_episodes

    def refresh_root_library(self) -> Optional[bool]:
        """
        以管理员身份请求扫描全部媒体库。

        扫描前先查询运行任务，兼容服务端可能错误报告重复任务的行为。

        :return: 扫描请求是否成功；未认证返回 None，非管理员返回 False，不等待扫描结束
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        if not self._userinfo or self._userinfo.is_admin != 1:
            logger.error("飞牛仅支持管理员账号刷新媒体库")
            return False

        # 扫描前先查询任务状态，避免服务端误报 -14（重复任务）。
        self._api.task_running()
        logger.info("刷新所有媒体库")
        return self._api.mdb_scanall()

    def refresh_library_by_items(
        self, items: List[_SchemaRefreshMediaItem]
    ) -> Optional[bool]:
        """
        按整理目标路径定位媒体库，并以管理员身份请求刷新。

        路径无法定位或单库刷新失败时回退全库刷新；重复媒体库只请求一次。

        :param items: 包含 target_path 的媒体刷新请求列表
        :return: 扫描请求结果；未认证返回 None，非管理员返回 False
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        if not self._userinfo or self._userinfo.is_admin != 1:
            logger.error("飞牛仅支持管理员账号刷新媒体库")
            return False

        libraries = set()
        for item in items:
            lib = self.__match_library_by_path(item.target_path)
            if lib is None:
                # 如果有匹配失败的,刷新整个库
                return self.refresh_root_library()
            # 媒体库去重
            libraries.add(lib.guid)

        # 扫描前先查询任务状态，避免服务端误报 -14（重复任务）。
        self._api.task_running()
        for lib_guid in libraries:
            # 逐个刷新
            lib = self._libraries[lib_guid]
            logger.info(f"刷新媒体库：{lib.name}")
            if not self._api.mdb_scan(lib):
                # 如果失败，刷新整个库
                return self.refresh_root_library()
        return True

    def __match_library_by_path(self, path: Optional[Path]) -> Optional[fnapi.MediaDb]:
        """
        按缓存的实际目录查找第一个包含目标路径的媒体库。

        解析路径后按目录层级比较；普通用户接口不提供目录时无法定位，只能由调用方回退全库刷新。

        :param path: 待刷新的目标路径
        :return: 匹配的媒体库对象；路径为空或无目录匹配时返回 None
        """
        def is_subpath(_path: Path, _parent: Path) -> bool:
            """
            判断_path是否是_parent的子目录下。
            """
            _path = _path.resolve()
            _parent = _parent.resolve()
            return _path.parts[: len(_parent.parts)] == _parent.parts

        if path is None:
            return None
        for lib in self._libraries.values():
            for d in lib.dir_list or []:
                if is_subpath(path, Path(d)):
                    return lib
        return None

    def get_webhook_message(self, body: object) -> Optional[_SchemaWebhookEventInfo]:
        """
        保留统一 Webhook 入口，飞牛当前不实现事件解析。

        :param body: 兼容接口的请求体，当前不读取
        :return: 始终返回 None
        """
        return None

    def get_iteminfo(self, itemid: str) -> Optional[_SchemaMediaServerItem]:
        """
        查询单个条目并转换为统一媒体详情。

        :param itemid: 飞牛条目 guid
        :return: 统一条目模型；未认证或查询失败时返回 None
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        if item := self._api.item(guid=itemid):
            return self.__build_media_server_item(item)
        return None

    def _resolve_fn_image(self, path: Optional[str]) -> Optional[str]:
        """将飞牛相对图片路径拼接为可代理的完整 URL。"""
        if not path or not self._api:
            return None
        if str(path).startswith(("http://", "https://")):
            return str(path)
        return f"{self._api.host.rstrip('/')}/{str(path).lstrip('/')}"

    def _build_browse_item(self, item: fnapi.Item) -> Optional[_SchemaMediaServerBrowseItem]:
        """
        将飞牛条目转换为统一浏览卡片模型。

        :param item: 飞牛媒体条目
        :return: 标识及标题完整时返回浏览卡片
        """
        if not item or not item.guid or not item.title:
            return None
        item_type = "Series" if item.type == fnapi.Type.TV else (item.type.value if item.type else "Movie")
        is_tv = item.type in {fnapi.Type.TV, fnapi.Type.SEASON, fnapi.Type.EPISODE}
        date_str = item.air_date if item.type == fnapi.Type.TV else item.release_date
        year = date_str[:4] if date_str else None
        duration_ms = int(item.duration * 1000) if item.duration and item.duration > 0 else None
        resume_ms = int(item.ts * 1000) if item.ts and item.ts > 0 else None
        percentage = round(min(100.0, item.ts / item.duration * 100.0), 1) if item.duration and item.ts else None
        rating: Optional[float] = None
        if item.vote_average:
            try:
                rating = round(float(item.vote_average), 1)
            except (TypeError, ValueError):
                rating = None
        subtitle = (
            f"S{int(item.season_number):02d}E{int(item.episode_number):02d}"
            if item.type == fnapi.Type.EPISODE and item.season_number is not None and item.episode_number is not None
            else year
        )
        poster = self._resolve_fn_image(item.poster or item.posters)
        backdrop = self._resolve_fn_image(item.backdrops)
        return _SchemaMediaServerBrowseItem(
            item_id=item.guid,
            server_type="trimemedia",
            item_type=item_type,
            media_type=MediaType.TV.value if is_tv else MediaType.MOVIE.value,
            title=item.title,
            original_title=item.original_title,
            subtitle=subtitle,
            overview=item.overview,
            year=year,
            premiere_date=date_str,
            rating=rating,
            duration_ms=duration_ms,
            poster=poster,
            backdrop=backdrop,
            thumb=backdrop or poster,
            series_name=item.tv_title,
            season_number=item.season_number,
            episode_number=item.episode_number,
            played=bool(item.watched == 1) if item.watched is not None else None,
            played_percentage=percentage,
            resume_position_ms=resume_ms,
            use_cookies=True,
        )

    def _browse_page(
        self, target: str, keyword: str, start: int, limit: int
    ) -> Optional[tuple[list[fnapi.Item], int]]:
        """
        将原始偏移映射为飞牛页号。偏移未对齐时最多再取一页补齐本次窗口。

        :param target: 媒体库或父目录标识，空值表示全部媒体库
        :param keyword: 已去除首尾空格的关键词
        :param start: 原始列表的零基偏移
        :param limit: 页大小
        :return: 过滤前页面和可见总数下界，请求失败时返回空
        """
        assert self._api is not None
        api = self._api
        if keyword:
            results = api.search_list(keywords=keyword)
            return (results[start:start + limit], len(results)) if results is not None else None
        page, skip = divmod(start, limit)
        def fetch(page_number: int) -> Optional[list[fnapi.Item]]:
            """按页号取一页原始条目，全部媒体库时保持相同的类型筛选。"""
            if target:
                return api.item_list(guid=target, page=page_number, page_size=limit)
            # 未指定媒体库与父节点时省略祖先条件，返回全部媒体库下的电影与剧集。
            return api.item_list(
                types=[fnapi.Type.MOVIE, fnapi.Type.TV], page=page_number, page_size=limit
            )

        current = fetch(page + 1)
        if current is None:
            return None
        total = page * limit + len(current)
        if len(current) < limit:
            return current[skip:], total
        if not skip:
            return current, total + 1
        following = fetch(page + 2)
        if following is None:
            return None
        return current[skip:] + following[:skip], total + len(following) + int(len(following) == limit)

    def __browse_nested_parent(
        self,
        parent_id: str,
        *,
        item_type: Optional[str],
        start_index: int,
        limit: int,
    ) -> Optional[_SchemaMediaServerBrowsePage]:
        """
        按剧集或季父节点浏览子条目。

        飞牛的 item/list 接口不接受剧集与季标识，改用 season/list 与
        episode/list 接口后本地分页。

        :param parent_id: 剧集或季条目标识
        :param item_type: 逗号分隔的类型过滤条件
        :param start_index: 零基分页偏移
        :param limit: 单页数量上限
        :return: 分页浏览结果；父节点不是剧集或季时返回 None
        """
        rows = self.get_seasons(parent_id)
        if not rows:
            rows = self.get_season_episodes("", season_id=parent_id)
        if not rows:
            return None
        wanted = {part.strip().casefold() for part in (item_type or "").split(",") if part.strip()}
        if wanted:
            rows = [
                row for row in rows
                if not wanted.isdisjoint((row.item_type.casefold(), (row.media_type or "").casefold()))
            ]
        page = rows[start_index:start_index + limit]
        total = len(rows)
        next_index = start_index + len(page)
        return _SchemaMediaServerBrowsePage(
            items=page,
            total_count=total,
            start_index=start_index,
            limit=limit,
            has_more=next_index < total,
            next_start_index=next_index if next_index < total else None,
        )

    def browse_items(
        self,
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
    ) -> Optional[_SchemaMediaServerBrowsePage]:
        """
        按上游原始偏移分页，混合库允许逗号分隔的多种条目或媒体类型。

        :param library_id: 媒体库标识
        :param parent_id: 指定的父目录，优先于媒体库
        :param item_type: 逗号分隔的类型过滤条件
        :param genre: 类型标签，飞牛暂不支持
        :param year: 年份过滤条件
        :param played_filter: 播放状态，飞牛暂不支持
        :param sort_by: 排序列，沿用飞牛默认设置
        :param sort_order: 排序方向，沿用飞牛默认设置
        :param keyword: 可选的搜索关键词
        :param start_index: 过滤前列表偏移
        :param limit: 每页原始条目数
        :param username: 宿主账号标识
        :return: 浏览卡片和未过滤的下一页偏移，查询失败时返回空
        """
        _ = genre, played_filter, sort_by, sort_order, username
        if not self.is_authenticated() or not self._api:
            return None
        safe_start = max(0, int(start_index))
        safe_limit = max(1, min(int(limit), 100))
        if parent_id:
            nested = self.__browse_nested_parent(
                str(parent_id),
                item_type=item_type,
                start_index=safe_start,
                limit=safe_limit,
            )
            if nested is not None:
                return nested
        page = self._browse_page(parent_id or library_id or "", (keyword or "").strip(), safe_start, safe_limit)
        if page is None:
            return None
        raw_items, total = page
        wanted = {part.strip().casefold() for part in (item_type or "").split(",") if part.strip()}
        items: list[_SchemaMediaServerBrowseItem] = []
        for raw in raw_items:
            built = self._build_browse_item(raw)
            if not built:
                continue
            if wanted and wanted.isdisjoint((built.item_type.casefold(), (built.media_type or "").casefold())):
                continue
            if year and built.year and str(built.year) != str(year):
                continue
            items.append(built)
        next_index = safe_start + len(raw_items)
        return _SchemaMediaServerBrowsePage(
            items=items,
            total_count=total,
            start_index=safe_start,
            limit=safe_limit,
            has_more=next_index < total,
            next_start_index=next_index if next_index < total else None,
        )

    def get_filter_options(
        self, library_id: Optional[str] = None, username: Optional[str] = None
    ) -> _SchemaMediaServerFilterOptions:
        """返回飞牛媒体库可用筛选与排序选项。"""
        _ = library_id, username
        return _SchemaMediaServerFilterOptions(
            genres=[],
            years=[],
            item_types=["Movie", "Series"],
            sort_options=["date_created", "premiere_date", "rating", "name"],
        )

    def get_item_detail(
        self, item_id: str, username: Optional[str] = None
    ) -> Optional[_SchemaMediaServerItemDetail]:
        """获取飞牛单个条目完整详情。"""
        _ = username
        if not self.is_authenticated() or not self._api or not item_id:
            return None
        raw = self._api.item(guid=item_id)
        if not raw:
            return None
        base = self._build_browse_item(raw)
        if not base:
            return None
        media_source, media_id = MediaServerIdentityHelper.from_provider_ids({
            "tmdb_id": raw.tmdb_id,
            "imdb_id": raw.imdb_id,
            "douban_id": raw.douban_id,
        })
        host = (self._playhost or self._host or "").rstrip("/")
        return _SchemaMediaServerItemDetail(
            **base.model_dump(),
            media_source=media_source,
            media_id=media_id,
            tmdb_id=str(raw.tmdb_id) if raw.tmdb_id else None,
            imdb_id=raw.imdb_id,
            douban_id=str(raw.douban_id) if raw.douban_id else None,
            parent_id=raw.ancestor_guid or None,
            season_name=raw.parent_title if raw.type == fnapi.Type.EPISODE else None,
            play_url=self.__build_play_url(host, raw) if host else None,
            can_play=raw.type in {fnapi.Type.MOVIE, fnapi.Type.EPISODE, fnapi.Type.VIDEO},
        )

    def get_seasons(
        self, series_id: str, username: Optional[str] = None
    ) -> Optional[List[_SchemaMediaServerBrowseItem]]:
        """获取飞牛电视剧的全部季卡片。"""
        _ = username
        if not self.is_authenticated() or not self._api or not series_id:
            return None
        raw_seasons = self._api.season_list(series_id)
        if raw_seasons is None:
            return None
        seasons = [built for s in raw_seasons if (built := self._build_browse_item(s))]
        for season_item in seasons:
            season_item.series_id = series_id
            season_item.item_type = "Season"
        seasons.sort(key=lambda item: (item.season_number is None, item.season_number or 0))
        return seasons

    def get_season_episodes(
        self,
        series_id: str,
        *,
        season_id: Optional[str] = None,
        season: Optional[int] = None,
        username: Optional[str] = None,
    ) -> Optional[List[_SchemaMediaServerBrowseItem]]:
        """获取飞牛指定季的全部单集详情卡片。"""
        _ = username
        if not self.is_authenticated() or not self._api:
            return None
        target_season_id = season_id
        if not target_season_id and series_id and season is not None:
            for s in self._api.season_list(series_id) or []:
                if s.season_number == season and s.guid:
                    target_season_id = s.guid
                    break
        if not target_season_id:
            return []
        raw_eps = self._api.episode_list(target_season_id)
        if raw_eps is None:
            return None
        episodes = [built for ep in raw_eps if (built := self._build_browse_item(ep))]
        for ep in episodes:
            ep.series_id = series_id
            ep.season_id = target_season_id
            ep.item_type = "Episode"
        episodes.sort(key=lambda item: (item.season_number or 0, item.episode_number or 0))
        return episodes

    def search_library(
        self,
        keyword: str,
        types: list[str],
        limit: int,
        library_id: Optional[str] = None,
    ) -> List[_SchemaMediaServerPlayItem]:
        """通过飞牛搜索接口返回已入库电影和电视剧。"""
        _ = library_id
        if not keyword.strip() or not self.is_authenticated() or not self._api:
            return []
        want_movie = MediaType.MOVIE.value in types
        want_tv = MediaType.TV.value in types
        if not (want_movie or want_tv):
            return []
        results: List[_SchemaMediaServerPlayItem] = []
        for item in self._api.search_list(keywords=keyword.strip()) or []:
            if not item.guid or not item.title:
                continue
            if item.type == fnapi.Type.TV and want_tv:
                media_type = MediaType.TV.value
                year = item.air_date[:4] if item.air_date else None
            elif item.type == fnapi.Type.MOVIE and want_movie:
                media_type = MediaType.MOVIE.value
                year = item.release_date[:4] if item.release_date else None
            else:
                continue
            results.append(
                _SchemaMediaServerPlayItem(
                    id=item.guid,
                    item_id=item.guid,
                    title=item.title,
                    subtitle=year,
                    year=year,
                    type=media_type,
                    image=self._resolve_fn_image(item.poster or item.posters),
                    server_type="trimemedia",
                    use_cookies=True,
                )
            )
            if len(results) >= max(1, limit):
                break
        return results

    @staticmethod
    def __build_media_server_item(item: fnapi.Item) -> _SchemaMediaServerItem:
        """
        将飞牛条目投影为统一媒体身份和用户观看状态。

        :param item: 包含类型、日期、身份及播放时间的飞牛条目
        :return: 统一媒体条目；日期前四位作为年份，播放秒数除以总秒数转换为百分比
        """
        if item.air_date and item.type == fnapi.Type.TV:
            year = item.air_date[:4]
        elif item.release_date:
            year = item.release_date[:4]
        else:
            year = None

        user_state = _SchemaMediaServerItemUserState()
        if item.watched:
            user_state.played = True
        if item.duration and item.ts is not None:
            user_state.percentage = item.ts / item.duration * 100
            user_state.resume = True
        if item.type is None:
            item_type = None
        else:
            # 将飞牛的媒体类型转为MP能识别的
            item_type = "Series" if item.type == fnapi.Type.TV else item.type.value
        media_source, media_id = MediaServerIdentityHelper.from_provider_ids({
            "tmdb_id": item.tmdb_id,
            "imdb_id": item.imdb_id,
            "douban_id": item.douban_id,
        })
        return _SchemaMediaServerItem(
            server="trimemedia",
            library=item.ancestor_guid,
            item_id=item.guid,
            item_type=item_type,
            title=item.title,
            original_title=item.original_title,
            year=year,
            media_source=media_source,
            media_id=media_id,
            user_state=user_state,
        )

    @staticmethod
    def __build_play_url(host: str, item: fnapi.Item) -> str:
        """
        拼装播放链接。
        """
        if item.type == fnapi.Type.EPISODE:
            return f"{host}/tv/episode/{item.guid}"
        elif item.type == fnapi.Type.SEASON:
            return f"{host}/tv/season/{item.guid}"
        elif item.type == fnapi.Type.MOVIE:
            return f"{host}/movie/{item.guid}"
        elif item.type == fnapi.Type.TV:
            return f"{host}/tv/{item.guid}"
        else:
            # 其它类型走通用页面，由飞牛来判断
            return f"{host}/other/{item.guid}"

    def __build_media_server_play_item(
        self, item: fnapi.Item
    ) -> _SchemaMediaServerPlayItem:
        """
        构造仪表盘播放条目，分集展示剧名和季集副标题。

        :param item: 飞牛媒体条目
        :return: 需要 Cookie 访问图片的播放模型，含观看百分比及对应网页链接
        """
        assert self._api is not None
        if item.type == fnapi.Type.EPISODE:
            title = item.tv_title
            subtitle = f"S{item.season_number}:{item.episode_number} - {item.title}"
        else:
            title = item.title
            subtitle = "电影" if item.type == fnapi.Type.MOVIE else "视频"
        types = (
            MediaType.MOVIE.value
            if item.type in [fnapi.Type.MOVIE, fnapi.Type.VIDEO]
            else MediaType.TV.value
        )
        return _SchemaMediaServerPlayItem(
            id=item.guid,
            title=title,
            subtitle=subtitle,
            type=types,
            image=f"{self._api.host}{item.poster}",
            link=self.__build_play_url(self._playhost or self._api.host, item),
            percent=(
                item.ts / item.duration * 100.0
                if item.duration and item.ts is not None
                else 0
            ),
            server_type="trimemedia",
            use_cookies=True,
        )

    def get_items_count(self, parent: Union[str, int]) -> Optional[int]:
        """
        获取指定媒体库可同步的媒体条目总数。

        :param parent: 媒体库ID
        :return: 媒体条目总数，查询失败时返回None
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        return self._api.item_count(
            guid=str(parent),
            types=[fnapi.Type.MOVIE, fnapi.Type.TV],
        )

    def get_items(
        self,
        parent: Union[str, int],
        start_index: Optional[int] = 0,
        limit: Optional[int] = -1,
    ) -> Generator[_SchemaMediaServerItem, None, None]:
        """
        查询一页媒体库内容，并递归展开目录中的电影和电视剧。

        未认证或底层查询失败时中止迭代，避免将失败误认为成功的空媒体库。

        :param parent: 媒体库或父目录 guid
        :param start_index: 当前实现将该值加 1 作为页码；并非条目偏移，默认 0 请求第一页
        :param limit: 传给服务端的每页数量；None 或 -1 传为 -1，递归子目录使用默认不限数量
        :yields: 统一电影或电视剧条目
        :raises ConnectionError: 未认证或任意一层目录读取失败
        """
        if not self.is_authenticated():
            raise ConnectionError("飞牛影视服务尚未认证")
        assert self._api is not None
        if (page_size := limit) is None:
            page_size = -1
        if start_index is None:
            raise TypeError("unsupported operand type(s) for +: 'NoneType' and 'int'")
        items = self._api.item_list(
            guid=parent,
            page=start_index + 1,
            page_size=page_size,
            types=[fnapi.Type.MOVIE, fnapi.Type.TV, fnapi.Type.DIRECTORY],
        )
        if items is None:
            raise ConnectionError("读取飞牛影视媒体库失败")
        for item in items:
            if item.type == fnapi.Type.DIRECTORY:
                yield from self.get_items(parent=item.guid)
            elif item.type in [fnapi.Type.MOVIE, fnapi.Type.TV]:
                yield self.__build_media_server_item(item)
        return None

    def _playback_file(
        self, item_id: str, media_source_id: Optional[str], user_token: Optional[str]
    ) -> Optional[tuple[fnapi.Api, str, str, str]]:
        """
        在当前飞牛登录会话中验证条目和原始文件的归属。指定版本不可用时禁止切换其它文件。

        :param item_id: 飞牛条目标识
        :param media_source_id: 调用方明确选择的文件标识
        :param user_token: 可选的上游绑定凭据，不能以配置账号代替不同的绑定用户
        :return: 本次请求的飞牛客户端、登录令牌快照、文件标识和原始流地址，失败时返回空
        """
        api = self._api
        if not api or not self.is_authenticated() or not _valid_stream_guid(item_id):
            return None
        token = api.token
        if not token or not token.isprintable() or (user_token is not None and user_token != token):
            return None
        host = UrlUtils.normalize_http_url(api.host)
        if not host or not UrlUtils.same_origin(UrlUtils.standardize_base_url(self._host or ""), host):
            return None
        if any(char in host for char in ("?", "#", "\\", "@")):
            return None
        reply = api.request(f"/stream/list/{item_id}", suppress_log=True)
        if not reply or not reply.success or not isinstance(reply.data, dict):
            return None
        selected = _select_stream_file(reply.data.get("files"), media_source_id)
        if not selected or self._api is not api or api.token != token:
            return None
        return api, token, selected, f"{host.rstrip('/')}/api/v1/media/range/{selected}"

    def get_stream_url(
        self,
        item_id: str,
        item_type: Optional[str] = None,
        media_source_id: Optional[str] = None,
        *,
        play_session_id: Optional[str] = None,
        user_token: Optional[str] = None,
    ) -> Optional[str]:
        """
        只按已登录的内部服务地址生成支持字节范围的原始流，忽略文件附带的其它网址。

        :param item_id: 飞牛条目标识
        :param item_type: 统一媒体类型，实际可播性由飞牛文件列表决定
        :param media_source_id: 飞牛文件标识
        :param play_session_id: 宿主代理会话号，飞牛无需接收
        :param user_token: 可选的上游绑定令牌
        :return: 供宿主代理读取的不含凭据的同源地址
        """
        _ = item_type, play_session_id
        source = self._playback_file(item_id, media_source_id, user_token)
        if not source:
            return None
        return source[3]

    def prepare_playback_session(
        self,
        item_id: str,
        *,
        media_source_id: Optional[str] = None,
        username: Optional[str] = None,
        user_token: Optional[str] = None,
        client_id: Optional[str] = None,
        device_name: Optional[str] = None,
        platform: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """
        登记飞牛播放，并将授权头交给宿主的同源代理会话。用户信息与设备信息不发往上游。

        :param item_id: 飞牛条目标识
        :param media_source_id: 飞牛文件标识
        :param username: 宿主会话所属用户
        :param user_token: 可选的上游绑定令牌
        :param client_id: 宿主客户端标识
        :param device_name: 客户端设备名
        :param platform: 客户端平台
        :param app_version: 客户端版本
        :return: 已验证的原始文件、仅限服务端保存的请求头和进度模式
        """
        _ = username, client_id, device_name, platform, app_version
        source = self._playback_file(item_id, media_source_id, user_token)
        if not source:
            return None
        api, token, guid, url = source
        reply = api.request(
            "/stream",
            method="post",
            data={"media_guid": guid, "ip": "127.0.0.1", "header": {"User-Agent": ["Mozilla/5.0"]}},
            suppress_log=True,
        )
        if not reply or not reply.success or self._api is not api or api.token != token:
            return None
        headers = {"Authorization": token}
        if self._access_code:
            cookies = [f"{key}={value}" for key, value in api.cookies.items()
                       if key.isprintable() and value.isprintable() and ";" not in key + value]
            if cookies:
                headers["Cookie"] = "; ".join(cookies)
        return {
            "play_session_id": None,
            "media_source_id": guid,
            "stream_url": url,
            "stream_headers": headers,
            "sync_mode": "none",
        }

    def get_play_url(self, item_id: str) -> Optional[str]:
        """
        读取条目类型后构造外网或内部网页播放链接。

        :param item_id: 飞牛条目 guid
        :return: 对应电影、剧集、季或分集页面的链接；未认证或条目查询失败时返回 None
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        if (item := self._api.item(item_id)) is None:
            return None
        # 根据查询到的信息拼装出播放链接
        return self.__build_play_url(self._playhost or self._api.host, item)

    def get_resume(
        self, num: Optional[int] = 12
    ) -> Optional[List[_SchemaMediaServerPlayItem]]:
        """
        获取同步范围内的继续观看条目。

        :param num: 最多保留的条目数；None 不限数量
        :return: 播放列表；未认证或查询失败时返回 None
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        items = self._api.play_list()
        if items is None:
            return None
        ret_resume: list[_SchemaMediaServerPlayItem] = []
        for item in items:
            if len(ret_resume) == num:
                break
            if self.__is_library_blocked(item.ancestor_guid):
                continue
            ret_resume.append(self.__build_media_server_play_item(item))
        return ret_resume

    def get_latest(self, num: Optional[int] = 20) -> Optional[List[_SchemaMediaServerPlayItem]]:
        """
        读取近期创建的媒体，并筛选同步范围内的条目。

        先请求至少 100 条或目标数量的 5 倍，再按媒体库范围筛选，不继续请求下一页。

        :param num: 最多保留的条目数，默认 20
        :return: 最新媒体列表；未认证或查询失败时返回 None
        """
        if not self.is_authenticated():
            return None
        if num is None:
            raise TypeError("unsupported operand type(s) for *: 'NoneType' and 'int'")
        assert self._api is not None
        items = self._api.item_list(
            page=1,
            page_size=max(100, num * 5),
            types=[fnapi.Type.MOVIE, fnapi.Type.TV],
        )
        if items is None:
            return None
        latest: list[_SchemaMediaServerPlayItem] = []
        for item in items:
            if len(latest) == num:
                break
            if self.__is_library_blocked(item.ancestor_guid):
                continue
            latest.append(self.__build_media_server_play_item(item))
        return latest

    def get_latest_backdrops(self, num: Optional[int] = 20, remote: Optional[bool] = False) -> Optional[List[str]]:
        """
        查询最新媒体的背景图，缺少背景图时回退海报。

        图片链接不保证可匿名访问，调用方可能仍需通过 get_image_cookies 获取授权 Cookie。

        :param num: 最多返回的图片数量，默认 20
        :param remote: 是否优先使用外网播放地址作为图片根地址
        :return: 图片 URL 列表；未认证时返回 None，没有可用查询结果时返回空列表
        """
        if not self.is_authenticated():
            return None
        if num is None:
            raise TypeError("unsupported operand type(s) for *: 'NoneType' and 'int'")
        assert self._api is not None
        items = (
            self._api.item_list(
                page=1,
                page_size=max(100, num * 5),
                types=[fnapi.Type.MOVIE, fnapi.Type.TV],
            )
            or []
        )
        backdrops: list[str] = []
        for item in items:
            if len(backdrops) == num:
                break
            if item.type not in (fnapi.Type.MOVIE, fnapi.Type.TV):
                continue
            if self.__is_library_blocked(item.ancestor_guid):
                continue
            if (item_details := self._api.item(item.guid)) is None:
                continue
            if remote:
                # 外网地址只影响图片根地址，访问时仍可能需要认证 Cookie。
                img_host = self._playhost or self._api.host
            else:
                img_host = self._api.host
            item_image: Optional[str]
            if item_details.backdrops:
                item_image = item_details.backdrops
            else:
                item_image = (
                    item_details.posters
                    if item_details.posters
                    else item_details.poster
                )
            backdrops.append(f"{img_host}{item_image}")
        return backdrops

    def __is_library_blocked(self, library_guid: str) -> bool:
        """
        判断媒体库是否属于其他分类或被同步范围排除。

        :param library_guid: 待判断的媒体库 guid
        :return: 缓存中属于 OTHERS，或非空同步范围未包含该库且没有 all 时返回 True
        """
        if library := self._libraries.get(library_guid):
            if library.category == fnapi.Category.OTHERS:
                # 忽略这个库
                return True
        return (
            True
            if (
                self._sync_libraries
                and "all" not in self._sync_libraries
                and library_guid not in self._sync_libraries
            )
            else False
        )

    def get_image_cookies(self, image_url: str) -> Optional[dict[str, Optional[str]]]:
        """
        为当前飞牛服务的内网及已配置外网同源图片提供登录和访问码 Cookie。

        :param image_url: 图片 URL，协议、主机和有效端口必须与 host 或 play_host 一致
        :return: 包含 Trim-MC-token 和可选访问码凭据的字典；未认证、地址为空或不是允许地址时返回 None
        """
        if not self.is_authenticated():
            return None
        assert self._api is not None
        if not any(
            UrlUtils.same_origin(host, image_url) for host in (self._api.host, self._playhost)
        ):
            return None
        cookies = {"Trim-MC-token": self._api.token}
        if self._access_code:
            # 开启访问码后，图片请求也需要携带访问码校验凭证
            cookies.update(self._api.cookies)
        return cookies

    def delete_item(
        self,
        item_id: str,
        *,
        user_token: Optional[str] = None,
        username: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """
        调用飞牛影视删除接口移除媒体条目及对应媒体文件，不支持个人绑定令牌模式。

        :param item_id: 飞牛媒体条目标识
        :param user_token: 可选用户绑定令牌；飞牛影视不支持个人绑定令牌，传入非空时返回 None
        :param username: 可选关联用户名，保留签名一致
        :return: 包含 `deleted` 与 `status_code` 的结果字典；未认证或不支持绑定令牌时返回 None
        """
        _ = username
        if user_token is not None:
            return None
        if not self.is_authenticated() or self._api is None:
            return {"deleted": False, "status_code": 0}
        deleted = self._api.del_item(item_id, delete_file=True)
        return {"deleted": deleted, "status_code": 200 if deleted else 502}
