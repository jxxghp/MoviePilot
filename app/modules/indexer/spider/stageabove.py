"""
通过戏台之上 Bearer Token API 搜索种子并构造带认证的下载请求。
"""

import base64
import json
import math
import re
from typing import Any, Optional, cast
from urllib.parse import urlsplit

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.application.site.observation import report_site_search_page
from app.application.site.throttle import async_wait_for_site_request, defer_site_request, wait_for_site_request
from app.domain import site as site_rules
from app.foundation import temporal as time_tools
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.exception import RateLimitExceededException
from app.schemas.types import MediaType

# 个人 API Token 使用对外接口，网页会话使用 /bff/web。
API_PREFIX = "api/v1"
TOKEN_REQUIRED = "请在戏台之上「个人资料 → API Token」生成个人 API Token，填入站点 API Key 或 Token"
# 当前分类 ID 来自站点分类接口，不受用户界面语言影响。
_MEDIA_TYPES = {1: MediaType.TV, 2: MediaType.COLLECTION, 3: MediaType.MOVIE, 4: MediaType.TV,
                5: MediaType.TV, 8: MediaType.MUSIC, 10: MediaType.TV, 11: MediaType.MUSIC}


def integer(value: object, minimum: int = 0) -> int:
    """
    校验站内 ID、计数和字节字段，拒绝布尔值、浮点截断和负数。

    :param value: JSON 整数或十进制整数字符串
    :param minimum: 允许的最小值
    :return: 已校验的整数
    :raises ValueError: 类型或取值无效
    """
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not re.fullmatch(r"0|[1-9]\d*", str(value)):
        raise ValueError("戏台之上 API 整数字段无效")
    result = int(value)
    if result < minimum:
        raise ValueError("戏台之上 API 整数字段无效")
    return result


def response_data(response: Any) -> dict[str, Any]:
    """
    校验 HTTP 和业务信封，不把认证错误或 HTML 页面当成成功空结果。

    :param response: 统一传输响应，None 表示连接失败；关闭由调用方负责
    :return: code=0 时的 data 对象
    :raises ValueError: 认证、权限、连接或业务响应无效，不回显响应中的敏感信息
    :raises RateLimitExceededException: 站点返回 HTTP 429
    """
    if response is None:
        raise ValueError("无法连接戏台之上 API")
    if response.status_code == 429:
        raise RateLimitExceededException("戏台之上请求过于频繁，请等待 60 秒后重试")
    if response.status_code in (401, 403):
        raise ValueError("戏台之上 API Token 无效、权限不足或账号不可用")
    if response.status_code != 200:
        raise ValueError(f"戏台之上 API 请求失败，HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as err:
        raise ValueError("戏台之上 API 未返回有效 JSON") from err
    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise ValueError("戏台之上 API 业务响应失败或结构无效")
    return cast(dict[str, Any], payload["data"])


def number(value: object) -> float:
    """
    校验 API 的非负倍率，拒绝缺失值、布尔值及非有限数字。

    :param value: JSON 数值或数值字符串
    :return: 有限的非负数值
    :raises ValueError: 数据无效，错误不包含原始响应字段
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("戏台之上 API 倍率字段无效")
    try:
        result = float(value)
    except (ValueError, OverflowError) as err:
        raise ValueError("戏台之上 API 倍率字段无效") from err
    if not math.isfinite(result) or result < 0:
        raise ValueError("戏台之上 API 倍率字段无效")
    return result


class StageAboveSpider:
    """
    戏台之上专用索引器，关键词搜索及空关键词浏览共用全站列表和一开始的分页。
    """

    _size = 100
    manages_request_throttle = True

    def __init__(self, indexer: dict[str, Any]) -> None:
        """
        保存站点来源、令牌、网络和流控设置，网页 Cookie 不参与认证。

        :param indexer: 已合并用户凭据的站点资源
        """
        self._name = indexer.get("name") or "戏台之上"
        self._site_url = str(indexer.get("domain") or indexer.get("url") or "").rstrip("/")
        self._token = str(indexer.get("apikey") or "").strip() or str(indexer.get("token") or "").strip()
        self._ua = site_rules.resolve_site_user_agent_from_settings(indexer.get("ua"), get_runtime_setting)
        self._proxy = get_runtime_setting("PROXY") if indexer.get("proxy") else None
        self._timeout = indexer.get("timeout") or 30
        self._rate_site = {key: indexer.get(key) for key in
                           ("id", "domain", "limit_seconds", "limit_interval", "limit_count")}
        self.error_detail: Optional[str] = None
        category = indexer.get("category") or {}
        self._categories = {
            media_type: {str(item["id"]) for item in category.get(key) or []}
            for media_type, key in ((MediaType.MOVIE, "movie"), (MediaType.TV, "tv"), (MediaType.MUSIC, "music"))
        }

    @classmethod
    def get_search_page_size(cls, keyword: Optional[str] = None) -> Optional[int]:
        """
        返回列表接口的固定单页容量。

        :param keyword: 统一入口参数，不改变分页容量
        :return: 每页最多 100 条
        """
        return cls._size

    def _headers(self) -> dict[str, str]:
        """
        构造独立的 Bearer 认证头，不附带网页 Cookie。

        :return: API 认证及 JSON 响应请求头
        """
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json", "User-Agent": self._ua}

    @staticmethod
    def torrent_id_from_url(url: str) -> Optional[str]:
        """
        识别本站网页详情及新旧 API 地址中的稳定种子 ID，供恢复候选时刷新下载地址和凭据。

        :param url: 本站详情或下载地址
        :return: 正整数种子 ID，其他来源或路径返回 None
        """
        parsed = urlsplit(url)
        if parsed.hostname not in {"stageabove.top", "www.stageabove.top"}:
            return None
        match = re.fullmatch(r"/(?:(?:api(?:/v1)?|bff/web)/)?torrents/([1-9]\d*)(?:/download)?/?", parsed.path)
        return match[1] if match else None

    def _selected_categories(self, mtype: Optional[MediaType], cat: Optional[str]) -> Optional[set[str]]:
        """
        读取显式分类或资源中的媒体分类，未限定类型时保留全站可见资源。

        :param mtype: 请求的媒体类型
        :param cat: 逗号分隔的站内分类，优先于媒体类型
        :return: 允许的分类集合，None 表示不筛选
        """
        if cat:
            return {str(integer(value.strip(), 1)) for value in cat.split(",")}
        return self._categories.get(mtype) if mtype else None

    def _params(self, keyword: Optional[str], page: Optional[int],
                categories: Optional[set[str]]) -> dict[str, Any]:
        """
        将宿主零起始页码转换为站点页码，省略分区以搜索当前账号可见的全部分区。

        :param keyword: 普通关键词或空值
        :param page: 零起始页码
        :param categories: 允许的分类；本站只接受单个分类，多分类在当前页本地筛选
        :return: 不含凭据的列表查询参数
        """
        params = {"page": integer(page or 0) + 1, "per_page": self._size, "sort": "id", "order": "desc"}
        if keyword and keyword.strip():
            params["search"] = keyword.strip()
        if categories and len(categories) == 1:
            params["category"] = int(next(iter(categories)))
        return params

    def get_download_url(self, torrent_id: object) -> str:
        """
        将 Bearer 头放入宿主下载配方，搜索阶段不下载种子文件。

        :param torrent_id: 正整数站内种子 ID
        :return: 由宿主执行的认证 GET 配方
        """
        config = {"method": "get", "cookie": False, "header": self._headers(), "allow_redirects": False}
        encoded = base64.b64encode(json.dumps(config).encode()).decode("ascii")
        return f"[{encoded}]{self._site_url}/{API_PREFIX}/torrents/{integer(torrent_id, 1)}/download"

    def _parse_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """
        投影站点列表字段，使用 API 返回的当前倍率，不根据旧站促销编号推算。

        :param item: data.items 中的单条种子
        :return: 宿主通用种子字段
        :raises ValueError: 必要身份、统计或促销状态无效
        """
        torrent_id = integer(item.get("id"), 1)
        if not isinstance(item.get("name"), str) or not item["name"].strip():
            raise ValueError("戏台之上 API 未返回有效种子标题")
        promotion = item.get("promotion")
        factors = ((number(promotion.get("down_multiplier")), number(promotion.get("up_multiplier")))
                   if isinstance(promotion, dict) else (None, None))
        category = _MEDIA_TYPES.get(integer(item.get("category"), 1), MediaType.UNKNOWN)
        return {
            "title": item["name"], "description": item.get("small_descr"),
            "enclosure": self.get_download_url(torrent_id), "page_url": f"{self._site_url}/torrents/{torrent_id}",
            "size": integer(item.get("size")), "seeders": integer(item.get("seeders", 0)),
            "peers": integer(item.get("leechers", 0)), "grabs": integer(item.get("times_completed", 0)),
            "pubdate": time_tools.normalize_datetime(item.get("added")), "category": category.value,
            "downloadvolumefactor": factors[0], "uploadvolumefactor": factors[1],
            "hit_and_run": item.get("hr") == 1, "labels": item.get("tag_names") or [],
        }

    def _process_response(self, response: Any, page: int,
                          categories: Optional[set[str]]) -> tuple[bool, list[dict[str, Any]]]:
        """
        校验列表结构和总数，失败保留明确错误，远端限流建立站点共享冷却。

        :param response: 统一传输响应
        :param page: 当前请求的一起始页码
        :param categories: 允许的分类，多分类不得被服务端忽略而扩大搜索范围
        :return: 是否失败及当前页结果
        :raises RateLimitExceededException: 站点请求过于频繁
        """
        try:
            data = response_data(response)
            items = data.get("items")
            total = integer(data.get("total"))
            if integer(data.get("page"), 1) != page or integer(data.get("per_page"), 1) != self._size:
                raise ValueError("戏台之上 API 返回了错误分页")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError("戏台之上 API 种子列表结构无效")
            results = [self._parse_item(item) for item in items
                       if categories is None or str(integer(item.get("category"), 1)) in categories]
            expected = min(self._size, max(total - (page - 1) * self._size, 0))
            if len(items) != expected:
                raise ValueError("戏台之上 API 种子分页不完整")
            report_site_search_page(raw_count=len(items), has_more=page * self._size < total)
            self.error_detail = None
            return False, results
        except RateLimitExceededException as err:
            defer_site_request(self._rate_site, str(err))
            raise
        except (TypeError, ValueError) as err:
            self.error_detail = str(err)
            logger.warning(f"{self._name} 搜索失败：{self.error_detail}")
            return True, []

    def search(self, keyword: Optional[str], mtype: Optional[MediaType] = None, cat: Optional[str] = None,
               page: Optional[int] = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        同步搜索或浏览最新种子，缺少令牌时不发送请求。

        :param keyword: 搜索关键字或空值
        :param mtype: 需要筛选的媒体类型
        :param cat: 显式站点分类
        :param page: 零起始页码
        :return: 是否失败及当前页结果
        """
        if not self._token:
            self.error_detail = TOKEN_REQUIRED
            return True, []
        categories = self._selected_categories(mtype, cat)
        params = self._params(keyword, page, categories)
        wait_for_site_request(self._rate_site)
        response = RequestUtils(headers=self._headers(), proxies=self._proxy, timeout=self._timeout).get_res(
            url=f"{self._site_url}/{API_PREFIX}/torrents", params=params, allow_redirects=False,
        )
        try:
            return self._process_response(response, params["page"], categories)
        finally:
            if response is not None:
                response.close()

    async def async_search(self, keyword: Optional[str], mtype: Optional[MediaType] = None, cat: Optional[str] = None,
                           page: Optional[int] = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        异步执行相同列表契约，取消等待和请求后由传输层释放资源。

        :param keyword: 搜索关键字或空值
        :param mtype: 需要筛选的媒体类型
        :param cat: 显式站点分类
        :param page: 零起始页码
        :return: 是否失败及当前页结果
        """
        if not self._token:
            self.error_detail = TOKEN_REQUIRED
            return True, []
        categories = self._selected_categories(mtype, cat)
        params = self._params(keyword, page, categories)
        await async_wait_for_site_request(self._rate_site)
        response = await AsyncRequestUtils(headers=self._headers(), proxies=self._proxy, timeout=self._timeout).get_res(
            url=f"{self._site_url}/{API_PREFIX}/torrents", params=params, allow_redirects=False,
        )
        try:
            return self._process_response(response, params["page"], categories)
        finally:
            if response is not None:
                await response.aclose()

    def test_connection(self) -> tuple[bool, str]:
        """
        通过当前账号接口验证 API Token，保留明确的认证及连接错误。

        :return: 账号是否可用及结果说明
        """
        if not self._token:
            return False, TOKEN_REQUIRED
        response = None
        try:
            wait_for_site_request(self._rate_site)
            response = RequestUtils(headers=self._headers(), proxies=self._proxy, timeout=self._timeout).get_res(
                url=f"{self._site_url}/{API_PREFIX}/auth/me", allow_redirects=False,
            )
            data = response_data(response)
            user = data.get("user")
            if not isinstance(user, dict):
                raise ValueError("戏台之上 API 未返回有效用户资料")
            integer(user.get("id"), 1)
            if user.get("enabled") in (False, "no"):
                raise ValueError("戏台之上账号已被禁用")
            return True, "连接成功"
        except RateLimitExceededException as err:
            defer_site_request(self._rate_site, str(err))
            return False, str(err)
        except ValueError as err:
            return False, str(err)
        finally:
            if response is not None:
                response.close()
