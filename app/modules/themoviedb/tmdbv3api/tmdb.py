# -*- coding: utf-8 -*-

import asyncio
import logging
import time
from copy import deepcopy
from datetime import datetime

import requests
import requests.exceptions

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.runtime.cache import async_fresh, cached, fresh
from app.runtime.settings import get_runtime_setting

from .exceptions import TMDbConnectionError, TMDbException

logger = logging.getLogger(__name__)

# 单次重试前的退避等待时间（秒）。NAS+FUSE网盘等环境下TMDB连接的失败大多是数秒内
# 可自愈的瞬时抖动，零间隔重试（或异步完全不重试）基本无法穿越这类抖动窗口；
# 识别链路是同步阻塞调用，1-3秒的等待可接受，超出3秒则会让识别耗时明显变长，
# 故取区间内的经验值。
RETRY_BACKOFF_SECONDS = 2


def _is_search_url(url: str) -> bool:
    """判断请求是否为 TMDB 搜索接口。"""
    return "/search/" in str(url).lower()


def _is_business_failure_snapshot(snapshot) -> bool:
    """
    判断响应快照是否为TMDB业务失败（success=false，如404/限流/服务端错误的合法JSON）。

    这类响应若入缓存会把瞬时失败固化整个TTL周期（如12小时），期间同key请求
    直接命中失败快照；跳过缓存让下次请求重新确认。真正的负缓存（条目确认
    不存在）由上层 TmdbCache 负责，request 层不做失败记忆。
    """
    if not isinstance(snapshot, dict):
        return False
    json_data = snapshot.get("json")
    return isinstance(json_data, dict) and json_data.get("success") is False


def _is_empty_result_snapshot(snapshot) -> bool:
    """
    判断响应快照是否为空结果（列表/搜索类接口的 results 为空列表）。

    这类快照结构合法但无业务内容，常由代理瞬时故障产生；不能靠 skip_none/skip_empty
    识别（快照本身是非空字典），需单独谓词判定后按 get_runtime_setting('EMPTY_RESULT_CACHE_TTL')
    短 TTL 缓存。详情类接口无 results 字段，不属于空结果。
    """
    if not isinstance(snapshot, dict):
        return False
    json_data = snapshot.get("json")
    if not isinstance(json_data, dict):
        return False
    results = json_data.get("results")
    return isinstance(results, list) and not results


class TMDb(object):
    """封装 TMDB 请求、响应缓存及有界的连接和限流重试。"""

    _RESPONSE_SNAPSHOT_MARKER = "__mp_tmdb_response_snapshot__"

    def __init__(self, session=None, language=None):
        self._api_key = get_runtime_setting('TMDB_API_KEY')
        self._language = language or get_runtime_setting('TMDB_LOCALE') or "en-US"
        self._session_id = None
        self._session = session
        self._wait_on_rate_limit = True
        self._proxies = get_runtime_setting('PROXY')
        self._domain = get_runtime_setting('TMDB_API_DOMAIN')
        self._page = None
        self._total_results = None
        self._total_pages = None

        self._owns_session = session is None
        self._init_session(session=session)

        # TMDB 在部分代理和运营商链路下的 HTTP/2 长连接偶发卡死，识别路径优先保证稳定性。
        self._async_req = AsyncRequestUtils(
            ua=get_runtime_setting('NORMAL_USER_AGENT'),
            proxies=self.proxies,
            http2=False,
        )

        self._remaining = 40
        self._reset = None
        self._timeout = 15

    def _init_session(self, session=None):
        """
        初始化同步请求会话。
        """
        self._session = session or requests.Session()
        self._req = RequestUtils(
            ua=get_runtime_setting('NORMAL_USER_AGENT'),
            session=self._session,
            proxies=self.proxies,
        )

    def _reset_owned_session(self):
        """
        重建当前实例自持有的同步请求会话。
        """
        if not self._owns_session:
            return
        if self._session:
            try:
                self._session.close()
            except Exception as err:
                logger.debug(f"关闭TMDB同步会话失败：{err!r}")
        self._init_session()

    @property
    def page(self):
        return self._page

    @property
    def total_results(self):
        return self._total_results

    @property
    def total_pages(self):
        return self._total_pages

    @property
    def api_key(self):
        return self._api_key

    @property
    def domain(self):
        return self._domain

    @property
    def proxies(self):
        return self._proxies

    @proxies.setter
    def proxies(self, proxies):
        self._proxies = proxies

    @api_key.setter
    def api_key(self, api_key):
        self._api_key = str(api_key)

    @domain.setter
    def domain(self, domain):
        self._domain = str(domain)

    @property
    def language(self):
        return self._language

    @language.setter
    def language(self, language):
        self._language = language

    @property
    def has_session(self):
        return True if self._session_id else False

    @property
    def session_id(self):
        if not self._session_id:
            raise TMDbException("Must Authenticate to create a session run Authentication(username, password)")
        return self._session_id

    @session_id.setter
    def session_id(self, session_id):
        self._session_id = session_id

    @property
    def wait_on_rate_limit(self):
        return self._wait_on_rate_limit

    @wait_on_rate_limit.setter
    def wait_on_rate_limit(self, wait_on_rate_limit):
        self._wait_on_rate_limit = bool(wait_on_rate_limit)

    @cached(maxsize=get_runtime_setting('CONF').tmdb, ttl=get_runtime_setting('CONF').meta, skip_none=True,
            skip_if=_is_business_failure_snapshot,
            empty_ttl=get_runtime_setting('EMPTY_RESULT_CACHE_TTL'), empty_if=_is_empty_result_snapshot)
    def request(self, method, url, data, json, **kwargs):
        req = self._request_once(method, url, data, json)
        if req is None and method == "GET" and self._owns_session:
            logger.debug(f"TMDB同步请求失败，等待{RETRY_BACKOFF_SECONDS}秒后重建会话重试一次")
            # 同步阻塞识别链线程；1-3秒的退避等待可接受，能显著提升对瞬时抖动的容错，
            # 详见模块级常量 RETRY_BACKOFF_SECONDS 的说明。
            time.sleep(RETRY_BACKOFF_SECONDS)
            self._reset_owned_session()
            req = self._request_once(method, url, data, json)
        if req is None:
            # 抛出更具体的连接异常子类，供上层（如TMDB详情查询）区分"网络故障"
            # 与"TMDB业务层明确返回的错误"（如404条目不存在），两者不能混为一谈。
            raise TMDbConnectionError("无法连接TheMovieDb，请检查网络连接！")
        snapshot = self._snapshot_response(req)
        if method == "GET" and _is_search_url(url) and _is_empty_result_snapshot(snapshot):
            logger.debug(f"TMDB搜索返回空结果，等待{RETRY_BACKOFF_SECONDS}秒后重试一次")
            time.sleep(RETRY_BACKOFF_SECONDS)
            retry_req = self._request_once(method, url, data, json)
            if retry_req is not None:
                snapshot = self._snapshot_response(retry_req)
        return snapshot

    def _request_once(self, method, url, data, json):
        """
        执行一次TMDB同步请求，调用方负责决定是否重建会话后重试。
        """
        if method == "GET":
            return self._req.get_res(url, params=data, json=json)
        return self._req.post_res(url, data=data, json=json)

    @cached(maxsize=get_runtime_setting('CONF').tmdb, ttl=get_runtime_setting('CONF').meta, skip_none=True,
            skip_if=_is_business_failure_snapshot,
            empty_ttl=get_runtime_setting('EMPTY_RESULT_CACHE_TTL'), empty_if=_is_empty_result_snapshot)
    async def async_request(self, method, url, data, json, **kwargs):
        req = await self._async_request_once(method, url, data, json)
        if req is None:
            logger.debug(f"TMDB异步请求失败，等待{RETRY_BACKOFF_SECONDS}秒后重试一次")
            # 异步会话（AsyncRequestUtils）不像同步会话那样支持按需重建，
            # 这里退化为原会话上的纯重试，同样以退避等待应对瞬时抖动。
            await asyncio.sleep(RETRY_BACKOFF_SECONDS)
            req = await self._async_request_once(method, url, data, json)
        if req is None:
            raise TMDbConnectionError("无法连接TheMovieDb，请检查网络连接！")
        snapshot = self._snapshot_response(req)
        if method == "GET" and _is_search_url(url) and _is_empty_result_snapshot(snapshot):
            logger.debug(f"TMDB搜索返回空结果，等待{RETRY_BACKOFF_SECONDS}秒后重试一次")
            await asyncio.sleep(RETRY_BACKOFF_SECONDS)
            retry_req = await self._async_request_once(method, url, data, json)
            if retry_req is not None:
                snapshot = self._snapshot_response(retry_req)
        return snapshot

    async def _async_request_once(self, method, url, data, json):
        """
        执行一次TMDB异步请求，调用方负责决定是否重试。
        """
        if method == "GET":
            return await self._async_req.get_res(url, params=data, json=json)
        return await self._async_req.post_res(url, data=data, json=json)

    @classmethod
    def _snapshot_response(cls, response):
        """
        生成可缓存的响应快照，并在入缓存前拦截明显异常的TMDB响应结构。
        """
        json_data = cls._decode_response_json(response)
        cls._validate_json_response(json_data)
        # Redis 不能稳定序列化 requests/httpx 响应对象，缓存里只保留当前流程会用到的数据。
        return {
            cls._RESPONSE_SNAPSHOT_MARKER: True,
            "headers": dict(response.headers.items()),
            "json": json_data,
        }

    @classmethod
    def _get_response_headers(cls, response):
        if isinstance(response, dict) and response.get(cls._RESPONSE_SNAPSHOT_MARKER):
            return response.get("headers") or {}
        return response.headers

    @classmethod
    def _get_response_json(cls, response):
        if isinstance(response, dict) and response.get(cls._RESPONSE_SNAPSHOT_MARKER):
            # 调用方会补充 media_type 等字段，缓存快照必须隔离这些原地修改。
            return deepcopy(response.get("json"))
        return cls._decode_response_json(response)

    @classmethod
    def _decode_response_json(cls, response):
        """
        解析TMDB响应JSON，并把空响应、代理错误页或错误编码的响应统一转换为TMDB异常。
        """
        try:
            return response.json()
        except (ValueError, UnicodeDecodeError) as err:
            raise TMDbException(cls._build_invalid_json_message(response, err)) from err

    @staticmethod
    def _get_header_value(headers, name):
        """
        从不同响应头对象中按大小写兼容读取指定响应头。
        """
        try:
            value = headers.get(name)
        except AttributeError:
            return None
        if value is not None:
            return value

        lower_name = name.lower()
        try:
            for header_name, header_value in headers.items():
                if str(header_name).lower() == lower_name:
                    return header_value
        except AttributeError:
            return None
        return None

    @classmethod
    def _build_invalid_json_message(cls, response, parse_error: Exception = None):
        """
        生成非JSON响应的诊断信息，避免日志只保留JSONDecodeError文本。
        """
        status_code = getattr(response, "status_code", None)
        headers = getattr(response, "headers", {}) or {}
        content_type = cls._get_header_value(headers, "Content-Type")
        is_encoding_error = isinstance(parse_error, UnicodeDecodeError)

        # 编码错误或压缩字节时响应体是乱码，打印内容只会污染日志。
        content_encoding = cls._get_header_value(headers, "Content-Encoding")
        response_text = ""
        if not is_encoding_error and not content_encoding:
            try:
                response_text = getattr(response, "text", "") or ""
            except Exception as err:  # pragma: no cover - 防御异常响应对象
                response_text = f"<读取响应内容失败：{err!r}>"
            if not isinstance(response_text, str):
                response_text = repr(response_text)
            response_text = response_text.strip()
            if len(response_text) > 200:
                response_text = f"{response_text[:200]}..."

        message_parts = ["TheMovieDb 返回数据不是有效JSON"]
        if status_code is not None:
            message_parts.append(f"HTTP状态码：{status_code}")
        if content_type:
            message_parts.append(f"Content-Type：{content_type}")
        if content_encoding:
            message_parts.append(f"Content-Encoding：{content_encoding}")
        if is_encoding_error or content_encoding:
            message_parts.append("响应内容编码异常，已省略原始内容")
        elif response_text:
            message_parts.append(f"响应内容：{response_text!r}")
        else:
            message_parts.append("响应内容为空")
        return "，".join(message_parts)

    @staticmethod
    def _validate_json_response(json_data):
        """
        校验TMDB响应JSON顶层结构，避免代理错误页等标量值继续按字典解析。
        """
        if isinstance(json_data, (dict, list)):
            return

        payload_preview = repr(json_data)
        if len(payload_preview) > 200:
            payload_preview = f"{payload_preview[:200]}..."
        raise TMDbException(
            "TheMovieDb 返回数据格式异常：期望JSON对象或数组，"
            f"实际为{type(json_data).__name__}，内容：{payload_preview}"
        )

    @staticmethod
    def _get_json_key(json_data, key):
        """
        从TMDB对象响应中读取指定字段，避免异常顶层结构触发AttributeError。
        """
        if not isinstance(json_data, dict):
            raise TMDbException(
                "TheMovieDb 返回数据格式异常："
                f"期望JSON对象包含字段 {key!r}，实际为{type(json_data).__name__}"
            )
        return json_data.get(key)

    def cache_clear(self):
        return self.request.cache_clear()

    def _validate_api_key(self):
        if self.api_key is None or self.api_key == "":
            raise TMDbException("TheMovieDb API Key 未设置！")

    def _build_url(self, action, params=""):
        return "https://%s/3%s?api_key=%s&%s&language=%s" % (
            self.domain,
            action,
            self.api_key,
            params,
            self.language,
        )

    def _handle_headers(self, headers):
        """只记录当前响应的限流状态，缺失字段不能沿用上次耗尽的配额。"""
        normalized_headers = {
            str(key).lower(): value for key, value in dict(headers or {}).items()
        }

        self._remaining = int(normalized_headers.get("x-ratelimit-remaining", 40))
        reset = normalized_headers.get("x-ratelimit-reset")
        self._reset = int(reset) if reset is not None else None

    def _handle_rate_limit(self):
        """计算尚未到期的限流等待；缺少重置时间时直接报告限流。"""
        if self._remaining < 1:
            if not self.wait_on_rate_limit or self._reset is None:
                raise TMDbException("达到请求频率限制，请稍后再试！")
            return max(0, self._reset - int(time.time()))
        return 0

    def _process_json_response(self, json_data, is_async=False):
        """
        从TMDB对象响应中记录分页信息；数组响应没有分页字段，直接跳过。
        """
        if not isinstance(json_data, dict):
            return

        if "page" in json_data:
            self._page = json_data["page"]

        if "total_results" in json_data:
            self._total_results = json_data["total_results"]

        if "total_pages" in json_data:
            self._total_pages = json_data["total_pages"]

    @staticmethod
    def _handle_errors(json_data):
        """
        将TMDB标准错误字段转换为统一异常，非对象响应由结构校验提前处理。
        """
        if not isinstance(json_data, dict):
            return

        if "errors" in json_data:
            raise TMDbException(json_data["errors"])

        if "success" in json_data and json_data["success"] is False:
            raise TMDbException(json_data["status_message"])

    def _request_obj(self, action, params="", call_cached=True,
                     method="GET", data=None, json=None, key=None):
        """同步解析响应；限流最多等待重试一次，避免递归耗尽请求调用栈。"""
        self._validate_api_key()
        url = self._build_url(action, params)

        rate_limit_retried = False
        while True:
            with fresh(not call_cached or method == "POST"):
                req = self.request(method, url, data, json,
                                   _ts=datetime.strftime(datetime.now(), '%Y%m%d'))

            if req is None:
                return None

            self._handle_headers(self._get_response_headers(req))

            rate_limit_result = self._handle_rate_limit()
            if not rate_limit_result:
                break
            if rate_limit_retried:
                raise TMDbException("达到请求频率限制，请稍后再试！")
            logger.warning(f"达到请求频率限制，将在 {rate_limit_result} 秒后重试...")
            time.sleep(rate_limit_result)
            rate_limit_retried = True
            call_cached = False

        json_data = self._get_response_json(req)
        self._validate_json_response(json_data)
        self._process_json_response(json_data, is_async=False)
        self._handle_errors(json_data)

        if key:
            return self._get_json_key(json_data, key)
        return json_data

    async def _async_request_obj(self, action, params="", call_cached=True,
                                 method="GET", data=None, json=None, key=None):
        """异步解析响应，沿用同步入口的单次限流重试上限。"""
        self._validate_api_key()
        url = self._build_url(action, params)

        rate_limit_retried = False
        while True:
            async with async_fresh(not call_cached or method == "POST"):
                req = await self.async_request(method, url, data, json,
                                               _ts=datetime.strftime(datetime.now(), '%Y%m%d'))

            if req is None:
                return None

            self._handle_headers(self._get_response_headers(req))

            rate_limit_result = self._handle_rate_limit()
            if not rate_limit_result:
                break
            if rate_limit_retried:
                raise TMDbException("达到请求频率限制，请稍后再试！")
            logger.warning(f"达到请求频率限制，将在 {rate_limit_result} 秒后重试...")
            await asyncio.sleep(rate_limit_result)
            rate_limit_retried = True
            call_cached = False

        json_data = self._get_response_json(req)
        self._validate_json_response(json_data)
        self._process_json_response(json_data, is_async=True)
        self._handle_errors(json_data)

        if key:
            return self._get_json_key(json_data, key)
        return json_data

    def close(self):
        if self._session:
            self._session.close()
