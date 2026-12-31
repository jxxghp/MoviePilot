"""
DigitalCore 官方 API 的搜索、最新列表与资源身份解析。
"""

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.domain import site as site_rules
from app.runtime.settings import get_runtime_setting
from app.schemas.exception import RateLimitExceededException
from app.schemas.types import MediaType

# 认证头只发送给协议指定的 HTTPS 来源，不随用户填写的地址或重定向转发。
_ORIGIN = "https://digitalcore.club/"
_PAGE_SIZE = 100
_LIST = f"{_ORIGIN}api/v1/torrents"
_DOWNLOAD = re.compile(re.escape(_LIST) + r"/download/([1-9][0-9]*)")
_DETAIL = re.compile(re.escape(_ORIGIN) + r"torrent/([1-9][0-9]*)/?")
# DigitalCore 的 added 为无时区文本，按公开索引器约定使用东二区。
_SITE_TIME = timezone(timedelta(hours=2))


def _number(value: object) -> int:
    """
    接受非负整数或十进制文本，拒绝布尔值和小数。
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        return int(value)
    return 0


class DigitalCoreSpider:
    """
    搜索和刷新使用只读列表接口，取种时由宿主按资源声明绑定当前站点密钥。
    """

    def __init__(self, indexer: dict[str, Any]) -> None:
        """
        从当前站点读取接口密钥、代理和超时设置。

        :param indexer: 已合并用户配置的站点索引
        """
        self._key = str(indexer.get("apikey") or "").strip()
        category = indexer.get("category") or {}
        self._category_types = {
            item["id"]: kind
            for kind in (MediaType.MOVIE, MediaType.TV)
            for item in category.get(kind.name.lower()) or []
        }
        self._ua = site_rules.resolve_site_user_agent_from_settings(indexer.get("ua"), get_runtime_setting)
        self._proxy = get_runtime_setting("PROXY") if indexer.get("proxy") else None
        self._timeout = indexer.get("timeout") or 15
        self.error_detail = ""

    @classmethod
    def get_search_page_size(cls, keyword: Optional[str] = None) -> int:
        """
        返回关键词和最新列表共用的单页容量。

        :param keyword: 不影响页大小
        :return: 每页记录数
        """
        return _PAGE_SIZE

    @staticmethod
    def torrent_id_from_url(url: str) -> Optional[str]:
        """
        统一详情页和直接取种链接的资源身份。

        :param url: 待识别的链接
        :return: 站内数字 ID 或 None
        """
        match = _DETAIL.fullmatch(url) or _DOWNLOAD.fullmatch(url)
        return match[1] if match else None

    def get_download_url(self, torrent_id: object) -> str:
        """
        用公开资源 ID 重建直接取种配方，搜索结果与检查点不携带密钥。

        :param torrent_id: 站内数字 ID
        :return: 由宿主执行的认证 GET 配方，ID 无效时为空
        """
        tid = _number(torrent_id)
        if not tid:
            return ""
        recipe = {"method": "get", "auth": "site_api_key", "cookie": False, "allow_redirects": False}
        encoded = base64.b64encode(json.dumps(recipe).encode()).decode("ascii")
        return f"[{encoded}]{_LIST}/download/{tid}"

    def _options(self) -> dict[str, Any]:
        """
        列表接口只发送 API Key，不附带网页 Cookie。
        """
        return {
            "headers": {"Accept": "application/json", "User-Agent": self._ua, "X-API-KEY": self._key},
            "proxies": self._proxy, "timeout": self._timeout, "verify": True,
        }

    def _params(self, keyword: Optional[str], mtype: Optional[MediaType],
                cat: Optional[str], page: Optional[int]) -> dict[str, Any]:
        """
        将零起始页码转为行偏移。显式分类优先，否则按资源包中的媒体分类筛选。
        """
        params: dict[str, Any] = {
            "searchText": keyword or "", "index": max(0, page or 0) * _PAGE_SIZE, "limit": _PAGE_SIZE,
            "sort": "d", "order": "desc", "section": "all", "page": "search", "dead": "true",
            "extendedDead": "true", "extendedSearch": "false", "freeleech": "false",
            "stereoscopic": "false", "watchview": "false",
        }
        categories = [code for c in (cat or "").split(",") if (code := _number(c.strip()))]
        if not categories and mtype:
            categories = [code for code, kind in self._category_types.items() if kind == mtype]
        if categories:
            params["categories[]"] = categories
        return params

    def _torrent(self, row: Any) -> Optional[dict[str, Any]]:
        """
        转换一条 API 记录。仅确认的优惠标记计为免费，免费资源仍受 H&R 约束。

        :param row: 列表中的单个资源
        :return: 不含凭据的索引候选，缺少必要字段时丢弃
        """
        if not isinstance(row, dict):
            return None
        tid, size, name = _number(row.get("id")), _number(row.get("size")), row.get("name")
        if not tid or not size or not isinstance(name, str) or not name.strip():
            return None
        try:
            added = datetime.strptime(str(row.get("added")), "%Y-%m-%d %H:%M:%S").replace(tzinfo=_SITE_TIME)
        except ValueError:
            return None
        imdb = str(row.get("imdbid2") or "")
        return {
            "title": name.strip(), "size": size,
            "category": self._category_types.get(_number(row.get("category")), MediaType.UNKNOWN).value,
            "imdbid": imdb if re.fullmatch(r"tt[0-9]+", imdb) else None,
            "enclosure": self.get_download_url(tid), "page_url": f"{_ORIGIN}torrent/{tid}/",
            "pubdate": added.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "seeders": _number(row.get("seeders")), "peers": _number(row.get("leechers")),
            "grabs": _number(row.get("times_completed")), "hit_and_run": True,
            "downloadvolumefactor": 0 if _number(row.get("frileech")) == 1 else 1,
            "uploadvolumefactor": 1,
        }

    def _fail(self, reason: str) -> tuple[bool, list[dict[str, Any]]]:
        """
        仅向宿主返回固定诊断，避免回显站点响应或凭据。
        """
        self.error_detail = reason
        return True, []

    def _parse(self, response: Any) -> tuple[bool, list[dict[str, Any]]]:
        """
        区分合法空列表、认证失败、限流和异常响应。
        """
        if response is None:
            return self._fail("DigitalCore 请求失败")
        if response.status_code == 429:
            raise RateLimitExceededException("DigitalCore HTTP 429，请稍后重试")
        if response.status_code in (401, 403):
            return self._fail("DigitalCore 认证失败或权限不足")
        if response.status_code != 200:
            return self._fail(f"DigitalCore HTTP {response.status_code}")
        try:
            rows = response.json()
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            return self._fail("DigitalCore 未返回资源列表")
        results = [item for row in rows if (item := self._torrent(row))]
        if rows and not results:
            return self._fail("DigitalCore 资源字段无效")
        self.error_detail = ""
        return False, results

    def _fetch(self, params: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
        """
        同步请求列表，拒绝携带密钥跳转。
        """
        if not self._key:
            return self._fail("请填写 DigitalCore API Key")
        with RequestUtils(**self._options()).response_manager(
                method="GET", url=_LIST, params=params, allow_redirects=False) as response:
            return self._parse(response)

    def test_connection(self) -> tuple[bool, str]:
        """
        用一条最新记录验证列表读取权限，不代表已验证取种权限。

        :return: 连接状态与可展示的原因
        """
        try:
            failed, _ = self._fetch({**self._params(None, None, None, 0), "limit": 1})
        except RateLimitExceededException as exc:
            return False, str(exc)
        return not failed, self.error_detail or "连接成功"

    def search(self, keyword: Optional[str] = None, mtype: Optional[MediaType] = None,
               cat: Optional[str] = None, page: Optional[int] = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        同步搜索名称、IMDb ID 或最新资源。

        :param keyword: 英文关键词或 IMDb ID，空值表示最新列表
        :param mtype: 未指定站内分类时使用的媒体类型
        :param cat: 逗号分隔的站内分类 ID
        :param page: 从零开始的页码
        :return: 错误标记与资源列表
        :raises RateLimitExceededException: 站点要求稍后重试
        """
        return self._fetch(self._params(keyword, mtype, cat, page))

    async def async_search(self, keyword: Optional[str] = None, mtype: Optional[MediaType] = None,
                           cat: Optional[str] = None, page: Optional[int] = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        异步搜索，复用同步入口的分页和结果规则。

        :param keyword: 英文关键词或 IMDb ID，空值表示最新列表
        :param mtype: 未指定站内分类时使用的媒体类型
        :param cat: 逗号分隔的站内分类 ID
        :param page: 从零开始的页码
        :return: 错误标记与资源列表
        :raises RateLimitExceededException: 站点要求稍后重试
        """
        if not self._key:
            return self._fail("请填写 DigitalCore API Key")
        params = self._params(keyword, mtype, cat, page)
        client = AsyncRequestUtils(**self._options(), follow_redirects=False)
        async with client.response_manager(method="GET", url=_LIST, params=params) as response:
            return self._parse(response)
