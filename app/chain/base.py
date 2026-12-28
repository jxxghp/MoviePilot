"""
业务处理链的运行依赖装配、模块调度与通用协作能力。
"""

from __future__ import annotations

import json
import pickle
import traceback
from abc import ABCMeta
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple, Union, cast

from app.application.chain.context import ChainRuntimeContext, get_chain_runtime_context
from app.application.configuration import (
    ChainRuntimeConfig,
    get_chain_runtime_config_snapshot,
)
from app.chain._messaging import MessageProcessingMixin, NotificationMixin
from app.chain._recognition import RecognitionMixin
from app.domain.context import Context, MediaInfo, MusicArtistInfo, MusicInfo, SubtitleInfo, TorrentInfo
from app.domain.meta.metabase import MetaBase
from app.runtime.locks import downloader_task_locks
from app.runtime.log import logger
from app.schemas.context import MediaPerson
from app.schemas.download import PendingDownloadCheckResult
from app.schemas.exception import BusinessRejectedError, NotificationDeliveryError, RateLimitExceededException
from app.schemas.file import FileItem
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER, ExistMediaInfo, MediaServerQueryOptions, WebhookEventInfo
from app.schemas.message import IncomingMessage, Message
from app.schemas.system import TransferDirectoryConf
from app.schemas.tmdb import TmdbEpisode
from app.schemas.transfer import DownloaderFile, DownloaderTorrent, TransferInfo
from app.schemas.types import (
    EventType,
    MediaImageType,
    MediaSourceSelection,
    MediaType,
    TorrentStatus,
)

if TYPE_CHECKING:
    from app.application.transfer.workflow import TransferPlanCheckpoint, TransferPlanningInput
    from app.domain import torrent as torrent_rules


# 同一任务结果的同类渠道故障每天提示一次，发送尝试和日志不受影响。
_TASK_DELIVERY_ERROR_TTL_SECONDS = 24 * 60 * 60


class ChainBase(RecognitionMixin, MessageProcessingMixin, NotificationMixin, metaclass=ABCMeta):
    """
    处理链基类。

    具体模块遵守各门面声明的输入与返回契约；按名称动态分发后在门面边界恢复静态类型。
    """

    def __init__(self, runtime_context: Optional[ChainRuntimeContext] = None) -> None:
        """
        公共初始化；未显式传入上下文时继续使用兼容运行时 能力提供方。
        """
        context = runtime_context or get_chain_runtime_context()
        self.modulemanager = context.module_manager
        self.eventmanager = context.event_manager
        self.messageoper = context.message_oper
        self.music_artist_alias_repository = context.music_artist_alias_repository
        self.messagehelper = context.message_helper
        self.pluginmanager = context.plugin_manager
        self.filecache = context.file_cache
        self.async_filecache = context.async_file_cache
        self.site_repository = context.site_repository
        self.subscription_activity = context.subscription_activity
        self.subscription_repository = context.subscription_repository
        self.subscription_search_repository = context.subscription_search_repository
        self.subscription_mutation_scope = context.subscription_mutation_scope
        self.sync_subscription_mutation_scope = context.sync_subscription_mutation_scope
        self.subscription_delete_scope = context.subscription_delete_scope
        self.sync_subscription_delete_scope = context.sync_subscription_delete_scope
        self.subscription_completion_scope = context.subscription_completion_scope
        self.rule_group_mutation_scope = context.rule_group_mutation_scope
        self.site_reference_mutation_scope = context.site_reference_mutation_scope
        self.download_history_repository = context.download_history_repository
        self.transfer_history_repository = context.transfer_history_repository
        self.transfer_admission_repository = context.transfer_admission_repository
        self.transfer_execution_repository = context.transfer_execution_repository
        self.media_server_repository = context.media_server_repository
        self.download_failure_repository = context.download_failure_repository
        self.download_pending_repository = context.download_pending_repository
        self.user_repository = context.user_repository
        self.classification_service = context.classification_service
        self._runtime_config_provider = context.configuration_provider
        self._runtime_config = context.configuration
        self.stop_state = context.stop_state
        self.system_service = context.system_service
        self.durable_event_writer = context.durable_event_writer
        self._module_dispatcher = context.module_dispatcher_factory(
            module_catalog=self.modulemanager,
            plugin_catalog=self.pluginmanager,
            plugin_error_handler=self.__handle_plugin_error,
            system_error_handler=self.__handle_system_error,
            rate_limit_handler=self.__handle_rate_limit_error,
        )
        self._legacy_transfer_command = context.legacy_transfer_command
        self.messagequeue = context.message_queue.bind(self.run_module)

    @property
    def runtime_config(self) -> ChainRuntimeConfig:
        """
        返回当前运行配置；显式注入实例仍保留稳定快照语义。
        """
        provider = cast(
            Optional[Callable[[], ChainRuntimeConfig]],
            getattr(self, "_runtime_config_provider", None),
        )
        if provider is not None:
            return provider()
        configuration = cast(
            Optional[ChainRuntimeConfig],
            getattr(self, "_runtime_config", None),
        )
        if configuration is None:
            return get_chain_runtime_config_snapshot()
        return configuration

    @runtime_config.setter
    def runtime_config(self, configuration: ChainRuntimeConfig) -> None:
        """
        保存显式注入的 Chain 配置快照并停止自动配置读取。
        """
        self._runtime_config_provider = None
        self._runtime_config = configuration

    def _decode_cache(self, _filename: str, content: bytes) -> Any:
        """
        解码链使用的缓存，默认保持通用的 pickle 格式。

        :param _filename: 缓存键，允许业务链识别自己的格式
        :param content: 缓存后端返回的字节
        :return: 已解码的缓存值
        """
        return pickle.loads(content)

    def _encode_cache(self, _filename: str, cache: Any) -> bytes:
        """
        编码链使用的缓存，默认保持通用的 pickle 格式。

        :param _filename: 缓存键，允许业务链识别自己的格式
        :param cache: 待保存的业务数据
        :return: 写入缓存后端的字节
        """
        return pickle.dumps(cache)

    def load_cache(self, filename: str) -> Any:
        """
        从同步缓存后端读取并解码业务数据。

        :param filename: 缓存键
        :return: 缓存值；未找到或解码失败时返回 None
        """
        content = self.filecache.get(filename)
        if not content:
            return None
        try:
            return self._decode_cache(filename, content)
        except Exception as err:
            logger.error(f"加载缓存 {filename} 出错：{str(err)}")
            return None

    async def async_load_cache(self, filename: str) -> Any:
        """
        从异步缓存后端读取并解码业务数据。

        :param filename: 缓存键
        :return: 缓存值；未找到或解码失败时返回 None
        """
        content = await self.async_filecache.get(filename)
        if not content:
            return None
        try:
            return self._decode_cache(filename, content)
        except Exception as err:
            logger.error(f"异步加载缓存 {filename} 出错：{str(err)}")
            return None

    async def async_save_cache(self, cache: Any, filename: str, *, strict: bool = False) -> None:
        """
        异步保存缓存，默认保留旧插件的失败日志合同。

        :param cache: 待序列化的业务快照
        :param filename: 目标缓存键
        :param strict: 为True时向需要确认落盘的用例传播失败
        """
        try:
            await self.async_filecache.set(filename, self._encode_cache(filename, cache))
        except Exception as err:
            logger.error(f"异步保存缓存 {filename} 出错：{str(err)}")
            if strict:
                raise
            return

    def save_cache(self, cache: Any, filename: str, *, strict: bool = False) -> None:
        """
        保存同步缓存，默认保留旧调用的失败日志合同。

        :param cache: 待序列化的业务快照
        :param filename: 目标缓存键
        :param strict: 为 True 时向需要确认保存的用例传播失败
        """
        try:
            self.filecache.set(filename, self._encode_cache(filename, cache))
        except Exception as err:
            logger.error(f"保存缓存 {filename} 出错：{str(err)}")
            if strict:
                raise
            return

    def remove_cache(self, filename: str) -> None:
        """
        删除缓存，同时删除Redis和本地缓存
        """
        self.filecache.delete(filename)

    async def async_remove_cache(self, filename: str) -> None:
        """
        异步删除缓存，同时删除Redis和本地缓存
        """
        await self.async_filecache.delete(filename)

    def __handle_plugin_error(self, err: Exception, plugin_id: str, plugin_name: str, method: str, **kwargs: Any) -> None:
        """
        处理插件模块执行错误，通知保留调用位置和异常原因，完整堆栈写入日志与事件。
        """
        if kwargs.get("raise_exception"):
            raise err
        logger.error(f"运行插件 {plugin_id} 模块 {method} 出错：{str(err)}\n{traceback.format_exc()}")
        self.messagehelper.put(
            title=f"{plugin_name} 运行失败",
            message=f"{plugin_id}.{method}：{str(err).strip() or type(err).__name__}",
            role="plugin",
            level="error",
        )
        self.eventmanager.send_event(
            EventType.SystemError,
            {
                "type": "plugin",
                "plugin_id": plugin_id,
                "plugin_name": plugin_name,
                "plugin_method": method,
                "error": str(err),
                "traceback": traceback.format_exc(),
            },
        )

    def __handle_system_error(self, err: Exception, module_id: str, module_name: str, method: str, **kwargs: Any) -> None:
        """
        处理系统模块执行错误，通知保留调用位置和异常原因，完整堆栈写入日志与事件。
        """
        if isinstance(err, BusinessRejectedError):
            logger.info(f"模块 {module_id}.{method} 拒绝处理：{str(err)}")
            return
        message = kwargs.get("message")
        if (
            isinstance(err, NotificationDeliveryError) and isinstance(message, Message)
            and message.delivery_kind == "task_result"
        ):
            self._report_task_delivery_failure(err, message, module_id, module_name, method)
            if kwargs.get("raise_exception"):
                raise err
            return
        if kwargs.get("raise_exception"):
            raise err
        logger.error(f"运行模块 {module_id}.{method} 出错：{str(err)}\n{traceback.format_exc()}")
        self.messagehelper.put(
            title=f"{module_name}运行失败",
            message=f"{module_id}.{method}：{str(err).strip() or type(err).__name__}",
            role="system",
            level="error",
        )
        self.eventmanager.send_event(
            EventType.SystemError,
            {
                "type": "module",
                "module_id": module_id,
                "module_name": module_name,
                "module_method": method,
                "error": str(err),
                "traceback": traceback.format_exc(),
            },
        )

    def _report_task_delivery_failure(
        self, error: NotificationDeliveryError, message: Message,
        module_id: str, module_name: str, method: str,
    ) -> None:
        """
        保留每次任务结果投递失败日志，相同连接、收件人、结果标题及原因在一天内提示一次。

        仅合并通知中心提示，不重新发送、不回退目标，也不广播任务执行错误。
        """
        logger.warning(f"定时任务结果投递失败：{module_id}.{method}：{error}")
        key = json.dumps([
            "task_delivery_failure", module_id, method, message.channel, message.source,
            message.delivery_connection, message.userid, message.task_recipient, message.title, str(error),
        ], ensure_ascii=False, default=str)
        self.messagehelper.put(
            title=f"{module_name}投递失败",
            message=f"{module_id}.{method}：{error}",
            role="system", level="warning", dedup_key=key, dedup_ttl=_TASK_DELIVERY_ERROR_TTL_SECONDS,
        )

    @staticmethod
    def __handle_rate_limit_error(
        err: RateLimitExceededException, source_type: str, source_id: str, method: str, **kwargs: Any
    ) -> None:
        """
        处理本地限流跳过，避免预期的限流状态进入系统错误告警。
        """
        if kwargs.get("raise_exception"):
            raise err
        logger.info(f"{source_type} {source_id}.{method} 已限流，跳过执行：{str(err)}")

    def run_module(
        self,
        method: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        运行包含该方法的所有模块，然后返回结果
        当kwargs包含命名参数raise_exception时，如模块方法抛出异常且raise_exception为True，则同步抛出异常

        :param method: 模块方法名称
        """
        return self._module_dispatcher.dispatch(method, *args, **kwargs)

    def run_module_strict(
        self,
        method: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        运行模块并传播 能力提供方 异常，供必须区分空结果与查询失败的能力使用。
        """
        return self._module_dispatcher.dispatch_strict(method, *args, **kwargs)

    def prepare_notification_parts(self, message: Message) -> None:
        """
        在收集清单的上下文中调用宿主通知提供方，不调用插件通知回调。
        """
        self.deliver_host_notification(message)

    def prepare_notification_plugins(self, message: Message) -> bool:
        """
        在宿主冻结清单前执行旧通知插件，保留有效返回值接管通知的既有语义。

        :param message: 插件可以原地修改的当前路由消息
        :return: 插件未接管通知时返回 True，继续宿主预检与发送
        :raises RuntimeError: 插件接管强制私聊却没有明确确认成功
        """
        result = self._module_dispatcher.execute_plugin_modules("post_message", None, message=message, strict_errors=True)
        handled = not self._module_dispatcher.is_valid_empty(result) and not isinstance(result, list)
        if handled and message.private_delivery and result is not True:
            raise RuntimeError("私聊投递没有提供方确认，未回退其他目标")
        return not handled

    def deliver_host_notification(self, message: Message) -> Any:
        """
        执行宿主通知提供方。旧插件回调由原派发单独触发。

        :param message: 本次路由的通知
        :return: 宿主提供方的聚合结果
        """
        return self._module_dispatcher.execute_system_modules("post_message", None, message=message, strict_errors=True)

    async def async_run_module(
        self,
        method: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        异步运行包含该方法的所有模块，然后返回结果
        当kwargs包含命名参数raise_exception时，如模块方法抛出异常且raise_exception为True，则同步抛出异常
        支持异步和同步方法的混合调用

        :param method: 模块方法名称
        """
        return await self._module_dispatcher.async_dispatch(
            method,
            *args,
            **kwargs,
        )

    def match_doubaninfo(
        self,
        name: str,
        imdbid: Optional[str] = None,
        mtype: Optional[MediaType] = None,
        year: Optional[str] = None,
        season: Optional[int] = None,
        raise_exception: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        搜索和匹配豆瓣信息

        :param name: 标题
        :param imdbid: IMDb 媒体标识
        :param mtype: 类型
        :param year: 年份
        :param season: 季
        :param raise_exception: 触发速率限制时是否抛出异常
        """
        return cast(Optional[dict[str, Any]], self.run_module(
            "match_doubaninfo",
            name=name,
            imdbid=imdbid,
            mtype=mtype,
            year=year,
            season=season,
            raise_exception=raise_exception,
        ))

    async def async_match_doubaninfo(
        self,
        name: str,
        imdbid: Optional[str] = None,
        mtype: Optional[MediaType] = None,
        year: Optional[str] = None,
        season: Optional[int] = None,
        raise_exception: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        搜索和匹配豆瓣信息（异步版本）

        :param name: 标题
        :param imdbid: IMDb 媒体标识
        :param mtype: 类型
        :param year: 年份
        :param season: 季
        :param raise_exception: 触发速率限制时是否抛出异常
        """
        return cast(Optional[dict[str, Any]], await self.async_run_module(
            "async_match_doubaninfo",
            name=name,
            imdbid=imdbid,
            mtype=mtype,
            year=year,
            season=season,
            raise_exception=raise_exception,
        ))

    def match_tmdbinfo(
        self,
        name: str = "",
        mtype: Optional[MediaType] = None,
        year: Optional[str] = None,
        season: Optional[int] = None,
        imdbid: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """
        搜索和匹配TMDB信息

        :param name: 标题，仅按 IMDb 标识精确匹配时可为空字符串
        :param mtype: 类型
        :param year: 年份
        :param season: 季
        :param imdbid: IMDb 媒体标识，旧模块可不接收
        """
        return cast(
            Optional[dict[str, Any]],
            self.run_module(
                "match_tmdbinfo",
                name=name,
                mtype=mtype,
                year=year,
                season=season,
                imdbid=imdbid,
            ),
        )

    async def async_match_tmdbinfo(
        self,
        name: str = "",
        mtype: Optional[MediaType] = None,
        year: Optional[str] = None,
        season: Optional[int] = None,
        imdbid: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """
        搜索和匹配TMDB信息（异步版本）

        :param name: 标题，仅按 IMDb 标识精确匹配时可为空字符串
        :param mtype: 类型
        :param year: 年份
        :param season: 季
        :param imdbid: IMDb 媒体标识，旧模块可不接收
        """
        return cast(
            Optional[dict[str, Any]],
            await self.async_run_module(
                "async_match_tmdbinfo",
                name=name,
                mtype=mtype,
                year=year,
                season=season,
                imdbid=imdbid,
            ),
        )

    def obtain_images(self, mediainfo: MediaInfo) -> Optional[MediaInfo]:
        """
        补充抓取媒体信息图片

        :param mediainfo:  识别的媒体信息
        :return: 更新后的媒体信息
        """
        if mediainfo and mediainfo.type == MediaType.MUSIC:
            return mediainfo
        return cast(Optional[MediaInfo], self.run_module("obtain_images", mediainfo=mediainfo))

    async def async_obtain_images(self, mediainfo: MediaInfo) -> Optional[MediaInfo]:
        """
        补充抓取媒体信息图片（异步版本）

        :param mediainfo:  识别的媒体信息
        :return: 更新后的媒体信息
        """
        if mediainfo and mediainfo.type == MediaType.MUSIC:
            return mediainfo
        return cast(Optional[MediaInfo], await self.async_run_module("async_obtain_images", mediainfo=mediainfo))

    def obtain_specific_image(
        self,
        mediaid: Union[str, int],
        mtype: MediaType,
        image_type: MediaImageType,
        image_prefix: Optional[str] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
    ) -> Optional[str]:
        """
        获取指定媒体信息图片，返回图片地址

        :param mediaid:     媒体ID
        :param mtype:       媒体类型
        :param image_type:  图片类型
        :param image_prefix: 图片前缀
        :param season:      季
        :param episode:     集
        """
        return cast(Optional[str], self.run_module(
            "obtain_specific_image",
            mediaid=mediaid,
            mtype=mtype,
            image_prefix=image_prefix,
            image_type=image_type,
            season=season,
            episode=episode,
        ))

    def douban_info(
        self,
        doubanid: str,
        mtype: Optional[MediaType] = None,
        raise_exception: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        获取豆瓣信息

        :param doubanid: 豆瓣ID
        :param mtype: 媒体类型
        :return: 豆瓣信息
        :param raise_exception: 触发速率限制时是否抛出异常
        """
        return cast(Optional[dict[str, Any]], self.run_module(
            "douban_info",
            doubanid=doubanid,
            mtype=mtype,
            raise_exception=raise_exception,
        ))

    async def async_douban_info(
        self,
        doubanid: str,
        mtype: Optional[MediaType] = None,
        raise_exception: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        获取豆瓣信息（异步版本）

        :param doubanid: 豆瓣ID
        :param mtype: 媒体类型
        :return: 豆瓣信息
        :param raise_exception: 触发速率限制时是否抛出异常
        """
        return cast(Optional[dict[str, Any]], await self.async_run_module(
            "async_douban_info",
            doubanid=doubanid,
            mtype=mtype,
            raise_exception=raise_exception,
        ))

    def tvdb_info(self, tvdbid: int) -> Optional[dict[str, Any]]:
        """
        获取TVDB信息

        :param tvdbid: TVDB 电视剧标识
        :return: TVDB信息
        """
        return cast(Optional[dict[str, Any]], self.run_module("tvdb_info", tvdbid=tvdbid))

    def tvdb_slug(self, tvdbid: int) -> Optional[str]:
        """
        获取TVDB剧集 slug（别名），用于构建 TheTvDb 直达链接。

        :param tvdbid: TVDB 电视剧标识
        :return: slug 字符串
        """
        return cast(Optional[str], self.run_module("tvdb_slug", tvdbid=tvdbid))

    def tmdb_info(self, tmdbid: int, mtype: MediaType, season: Optional[int] = None) -> Optional[dict[str, Any]]:
        """
        获取TMDB信息

        :param tmdbid: TMDB 媒体标识
        :param mtype:  媒体类型
        :param season: 季
        :return: TVDB信息
        """
        return cast(Optional[dict[str, Any]], self.run_module("tmdb_info", tmdbid=tmdbid, mtype=mtype, season=season))

    async def async_tmdb_info(self, tmdbid: int, mtype: MediaType, season: Optional[int] = None) -> Optional[dict[str, Any]]:
        """
        获取TMDB信息（异步版本）

        :param tmdbid: TMDB 媒体标识
        :param mtype:  媒体类型
        :param season: 季
        :return: TVDB信息
        """
        return cast(Optional[dict[str, Any]], await self.async_run_module("async_tmdb_info", tmdbid=tmdbid, mtype=mtype, season=season))

    def bangumi_info(self, bangumiid: int) -> Optional[dict[str, Any]]:
        """
        获取Bangumi信息

        :param bangumiid: Bangumi 条目标识
        :return: Bangumi信息
        """
        return cast(Optional[dict[str, Any]], self.run_module("bangumi_info", bangumiid=bangumiid))

    async def async_bangumi_info(self, bangumiid: int) -> Optional[dict[str, Any]]:
        """
        获取Bangumi信息（异步版本）

        :param bangumiid: Bangumi 条目标识
        :return: Bangumi信息
        """
        return cast(Optional[dict[str, Any]], await self.async_run_module("async_bangumi_info", bangumiid=bangumiid))

    def message_parser(self, source: str, body: Any, form: Any, args: Any) -> Optional[IncomingMessage]:
        """
        解析消息内容，返回字典，注意以下约定值：
        userid: 用户ID
        username: 用户名
        text: 内容

        :param source: 消息来源（渠道配置名称）
        :param body: 请求体
        :param form: 表单
        :param args: 参数
        :return: 消息渠道、消息内容
        """
        return cast(Optional[IncomingMessage], self.run_module("message_parser", source=source, body=body, form=form, args=args))

    def webhook_parser(self, body: Any, form: Any, args: Any) -> Optional[WebhookEventInfo]:
        """
        解析Webhook报文体

        :param body:  请求体
        :param form:  请求表单
        :param args:  请求参数
        :return: 字典，解析为消息时需要包含：title、text、image
        """
        return cast(Optional[WebhookEventInfo], self.run_module("webhook_parser", body=body, form=form, args=args))

    def search_medias(
        self, meta: MetaBase, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[MediaInfo]]:
        """
        搜索媒体信息

        :param meta:  识别的元数据
        :param media_source: 请求级搜索数据源
        :return: 媒体信息列表
        """
        return cast(Optional[List[MediaInfo]], self.run_module("search_medias", meta=meta, media_source=media_source))

    async def async_search_medias(
        self, meta: MetaBase, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[MediaInfo]]:
        """
        搜索媒体信息（异步版本）

        :param meta:  识别的元数据
        :param media_source: 请求级搜索数据源
        :return: 媒体信息列表
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_search_medias", meta=meta, media_source=media_source))

    def search_persons(
        self, name: str, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[Union[MediaPerson, MusicArtistInfo]]]:
        """
        搜索影视人物和音乐艺术家

        :param name:  人物或艺术家名称
        :param media_source: 请求级搜索数据源
        :return: 影视人物或音乐艺术家信息列表
        """
        return cast(Optional[List[Union[MediaPerson, MusicArtistInfo]]], self.run_module("search_persons", name=name, media_source=media_source))

    async def async_search_persons(
        self, name: str, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[Union[MediaPerson, MusicArtistInfo]]]:
        """
        搜索影视人物和音乐艺术家（异步版本）

        :param name:  人物或艺术家名称
        :param media_source: 请求级搜索数据源
        :return: 影视人物或音乐艺术家信息列表
        """
        return cast(Optional[List[Union[MediaPerson, MusicArtistInfo]]], await self.async_run_module("async_search_persons", name=name, media_source=media_source))

    def search_collections(
        self, name: str, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[MediaInfo]]:
        """
        搜索集合信息

        :param name:  集合名称
        :param media_source: 请求级搜索数据源
        :return: 合集信息列表
        """
        return cast(Optional[List[MediaInfo]], self.run_module("search_collections", name=name, media_source=media_source))

    async def async_search_collections(
        self, name: str, media_source: Optional[MediaSourceSelection] = None
    ) -> Optional[List[MediaInfo]]:
        """
        搜索集合信息（异步版本）

        :param name:  集合名称
        :param media_source: 请求级搜索数据源
        :return: 合集信息列表
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_search_collections", name=name, media_source=media_source))

    def get_search_page_size(
        self,
        site: dict[str, Any],
        keyword: Optional[str] = None,
    ) -> Optional[int]:
        """
        获取站点搜索单页容量；返回 None 表示当前搜索入口不支持可靠翻页。
        """
        return cast(Optional[int], self.run_module("get_search_page_size", site=site, keyword=keyword))

    def search_torrents(
        self,
        site: dict[str, Any],
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        搜索一个站点的种子资源

        :param site:  站点
        :param keyword:  搜索关键词
        :param mtype:  媒体类型
        :param page:  页码
        :reutrn: 资源列表
        """
        return cast(List[TorrentInfo], self.run_module("search_torrents", site=site, keyword=keyword, mtype=mtype, page=page))

    def search_plugin_torrents(
        self,
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        仅搜索插件提供的资源源，避免依赖或重复绑定站点索引器。
        """
        return (
            self._module_dispatcher.execute_plugin_modules(
                "search_torrents", None, site={}, keyword=keyword, mtype=mtype, page=page
            )
            or []
        )

    def search_site_torrents(
        self,
        site: dict[str, Any],
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        仅搜索指定站点索引器；插件资源源由搜索链统一调用一次。
        """
        return (
            self._module_dispatcher.execute_system_modules(
                "search_torrents", None, site=site, keyword=keyword, mtype=mtype, page=page
            )
            or []
        )

    def search_subtitles(
        self,
        site: dict[str, Any],
        keyword: str,
        page: Optional[int] = 0,
    ) -> List[SubtitleInfo]:
        """
        搜索一个站点的字幕资源。

        :param site: 站点
        :param keyword: 搜索关键词
        :param page: 页码
        :return: 字幕列表
        """
        return cast(List[SubtitleInfo], self.run_module("search_subtitles", site=site, keyword=keyword, page=page))

    async def async_search_torrents(
        self,
        site: dict[str, Any],
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        异步搜索一个站点的种子资源

        :param site:  站点
        :param keyword:  搜索关键词
        :param mtype:  媒体类型
        :param page:  页码
        :reutrn: 资源列表
        """
        return cast(List[TorrentInfo], await self.async_run_module("async_search_torrents", site=site, keyword=keyword, mtype=mtype, page=page))

    async def async_search_plugin_torrents(
        self,
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        异步搜索插件提供的资源源。
        """
        return (
            await self._module_dispatcher.async_execute_plugin_modules(
                "async_search_torrents", None, site={}, keyword=keyword, mtype=mtype, page=page
            )
            or []
        )

    async def async_search_site_torrents(
        self,
        site: dict[str, Any],
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: Optional[int] = 0,
    ) -> List[TorrentInfo]:
        """
        异步搜索指定站点索引器。
        """
        return (
            await self._module_dispatcher.async_execute_system_modules(
                "async_search_torrents", None, site=site, keyword=keyword, mtype=mtype, page=page
            )
            or []
        )

    async def async_search_subtitles(
        self,
        site: dict[str, Any],
        keyword: str,
        page: Optional[int] = 0,
    ) -> List[SubtitleInfo]:
        """
        异步搜索一个站点的字幕资源。

        :param site: 站点
        :param keyword: 搜索关键词
        :param page: 页码
        :return: 字幕列表
        """
        return cast(List[SubtitleInfo], await self.async_run_module("async_search_subtitles", site=site, keyword=keyword, page=page))

    def refresh_torrents(
        self,
        site: dict[str, Any],
        keyword: Optional[str] = None,
        cat: Optional[str] = None,
        page: Optional[int] = 0,
        mtype: Optional[MediaType] = None,
    ) -> List[TorrentInfo]:
        """
        获取站点最新一页的种子，多个站点需要多线程处理

        :param site:  站点
        :param keyword:  标题
        :param cat:  分类
        :param page:  页码
        :param mtype: 媒体类型
        :reutrn: 种子资源列表
        """
        return cast(List[TorrentInfo], self.run_module("refresh_torrents", site=site, keyword=keyword, cat=cat, page=page, mtype=mtype))

    async def async_refresh_torrents(
        self,
        site: dict[str, Any],
        keyword: Optional[str] = None,
        cat: Optional[str] = None,
        page: Optional[int] = 0,
        mtype: Optional[MediaType] = None,
    ) -> List[TorrentInfo]:
        """
        异步获取站点最新一页的种子，多个站点需要多线程处理

        :param site:  站点
        :param keyword:  标题
        :param cat:  分类
        :param page:  页码
        :param mtype: 媒体类型
        :reutrn: 种子资源列表
        """
        return cast(List[TorrentInfo], await self.async_run_module(
            "async_refresh_torrents", site=site, keyword=keyword, cat=cat, page=page, mtype=mtype
        ))

    def filter_torrents(
        self,
        rule_groups: List[str],
        torrent_list: List[TorrentInfo],
        mediainfo: Optional[Union[MediaInfo, MusicInfo]] = None,
    ) -> List[TorrentInfo]:
        """
        过滤种子资源

        :param rule_groups:  过滤规则组名称列表
        :param torrent_list:  资源列表
        :param mediainfo:  识别的媒体信息
        :return: 过滤后的资源列表，添加资源优先级
        """
        return cast(List[TorrentInfo], self.run_module(
            "filter_torrents",
            rule_groups=rule_groups,
            torrent_list=torrent_list,
            mediainfo=mediainfo,
        ))

    def download(
        self,
        content: Union[Path, str, bytes],
        download_dir: Path,
        cookie: Optional[str],
        episodes: Optional[Set[int]] = None,
        category: Optional[str] = None,
        label: Optional[str] = None,
        downloader: Optional[str] = None,
        custom_words: Optional[str] = None,
        episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
        confirmed_selection: Optional[torrent_rules.ConfirmedSelection] = None,
        user_specified: bool = False,
    ) -> Optional[Tuple[Optional[str], Optional[str], Optional[str], str]]:
        """
        根据种子文件，选择并添加下载任务

        :param content:  种子文件地址或者磁力链接或者种子内容
        :param download_dir:  下载目录
        :param cookie: 下载种子所需的站点 Cookie
        :param episodes:  需要下载的集数
        :param category:  种子分类
        :param label:  标签
        :param downloader:  下载器
        :param custom_words: 来源识别词，选集须与订阅解析采用相同规则
        :param episode_selection: 目标季与已确认的原始集号对应关系，旧模块可不接收
        :param confirmed_selection: MP 此前在同一种子上确认选中过的文件（按下载器分开），用于识别被别人取消的文件；
            None 表示没有下载历史，旧模块可不接收
        :param user_specified: 用户明确指定了这个种子：同一 hash 已存在时重新选中被取消的目标，任务已暂停且目标
            未下完时恢复任务；旧模块可不接收
        :return: 下载器名称、种子Hash、种子文件布局、错误原因
        """
        return cast(Optional[Tuple[Optional[str], Optional[str], Optional[str], str]], self.run_module(
            "download",
            content=content,
            download_dir=download_dir,
            cookie=cookie,
            episodes=episodes,
            category=category,
            label=label,
            downloader=downloader,
            custom_words=custom_words,
            episode_selection=episode_selection,
            confirmed_selection=confirmed_selection,
            user_specified=user_specified,
        ))

    def confirm_pending_download(
        self,
        hashes: List[str],
        downloader: Optional[str] = None,
        episodes: Optional[Set[int]] = None,
        custom_words: Optional[str] = None,
        episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
        confirmed_selection: Optional[torrent_rules.ConfirmedSelection] = None,
        user_specified: bool = False,
    ) -> Optional[PendingDownloadCheckResult]:
        """
        按已知种子哈希向下载器核对一笔已受理但尚未确认的下载提交，并在任务可见后完成必要收尾。

        :param hashes: 由种子内容解析出的已知小写 v1/v2 哈希列表
        :param downloader: 受理或请求指向的下载器名称；省略时核对默认下载器
        :param episodes: 本次提交的目标集数集合；非空时在任务出现后补做选集或已有任务核验
        :param custom_words: 来源识别词，用于与首次提交保持一致的选集解析
        :param episode_selection: 冻结的目标季与季集映射
        :param confirmed_selection: MP 此前在同一种子上确认选中过的文件记录
        :param user_specified: 是否为用户明确指定的种子
        :return: 下载器核对结果；不支持该能力的第三方下载器返回 None
        """
        return cast(Optional[PendingDownloadCheckResult], self.run_module(
            "confirm_pending_download",
            hashes=hashes,
            downloader=downloader,
            episodes=episodes,
            custom_words=custom_words,
            episode_selection=episode_selection,
            confirmed_selection=confirmed_selection,
            user_specified=user_specified,
        ))

    def download_added(
        self,
        context: Context,
        download_dir: Path,
        torrent_content: Optional[Union[str, bytes]] = None,
    ) -> None:
        """
        添加下载任务成功后的模块附加处理分发，站点字幕下载由 DownloadChain 另行编排

        :param context:  上下文，包括识别信息、媒体信息、种子信息
        :param download_dir:  下载目录
        :param torrent_content: 种子内容，如果有则直接使用该内容，否则从 context 中获取种子文件路径
        :return: None，该方法可被多个模块同时处理
        """
        return cast(None, self.run_module(
            "download_added",
            context=context,
            torrent_content=torrent_content,
            download_dir=download_dir,
        ))

    def list_torrents(
        self,
        status: Optional[TorrentStatus] = None,
        hashs: Optional[Union[list[str], str]] = None,
        downloader: Optional[str] = None,
        include_all_tags: bool = False,
    ) -> Optional[List[DownloaderTorrent]]:
        """
        获取下载器种子列表

        :param status:  种子状态
        :param hashs:  种子Hash
        :param downloader:  下载器
        :param include_all_tags:  是否包含未打内置标签的下载任务
        :return: 下载器中符合状态的种子列表
        """
        return cast(Optional[List[DownloaderTorrent]], self.run_module(
            "list_torrents",
            status=status,
            hashs=hashs,
            downloader=downloader,
            include_all_tags=include_all_tags,
        ))

    def transfer(
        self,
        fileitem: FileItem,
        meta: MetaBase,
        mediainfo: Union[MediaInfo, MusicInfo],
        target_directory: Optional[TransferDirectoryConf] = None,
        target_storage: Optional[str] = None,
        target_path: Optional[Path] = None,
        transfer_type: Optional[str] = None,
        scrape: Optional[bool] = None,
        library_type_folder: Optional[bool] = None,
        library_category_folder: Optional[bool] = None,
        episodes_info: Optional[List[TmdbEpisode]] = None,
        source_oper: Optional[object] = None,
        target_oper: Optional[object] = None,
        preview: bool = False,
    ) -> Optional[TransferInfo]:
        """
        通过启动组合根注入的标准持久化命令执行旧整理接口。

        :param fileitem:  文件信息
        :param meta: 预识别的元数据
        :param mediainfo:  识别的媒体信息
        :param target_directory:  目标目录配置
        :param target_storage:  目标存储
        :param target_path:  目标路径
        :param transfer_type:  转移模式
        :param scrape: 是否刮削元数据
        :param library_type_folder: 是否按类型创建目录
        :param library_category_folder: 是否按类别创建目录
        :param episodes_info: 当前季的全部集信息
        :param source_oper:  源存储操作类
        :param target_oper:  目标存储操作类
        :param preview: 是否仅预览，不执行实际转移
        :return: 整理结果，包含源文件、目标文件及执行说明；具体失败或空结果遵循注入命令的契约
        """
        if self._legacy_transfer_command is None:
            raise RuntimeError("旧整理兼容命令尚未由启动组合根配置")
        return cast(Optional[TransferInfo], self._legacy_transfer_command(
            fileitem=fileitem,
            meta=meta,
            mediainfo=mediainfo,
            target_directory=target_directory,
            target_path=target_path,
            target_storage=target_storage,
            transfer_type=transfer_type,
            scrape=scrape,
            library_type_folder=library_type_folder,
            library_category_folder=library_category_folder,
            episodes_info=episodes_info,
            source_oper=source_oper,
            target_oper=target_oper,
            preview=preview,
        ))

    def plan_transfer(
        self,
        fileitem: FileItem,
        meta: MetaBase,
        mediainfo: Union[MediaInfo, MusicInfo],
        target_directory: Optional[TransferDirectoryConf] = None,
        target_storage: Optional[str] = None,
        target_path: Optional[Path] = None,
        transfer_type: Optional[str] = None,
        scrape: Optional[bool] = None,
        library_type_folder: Optional[bool] = None,
        library_category_folder: Optional[bool] = None,
        episodes_info: Optional[List[TmdbEpisode]] = None,
        source_oper: Any = None,
        preview: bool = False,
        planning_input: Optional[TransferPlanningInput] = None,
    ) -> Optional[TransferPlanCheckpoint]:
        """
        调用文件管理模块生成无文件写入的冻结整理计划。
        """
        return cast(
            "Optional[TransferPlanCheckpoint]",
            self.run_module_strict(
                "plan_transfer",
                fileitem=fileitem,
                meta=meta,
                mediainfo=mediainfo,
                target_directory=target_directory,
                target_path=target_path,
                target_storage=target_storage,
                transfer_type=transfer_type,
                scrape=scrape,
                library_type_folder=library_type_folder,
                library_category_folder=library_category_folder,
                episodes_info=episodes_info,
                source_oper=source_oper,
                preview=preview,
                planning_input=planning_input,
            ),
        )

    def execute_transfer_plan(
        self,
        checkpoint: TransferPlanCheckpoint,
        *,
        meta: MetaBase,
        mediainfo: Union[MediaInfo, MusicInfo],
        source_oper: Any = None,
        target_oper: Any = None,
        cleanup_media_file: Optional[Callable[[FileItem], bool]] = None,
    ) -> Optional[TransferInfo]:
        """
        调用文件管理模块执行已冻结计划，并注入统一安全删除能力。
        """
        return cast(
            Optional[TransferInfo],
            self.run_module(
                "execute_transfer_plan",
                checkpoint=checkpoint,
                meta=meta,
                mediainfo=mediainfo,
                source_oper=source_oper,
                target_oper=target_oper,
                cleanup_media_file=cleanup_media_file,
            ),
        )

    def transfer_completed(self, hashs: str, downloader: Optional[str] = None) -> None:
        """
        下载器转移完成后的处理（内置下载器写入"已整理"标签）。

        与订阅追加文件等同一任务上的读写按 hash 互斥，见 ``_hold_task_locks``。

        :param hashs:  种子Hash
        :param downloader:  下载器
        """
        with self._hold_task_locks(hashs):
            return cast(None, self.run_module("transfer_completed", hashs=hashs, downloader=downloader))

    def remove_torrents(
        self,
        hashs: Union[str, list[str]],
        delete_file: bool = True,
        downloader: Optional[str] = None,
    ) -> bool:
        """
        删除下载器种子

        与订阅追加文件等同一任务上的读写按 hash 互斥，见 ``_hold_task_locks``：订阅刚受理的追加
        不会和删除交错，删除后下载链也不会把已删除的任务记成已受理。

        :param hashs:  种子Hash
        :param delete_file: 是否删除文件
        :param downloader:  下载器
        :return: 下载器模块报告的操作结果，成功时为 True
        """
        with self._hold_task_locks(hashs):
            return cast(bool, self.run_module(
                "remove_torrents",
                hashs=hashs,
                delete_file=delete_file,
                downloader=downloader,
            ))

    @staticmethod
    def _hold_task_locks(hashs: Union[str, list[str]]) -> AbstractContextManager[None]:
        """
        持有指定下载任务的按 hash 互斥锁，见 ``app.runtime.locks.downloader_task_locks``。

        下载链在同一季包上追加文件时，"读取任务状态 → 追加选择 → 写下载历史"整段持有同一把锁；
        这里让 MP 进程内其他改动同一任务的入口（暂停/开始、改标签、改属性、删除、写已整理标签）与之
        串行：例如用户刚点了暂停，订阅不会凭暂停前读到的"运行中"往任务里追加文件并记成已下载；
        Transmission 只能整体覆盖标签，两个流程交错写标签时后写的会覆盖先写的。锁可重入，
        已持有锁的流程（例如整理链移动模式删除）再调用这些方法不会死锁。

        :param hashs: 种子 hash 或 hash 列表
        :return: 上下文管理器，退出时释放锁
        """
        return downloader_task_locks.hold([hashs] if isinstance(hashs, str) else hashs)

    def start_torrents(self, hashs: Union[list[str], str], downloader: Optional[str] = None) -> bool:
        """
        开始下载

        与订阅追加文件等同一任务上的读写按 hash 互斥，见 ``_hold_task_locks``。

        :param hashs:  种子Hash
        :param downloader:  下载器
        :return: 下载器模块报告的操作结果，成功时为 True
        """
        with self._hold_task_locks(hashs):
            return cast(bool, self.run_module("start_torrents", hashs=hashs, downloader=downloader))

    def stop_torrents(self, hashs: Union[list[str], str], downloader: Optional[str] = None) -> bool:
        """
        停止下载

        暂停的任务目标没下完时，订阅不会恢复它，也不会往里追加文件，而是改用其他资源
        （见 ``app.domain.torrent.decide_existing_task``）。与订阅追加文件等同一任务上的读写按 hash 互斥，
        见 ``_hold_task_locks``。

        :param hashs:  种子Hash
        :param downloader:  下载器
        :return: 下载器模块报告的操作结果，成功时为 True
        """
        with self._hold_task_locks(hashs):
            return cast(bool, self.run_module("stop_torrents", hashs=hashs, downloader=downloader))

    def set_torrents_tag(self, hashs: Union[list[str], str], tags: list[str], downloader: Optional[str] = None) -> bool:
        """
        设置种子标签

        与订阅追加文件等同一任务上的读写按 hash 互斥，见 ``_hold_task_locks``。

        :param hashs:  种子Hash
        :param tags:  标签列表
        :param downloader:  下载器
        :return: 下载器模块报告的操作结果，成功时为 True
        """
        with self._hold_task_locks(hashs):
            return cast(bool, self.run_module("set_torrents_tag", hashs=hashs, tags=tags, downloader=downloader))

    def update_torrent(
        self,
        hash_string: str,
        downloader: Optional[str] = None,
        download_limit: Optional[float] = None,
        upload_limit: Optional[float] = None,
        tracker_list: Optional[list[str]] = None,
        save_path: Optional[str] = None,
        category: Optional[str] = None,
        ratio_limit: Optional[float] = None,
        seeding_time_limit: Optional[int] = None,
    ) -> Optional[Dict[str, bool]]:
        """
        修改下载任务属性。

        :param hash_string: 种子Hash
        :param downloader: 下载器
        :param download_limit: 下载限速，单位 KB/s
        :param upload_limit: 上传限速，单位 KB/s
        :param tracker_list: Tracker URL列表
        :param save_path: 保存目录
        :param category: 分类
        :param ratio_limit: 分享率限制
        :param seeding_time_limit: 做种时间限制，单位分钟
        :return: 各项修改结果

        与订阅追加文件等同一任务上的读写按 hash 互斥，见 ``_hold_task_locks``。
        """
        with self._hold_task_locks(hash_string):
            return cast(Optional[Dict[str, bool]], self.run_module(
                "update_torrent",
                hash_string=hash_string,
                downloader=downloader,
                download_limit=download_limit,
                upload_limit=upload_limit,
                tracker_list=tracker_list,
                save_path=save_path,
                category=category,
                ratio_limit=ratio_limit,
                seeding_time_limit=seeding_time_limit,
            ))

    def get_torrent_trackers(
        self,
        hash_string: str,
        downloader: Optional[str] = None,
    ) -> Optional[Dict[str, List[str]]]:
        """
        查询下载任务Tracker列表。

        :param hash_string: 种子Hash
        :param downloader: 下载器
        :return: 下载器名称到Tracker列表的映射
        """
        return cast(Optional[Dict[str, List[str]]], self.run_module(
            "get_torrent_trackers",
            hash_string=hash_string,
            downloader=downloader,
        ))

    def torrent_files(self, tid: str, downloader: Optional[str] = None) -> Optional[List[DownloaderFile]]:
        """
        获取种子文件

        :param tid:  种子Hash
        :param downloader:  下载器
        :return: 与下载器 SDK 解耦的统一文件项列表
        """
        return cast(Optional[List[DownloaderFile]], self.run_module("torrent_files", tid=tid, downloader=downloader))

    def media_exists(
        self,
        mediainfo: Union[MediaInfo, MusicInfo],
        itemid: Optional[str] = None,
        server: Optional[str] = None,
        *,
        query: Optional[MediaServerQueryOptions] = None,
        raise_on_query_failure: bool = False,
    ) -> Optional[ExistMediaInfo]:
        """
        判断媒体文件是否存在

        :param mediainfo:  识别的媒体信息
        :param itemid:  媒体服务器ItemID
        :param server:  媒体服务器
        :param query: 可选查询内容投影，省略时保留原有请求和返回内容
        :param raise_on_query_failure: 剧集查询失败时抛 MediaServerQueryError 而不是返回 None；
            默认 False 保持既有行为。严格口径必须走严格分发，否则分发器会吞掉提供方异常。
            仅电视剧服务能区分查询失败与未找到；电影/音乐服务不受该参数影响
        :return: 如不存在返回None，存在时返回信息，包括每季已存在所有集{type: movie/tv, seasons: {season: [episodes]}}
        :raises MediaServerQueryError: 剧集查询失败且 raise_on_query_failure 为 True 时
        """
        kwargs: Dict[str, Any] = {
            "mediainfo": mediainfo,
            "itemid": itemid,
            "server": server,
            **({"query": query} if query is not None else {}),
            "raise_on_query_failure": raise_on_query_failure,
        }
        if server == LOCAL_MEDIA_SERVER:
            # 保留服务名的成员查重只交给宿主，禁止同名外部服务或插件替代授权结果。
            kwargs["_host_module"] = "LocalMediaModule"
        # 严格口径与宽松口径分别走字面调度调用：宽松分发会吞掉提供方异常，
        # 严格分发必须走 run_module_strict；字面调用同时保持架构基线对调度点的记录
        if raise_on_query_failure:
            return cast(Optional[ExistMediaInfo], self.run_module_strict("media_exists", **kwargs))
        return cast(Optional[ExistMediaInfo], self.run_module("media_exists", **kwargs))

    def media_files(self, mediainfo: MediaInfo) -> Optional[List[FileItem]]:
        """
        获取媒体文件清单

        :param mediainfo:  识别的媒体信息
        :return: 媒体文件列表
        """
        return cast(Optional[List[FileItem]], self.run_module("media_files", mediainfo=mediainfo))

    def metadata_img(
        self,
        mediainfo: MediaInfo,
        season: Optional[int] = None,
        episode: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """
        获取图片名称和url

        :param mediainfo: 媒体信息
        :param season: 季号
        :param episode: 集号
        """
        return cast(Optional[dict[str, Any]], self.run_module("metadata_img", mediainfo=mediainfo, season=season, episode=episode))

    def register_commands(self, commands: Dict[str, dict[str, Any]]) -> None:
        """
        注册菜单命令
        """
        self.run_module("register_commands", commands=commands)

    def scheduler_job(self) -> None:
        """
        定时任务，每10分钟调用一次，模块实现该接口以实现定时服务
        """
        self.run_module("scheduler_job")

    def clear_cache(self) -> None:
        """
        清理缓存，模块实现该接口响应清理缓存事件
        """
        self.run_module("clear_cache")
