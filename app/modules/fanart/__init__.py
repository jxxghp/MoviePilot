"""
Fanart 图片查询、语言选择和媒体刮削清单生成。
"""

import asyncio
import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple, Union, cast
from urllib.parse import quote, urlsplit

from cachetools import TTLCache

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.domain.artwork import preferred_artwork_candidates, season_artwork_prefix
from app.domain.context import MediaInfo
from app.modules import _ModuleBase
from app.runtime.cache import AsyncCacheControls, CacheControls, cached
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.runtime.tasks import get_task_registry
from app.schemas.types import MediaType, ModuleType, OtherModulesType


@dataclass(frozen=True, slots=True)
class _FanartImageProxy:
    """
    Fanart 图片代理地址与拼接方式。

    :param mode: host 替换主机、query 按查询参数拼接、path 按路径拼接
    :param prefix: 已归一化的代理地址前缀
    """

    mode: str
    prefix: str


class FanartModule(_ModuleBase):
    """
    从 Fanart 补充媒体展示图片，并生成媒体服务器兼容的刮削图片清单。

    电影使用 TMDB 标识，电视剧优先使用 TVDB 标识，缺失时回退使用 TMDB 标识。
    主媒体和每季分别按语言偏好和点赞数选图，不支持分集图片。
    """

    # 保护缺图告警去重缓存的并发读写：`cachetools.TTLCache` 非线程安全，
    # 容量与过期时间对齐 Fanart 请求缓存，避免长驻进程内存无限增长。
    _missing_warning_lock = threading.Lock()
    _missing_warning_cache: TTLCache[Tuple[str, str, str, str, str], bool] = TTLCache(
        maxsize=max(get_runtime_setting("CONF").fanart, 1),
        ttl=max(get_runtime_setting("CONF").meta, 1),
    )
    # 仅改写官方图片主机 assets.fanart.tv，仿冒域名保持原样。
    _image_hosts = frozenset({"assets.fanart.tv"})

    def init_module(self) -> None:
        """
        初始化 Fanart 模块。

        请求缓存键包含 API Key 指纹，更换 Key 后自然使用新键，无需在每次启动或重载时清空缓存。
        """

    def stop(self) -> None:
        """
        停止 Fanart 模块；请求资源由每次调用按当前配置创建。
        """

    def test(self) -> Tuple[bool, str]:
        """
        测试模块连接性。
        """
        ret = RequestUtils().get_res("https://webservice.fanart.tv")
        if ret and ret.status_code == 200:
            return True, ""
        elif ret:
            return False, f"无法连接fanart，错误码：{ret.status_code}"
        return False, "fanart网络连接失败"

    def init_setting(self) -> Tuple[str, Union[str, bool]]:
        """
        由 Fanart 总开关控制模块是否参与宿主运行时。
        """
        return "FANART_ENABLE", True

    @staticmethod
    def get_name() -> str:
        """
        返回 Fanart 模块的稳定名称。
        """
        return "Fanart"

    @staticmethod
    def get_type() -> ModuleType:
        """
        获取模块类型。
        """
        return ModuleType.Other

    @staticmethod
    def get_subtype() -> OtherModulesType:
        """
        获取模块子类型。
        """
        return OtherModulesType.Fanart

    @staticmethod
    def get_priority() -> int:
        """
        获取模块优先级，数字越小优先级越高，只有同一接口下优先级才生效。
        """
        return 0

    def obtain_images(self, mediainfo: MediaInfo) -> Optional[MediaInfo]:
        """
        获取 Fanart 图片并填充媒体当前缺失的展示图片字段。

        已有图片不覆盖，其他 Fanart 图片仅用于刮削清单，不写入未声明字段。

        :param mediainfo: 待补充的媒体对象，将原地修改海报、背景图或标志字段
        :return: 原媒体对象；模块关闭、缺少身份或没有图片时为 None
        """
        image_languages: dict[str, str] = {}
        images = self.__obtain_fanart_images(
            mediainfo=mediainfo, image_languages=image_languages
        )
        if not images:
            return None

        self.__set_mediainfo_images(
            mediainfo=mediainfo, images=images, image_languages=image_languages
        )
        return mediainfo

    async def async_obtain_images(self, mediainfo: MediaInfo) -> Optional[MediaInfo]:
        """
        异步获取 Fanart 图片并填充媒体当前缺失的展示图片字段。

        已有图片不覆盖，其他 Fanart 图片仅用于刮削清单，不写入未声明字段。

        :param mediainfo: 待补充的媒体对象，将原地修改海报、背景图或标志字段
        :return: 原媒体对象；模块关闭、缺少身份或没有图片时为 None
        """
        image_languages: dict[str, str] = {}
        images = await self.__async_obtain_fanart_images(
            mediainfo=mediainfo, image_languages=image_languages
        )
        if not images:
            return None

        self.__set_mediainfo_images(
            mediainfo=mediainfo, images=images, image_languages=image_languages
        )
        return mediainfo

    @classmethod
    def __set_mediainfo_images(
        cls,
        mediainfo: MediaInfo,
        images: dict[str, Any],
        image_languages: Optional[dict[str, str]] = None,
    ) -> None:
        """
        显式回填 MediaInfo 支持的展示图片字段。
        """
        for image_name, image_url in images.items():
            image_attr = cls.__mediainfo_image_attr(image_name)
            if image_attr and not getattr(mediainfo, image_attr, None):
                setattr(mediainfo, image_attr, image_url)
                if image_attr == "logo_path" and image_languages:
                    if logo_lang := image_languages.get(image_name):
                        mediainfo.logo_language = logo_lang
                logger.debug(f"{mediainfo.title_year} 使用 Fanart 图片回填 {image_attr}：{image_name}")

    def metadata_img(
        self,
        mediainfo: MediaInfo,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        *,
        artwork_preferences: Optional[dict[str, str | bool]] = None,
    ) -> Optional[dict[str, Any]]:
        """
        查询媒体级或指定季的图片清单。

        :param mediainfo: 含来源标识的统一媒体信息
        :param season: 指定季号；None 包含媒体级及所有季图片
        :param episode: 分集图片请求，非 None 时直接返回 None
        :param artwork_preferences: 电影和整剧的候选图筛选偏好
        :return: 图片文件名与下载 URL 映射；模块关闭、缺少身份或没有图片时为 None
        """
        if episode is not None:
            # Fanart 没有集图片
            return None
        return self.__obtain_fanart_images(
            mediainfo=mediainfo, season=season, artwork_preferences=artwork_preferences,
        )

    def __obtain_fanart_images(
        self,
        mediainfo: MediaInfo,
        season: Optional[int] = None,
        *,
        image_languages: Optional[dict[str, str]] = None,
        artwork_preferences: Optional[dict[str, str | bool]] = None,
    ) -> Optional[dict[str, Any]]:
        """
        获取 Fanart 图片并转换为刮削图片名称。

        :param mediainfo: 含来源标识的统一媒体信息
        :param season: 指定季号，省略时包含媒体级图片
        :param image_languages: 展示图语言回填表
        :param artwork_preferences: 刮削时的候选筛选偏好
        :return: 按文件名索引的图片地址，未取得图片时返回 None
        """
        query = self.__fanart_query(mediainfo=mediainfo)
        if not query:
            return None
        key_token = self.__key_token()
        result = self.__request_fanart(*query, _key_token=key_token)
        return self.__extract_images(
            mediainfo=mediainfo,
            result=result,
            season=season,
            query=query,
            key_token=key_token,
            image_languages=image_languages,
            artwork_preferences=artwork_preferences,
        )

    async def __async_obtain_fanart_images(
        self,
        mediainfo: MediaInfo,
        season: Optional[int] = None,
        *,
        image_languages: Optional[dict[str, str]] = None,
    ) -> Optional[dict[str, Any]]:
        """
        异步获取 Fanart 图片并转换为刮削图片名称。
        """
        query = self.__fanart_query(mediainfo=mediainfo)
        if not query:
            return None
        key_token = self.__key_token()
        result = await self.__async_request_fanart(*query, _key_token=key_token)
        return self.__extract_images(
            mediainfo=mediainfo,
            result=result,
            season=season,
            query=query,
            key_token=key_token,
            image_languages=image_languages,
        )

    @staticmethod
    def __fanart_query(
        mediainfo: MediaInfo,
    ) -> Optional[Tuple[MediaType, Union[str, int], str]]:
        """
        获取 Fanart 查询参数。

        电影使用 TMDB 标识；电视剧优先使用 TVDB 标识，缺失 TVDB 标识时回退使用
        TMDB 标识并标记 ``tmdb`` 来源，避免服务端按默认 TVDB 命名空间返回错误剧集。

        :param mediainfo: 包含媒体类型与外部标识的媒体对象
        :return: ``(media_type, queryid, source)`` 三元组；模块关闭或缺少可用标识时返回 None
        """
        if not get_runtime_setting('FANART_ENABLE'):
            return None
        if not mediainfo.tmdb_id and not mediainfo.tvdb_id:
            return None
        if mediainfo.type == MediaType.MOVIE and mediainfo.tmdb_id is not None:
            return MediaType.MOVIE, mediainfo.tmdb_id, "tmdb"
        if mediainfo.tvdb_id:
            return MediaType.TV, mediainfo.tvdb_id, "tvdb"
        if mediainfo.type == MediaType.TV and mediainfo.tmdb_id:
            return MediaType.TV, mediainfo.tmdb_id, "tmdb"
        logger.info(f"{mediainfo.title_year} 没有tvdbid，无法获取fanart图片")
        return None

    @classmethod
    def __missing_warning_key(
        cls,
        mediainfo: MediaInfo,
        query: Optional[Tuple[MediaType, Union[str, int], str]] = None,
        key_token: Optional[str] = None,
    ) -> Tuple[str, str, str, str, str]:
        """
        构造 Fanart 缺图告警的去重键。

        结合媒体类型、标识来源、查询标识、标题年份与当前 API Key 指纹去重；
        区分 TVDB 与 TMDB 来源避免同号碰撞，更换 API Key 后指纹随之变化。

        :param mediainfo: 待提取图片的媒体对象
        :param query: 已解析的 ``(media_type, queryid, source)`` 查询参数；直接调用提取方法时可缺省
        :param key_token: API Key 指纹；缺省时按当前运行时配置计算
        :return: 用于缺图告警去重的稳定五元组键
        """
        if query is not None:
            media_type, queryid, source_key = query
            media_type_key = media_type.value
            query_key = str(queryid)
        elif mediainfo.type == MediaType.MOVIE and mediainfo.tmdb_id is not None:
            media_type_key = MediaType.MOVIE.value
            source_key = "tmdb"
            query_key = str(mediainfo.tmdb_id)
        elif mediainfo.tvdb_id:
            media_type_key = MediaType.TV.value
            source_key = "tvdb"
            query_key = str(mediainfo.tvdb_id)
        elif mediainfo.type == MediaType.TV and mediainfo.tmdb_id:
            media_type_key = MediaType.TV.value
            source_key = "tmdb"
            query_key = str(mediainfo.tmdb_id)
        else:
            media_type_key = mediainfo.type.value if mediainfo.type else ""
            source_key = ""
            query_key = str(mediainfo.tmdb_id or mediainfo.tvdb_id or "")
        title_year = mediainfo.title_year or ""
        token = cls.__key_token() if key_token is None else key_token
        return media_type_key, source_key, query_key, title_year, token

    @classmethod
    def __should_warn_missing(cls, warning_key: Tuple[str, str, str, str, str]) -> bool:
        """
        判断是否应为指定媒体输出 Fanart 缺图告警，并原子登记已告警状态。

        :param warning_key: 由 ``__missing_warning_key`` 生成的去重键
        :return: 缓存有效期内首次命中返回 True，重复命中返回 False
        """
        with cls._missing_warning_lock:
            if warning_key in cls._missing_warning_cache:
                return False
            cls._missing_warning_cache[warning_key] = True
            return True

    @classmethod
    def __clear_missing_warning(cls, warning_key: Tuple[str, str, str, str, str]) -> None:
        """
        在获取到有效 Fanart 响应后移除对应媒体的缺图告警记录。

        :param warning_key: 由 ``__missing_warning_key`` 生成的去重键
        """
        with cls._missing_warning_lock:
            cls._missing_warning_cache.pop(warning_key, None)

    @classmethod
    def __clear_missing_warnings(cls) -> None:
        """
        清空全部 Fanart 缺图告警去重记录。
        """
        with cls._missing_warning_lock:
            cls._missing_warning_cache.clear()

    def __extract_images(
        self,
        mediainfo: MediaInfo,
        result: Optional[dict[str, Any]],
        season: Optional[int] = None,
        *,
        query: Optional[Tuple[MediaType, Union[str, int], str]] = None,
        key_token: Optional[str] = None,
        image_languages: Optional[dict[str, str]] = None,
        artwork_preferences: Optional[dict[str, str | bool]] = None,
    ) -> Optional[dict[str, Any]]:
        """
        把服务端图片类型转换为刮削文件名，并筛选所需季号。

        季图片按季号独立选图，特别篇使用 season-specials 前缀。
        同一媒体在缺图缓存有效期内仅输出一次告警，避免逐集整理或刮削时重复刷屏。

        :param mediainfo: 用于失败日志与去重键的媒体信息
        :param result: Fanart 原始响应
        :param season: 指定季号；None 同时保留媒体级与所有季图片
        :param query: 已解析的 ``(media_type, queryid, source)`` 查询参数，缺省时从 ``mediainfo`` 推导
        :param key_token: API Key 指纹，缺省时按当前运行时配置计算
        :param image_languages: 展示图语言回填表，省略时按刮削语言顺序选图
        :param artwork_preferences: 仅应用于刮削的电影和整剧普通图片
        :return: 文件名到 URL 的映射；响应失败或没有可用图片时为 None
        """
        warning_key = self.__missing_warning_key(
            mediainfo=mediainfo,
            query=query,
            key_token=key_token,
        )
        if not result or result.get("status") == "error":
            if self.__should_warn_missing(warning_key):
                logger.warning(f"没有获取到 {mediainfo.title_year} 的fanart图片数据")
            return None
        self.__clear_missing_warning(warning_key)

        ret: dict[str, Any] = {}
        image_proxy = self.__image_proxy()
        for name, images in result.items():
            if not images:
                continue
            if not isinstance(images, list):
                continue

            if (
                name.lower() in {"show4kbackground", "movie4kbackground"}
                and not get_runtime_setting("SCRAP_4K_BACKGROUND", True)
            ):
                continue

            groups = self.__image_groups(self.__name(name), images, season)
            for stem, candidates in groups.items():
                if artwork_preferences and image_languages is None:
                    kind = "backdrop" if stem == "fanart" else stem
                    candidates = preferred_artwork_candidates(kind, candidates, artwork_preferences) or candidates
                image_obj = self.__pick_best_image(candidates, for_display=image_languages is not None)
                image_url = image_obj["url"]
                filename = f"{stem}{self.__image_suffix(image_url)}"
                ret[filename] = self.__normalize_image_url(image_url, image_proxy)
                self.__record_image_language(image_languages, filename, image_obj)

        return ret or None

    @staticmethod
    def __image_groups(
        name: str, images: list[dict[str, Any]], season: Optional[int]
    ) -> dict[str, list[dict[str, Any]]]:
        """
        按图片类型和季号归集有地址的候选，特别篇使用 season-specials 前缀。

        :param name: 转换后的图片类型名称
        :param images: 同类型的原始记录
        :param season: 指定季号，None 表示主媒体及所有季
        :return: 以文件名主体为键的候选清单，同一季不同扩展名参与同一次选图
        """
        groups: dict[str, list[dict[str, Any]]] = {}
        for image in images:
            if not isinstance(image, dict) or not isinstance(image.get("url"), str) or not image["url"].strip():
                continue
            stem = name
            if name.startswith("season"):
                number = str(image.get("season"))
                if not number.isdecimal() or (season is not None and int(number) != season):
                    continue
                stem = season_artwork_prefix(int(number)) + name.removeprefix("season")
            elif season is not None:
                continue
            groups.setdefault(stem, []).append(image)
        return groups

    @staticmethod
    def __image_proxy() -> Optional[_FanartImageProxy]:
        """
        归一化 Fanart 图片代理地址，区分主机、查询参数和路径三种拼接方式。

        :return: 拼接方式与代理前缀；空值或无效地址返回 None
        """
        raw_value = str(get_runtime_setting("FANART_IMAGE_DOMAIN") or "").strip()
        if not raw_value:
            return None
        candidate = raw_value if "://" in raw_value else f"https://{raw_value}"
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            return None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            return None
        if parsed.query:
            return _FanartImageProxy(mode="query", prefix=candidate)
        mode = "host" if raw_value.endswith("/") else "path"
        return _FanartImageProxy(mode=mode, prefix=candidate.rstrip("/"))

    @classmethod
    def __normalize_image_url(
        cls, url: str, image_proxy: Optional[_FanartImageProxy]
    ) -> str:
        """
        将 assets.fanart.tv 的图片地址改写为配置的图片代理地址。

        :param url: Fanart 响应中的图片地址
        :param image_proxy: 已归一化的代理配置；None 时保持原地址
        :return: 改写后的地址；非 assets.fanart.tv 主机或无法解析的地址保持原样
        """
        if image_proxy is None:
            return url
        try:
            parsed = urlsplit(url)
        except ValueError:
            return url
        if (parsed.hostname or "").lower() not in cls._image_hosts:
            return url
        if image_proxy.mode == "query":
            encoded = quote(url, safe="!'()*-._~")
            return f"{image_proxy.prefix}{encoded}"
        if image_proxy.mode == "path":
            return f"{image_proxy.prefix}/{url}"
        proxy_host = urlsplit(image_proxy.prefix).hostname or ""
        if (parsed.hostname or "").lower() == proxy_host.lower():
            return url
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{image_proxy.prefix}{parsed.path}{query}"

    @staticmethod
    def __record_image_language(
        image_languages: Optional[dict[str, str]],
        filename: str,
        image_obj: dict[str, Any],
    ) -> None:
        """
        记录已选中 Fanart 图片对应的语言代码，供 MediaInfo 回填 logo_language 使用。
        """
        if image_languages is None:
            return
        lang = str(image_obj.get("lang") or "").strip().lower()
        if lang:
            image_languages[filename] = lang

    @staticmethod
    def __mediainfo_image_attr(image_name: str) -> Optional[str]:
        """
        将 Fanart 刮削图片名映射为 MediaInfo 的显式图片字段。
        """
        image_key = Path(image_name).stem
        if image_key == "poster":
            return "poster_path"
        if image_key in ("background", "fanart", "backdrop"):
            return "backdrop_path"
        if image_key == "logo":
            return "logo_path"
        return None

    @staticmethod
    def __pick_best_image(images: list[dict[str, Any]], *, for_display: bool) -> dict[str, Any]:
        """
        按语言优先级和点赞数选图，保留缓存中原始记录的顺序。

        :param images: 同一类型和季号的非空候选列表
        :param for_display: 展示图片优先界面语言，刮削图片优先用户配置的语言顺序
        :return: 匹配最高优先级语言且点赞最多的记录，平票时取第一张
        """
        from app.runtime.localization import LocaleHelper

        current_lang = LocaleHelper.get_current_locale().split("-")[0].strip().lower()
        configured = str(get_runtime_setting("FANART_LANG") or "").lower().split(",")
        languages = [lang.strip() for lang in configured if lang.strip()]
        if for_display:
            languages.insert(0, current_lang)
        else:
            languages.append(current_lang)
        languages.extend(("zh", "en"))
        for lang in dict.fromkeys(languages):
            matches = [image for image in images if image.get("lang") == lang]
            if matches:
                return max(matches, key=lambda image: int(image.get("likes") or 0))
        return max(images, key=lambda image: int(image.get("likes") or 0))

    _FANART_NAME_MAP = {
        "showbackground": "fanart",
        "moviebackground": "fanart",
        "show4kbackground": "background",
        "movie4kbackground": "background",
        "hdtvlogo": "logo",
        "hdmovielogo": "logo",
        "movielogo": "logo",
        "clearlogo": "logo",
        "tvposter": "poster",
        "movieposter": "poster",
        "tvthumb": "thumb",
        "moviethumb": "thumb",
        "tvbanner": "banner",
        "moviebanner": "banner",
        "hdclearart": "clearart",
        "movieart": "clearart",
        "hdmovieclearart": "clearart",
        "cdart": "cdart",
        "moviedisc": "disc",
    }

    @classmethod
    def __name(cls, fanart_name: str) -> str:
        """
        转换Fanart图片的名字为媒体服务器兼容名称。
        """
        return cls._FANART_NAME_MAP.get(fanart_name.lower(), fanart_name.lower())

    @staticmethod
    def __image_suffix(image_url: str) -> str:
        """
        将 Fanart URL 的后缀归一为小写媒体图片后缀。

        JPEG 的两种常见写法共享 ``.jpg`` 文件名；无法从 URL 判断格式时沿用
        ``.jpg``，避免把查询参数或未知后缀写入媒体目录。

        :param image_url: Fanart 图片地址
        :return: 归一后的图片后缀
        """
        suffix = Path(urlsplit(image_url).path).suffix.lower()
        if suffix == ".jpeg":
            return ".jpg"
        if suffix in {".jpg", ".png", ".webp"}:
            return suffix
        return ".jpg"

    @classmethod
    @cached(maxsize=get_runtime_setting('CONF').fanart, ttl=get_runtime_setting('CONF').meta, shared_key="get")
    def __request_fanart(
        cls,
        media_type: MediaType,
        queryid: Union[str, int],
        source: str = "",
        _key_token: str = "",
    ) -> Optional[dict[str, Any]]:
        """
        查询 Fanart 图集并使用标识来源与密钥指纹隔离缓存。

        :param media_type: 电影使用 movies 端点，其他类型使用 tv 端点
        :param queryid: 电影的 TMDB 标识，或电视剧的 TVDB / TMDB 标识
        :param source: 标识来源，电视剧回退使用 TMDB 标识时为 ``tmdb``
        :param _key_token: API 密钥摘要，仅参与缓存身份，不作为接口参数
        :return: 原始图集；无有效响应时为空映射，捕获请求异常时为 None
        """
        image_url = cls.__fanart_url(
            media_type=media_type, queryid=queryid, source=source
        )
        try:
            ret = RequestUtils(proxies=get_runtime_setting("PROXY"), timeout=10).get_res(
                image_url, raise_exception=True
            )
            if ret:
                payload = ret.json()
                return payload if isinstance(payload, dict) else {}
            else:
                logger.debug(f"未能获取到 {queryid} 的Fanart图片")
                return {}
        except Exception as err:
            logger.error(f"获取{queryid}的Fanart图片失败：{str(err)}")
            return None

    @classmethod
    @cached(maxsize=get_runtime_setting('CONF').fanart, ttl=get_runtime_setting('CONF').meta, shared_key="get")
    async def __async_request_fanart(
        cls,
        media_type: MediaType,
        queryid: Union[str, int],
        source: str = "",
        _key_token: str = "",
    ) -> Optional[dict[str, Any]]:
        """
        异步查询 Fanart 图集并使用标识来源与密钥指纹隔离缓存。

        :param media_type: 电影使用 movies 端点，其他类型使用 tv 端点
        :param queryid: 电影的 TMDB 标识，或电视剧的 TVDB / TMDB 标识
        :param source: 标识来源，电视剧回退使用 TMDB 标识时为 ``tmdb``
        :param _key_token: API 密钥摘要，仅参与缓存身份，不作为接口参数
        :return: 原始图集；无有效响应时为空映射，捕获请求异常时为 None
        """
        image_url = cls.__fanart_url(
            media_type=media_type, queryid=queryid, source=source
        )
        try:
            ret = await AsyncRequestUtils(
                proxies=get_runtime_setting("PROXY"), timeout=10
            ).get_json(
                image_url
            )
            if isinstance(ret, dict):
                return ret
            logger.debug(f"未能获取到 {queryid} 的Fanart图片")
            return {}
        except Exception as err:
            logger.error(f"获取{queryid}的Fanart图片失败：{str(err)}")
            return None

    @staticmethod
    def __key_token() -> str:
        """
        返回当前 API Key 的指纹，只用于区分缓存键，不把 Key 原文写进缓存。

        Key 无效时 Fanart 返回空图集并被长期缓存；换 Key 后指纹变化，旧结果不再命中。
        """
        api_key = str(get_runtime_setting("FANART_API_KEY") or "")
        return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def __fanart_url(
        cls,
        media_type: MediaType,
        queryid: Union[str, int],
        source: str = "",
    ) -> str:
        """
        生成 Fanart 请求地址。

        电视剧回退使用 TMDB 标识时附带 ``source=tmdb``，避免与同号 TVDB 剧集冲突。

        :param media_type: 媒体类型，电影使用 movies 端点，其他类型使用 tv 端点
        :param queryid: 对应来源的媒体标识
        :param source: 标识来源，电视剧使用 TMDB 标识时为 ``tmdb``
        :return: 完整的 Fanart 请求 URL
        """
        api_key = get_runtime_setting("FANART_API_KEY")
        if media_type == MediaType.MOVIE:
            return f"https://webservice.fanart.tv/v3/movies/{queryid}?api_key={api_key}"
        url = f"https://webservice.fanart.tv/v3/tv/{queryid}?api_key={api_key}"
        if source == "tmdb":
            return f"{url}&source=tmdb"
        return url

    def clear_cache(self) -> None:
        """
        清理同步缓存与缺图告警去重记录，并由宿主登记运行中事件循环的异步清理。
        """
        logger.info(f"开始清除{self.get_name()}缓存 ...")
        self.__clear_missing_warnings()
        cast(CacheControls, self.__request_fanart).cache_clear()
        async_cache_clear = cast(AsyncCacheControls, self.__async_request_fanart).cache_clear()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(async_cache_clear)
        else:
            try:
                get_task_registry().create(
                    async_cache_clear,
                    owner="module.fanart.cache_clear",
                )
            except RuntimeError:
                # 关停阶段拒绝登记新任务时，同步缓存已清理，登记器负责关闭协程。
                return
        logger.info(f"{self.get_name()}缓存清除完成")
