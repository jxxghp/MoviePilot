"""
DigitalCore 官方 API 的站点登记、搜索、最新列表与资源身份解析。
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.application.site.catalog import (
    DIGITALCORE_CATEGORIES,
    DIGITALCORE_DOMAIN,
    DIGITALCORE_ORIGIN,
    DIGITALCORE_PAGE_SIZE,
)
from app.domain import site as site_rules
from app.runtime.settings import get_runtime_setting
from app.schemas.exception import RateLimitExceededException
from app.schemas.types import MediaType

__all__ = ["DIGITALCORE_DOMAIN", "DigitalCoreSpider", "download_domain"]

_LIST = f"{DIGITALCORE_ORIGIN}api/v1/torrents"
_DOWNLOAD = re.compile(re.escape(_LIST) + r"/download/([1-9][0-9]*)")
_DETAIL = re.compile(re.escape(DIGITALCORE_ORIGIN) + r"torrent/([1-9][0-9]*)/?")
_CATEGORY_TYPES = {code: kind.value for kind, codes in DIGITALCORE_CATEGORIES.items() for code in codes}
# DigitalCore 的 added 为无时区文本，按公开索引器约定使用东二区。
_SITE_TIME = timezone(timedelta(hours=2))


def download_domain(url: str) -> str:
    """
    仅官方 HTTPS 数字 ID 取种端点允许读取本站 API Key。

    :param url: 未经过重定向的原始地址
    :return: 绑定的规范域名，其他地址返回空串
    """
    return DIGITALCORE_DOMAIN if _DOWNLOAD.fullmatch(url) else ""


def _number(value: object) -> int:
    """
    接受非负整数或十进制文本，拒绝布尔值和小数。
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        return int(value)
    return 0


def _torrent(row: Any) -> dict[str, Any] | None:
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
        "title": name.strip(), "size": size, "category": _CATEGORY_TYPES.get(_number(row.get("category"))),
        "imdbid": imdb if re.fullmatch(r"tt[0-9]+", imdb) else None,
        "enclosure": DigitalCoreSpider.get_download_url(tid), "page_url": f"{DIGITALCORE_ORIGIN}torrent/{tid}/",
        "pubdate": added.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "seeders": _number(row.get("seeders")), "peers": _number(row.get("leechers")),
        "grabs": _number(row.get("times_completed")), "hit_and_run": True,
        "downloadvolumefactor": 0 if _number(row.get("frileech")) == 1 else 1,
        "uploadvolumefactor": 1,
    }


class DigitalCoreSpider:
    """
    搜索与连接检测共用只读列表接口，不使用网页 Cookie。
    """

    def __init__(self, indexer: dict[str, Any]) -> None:
        """
        从当前站点读取接口密钥、代理和超时设置。

        :param indexer: 已合并用户配置的站点索引
        """
        self._key = str(indexer.get("apikey") or "").strip()
        self._ua = site_rules.resolve_site_user_agent_from_settings(indexer.get("ua"), get_runtime_setting)
        self._proxy = get_runtime_setting("PROXY") if indexer.get("proxy") else None
        self._timeout = indexer.get("timeout") or 15
        self.error_detail = ""

    @classmethod
    def get_search_page_size(cls, keyword: str | None = None) -> int:
        """
        返回关键词和最新列表共用的单页容量。

        :param keyword: 不影响页大小
        :return: 每页记录数
        """
        return DIGITALCORE_PAGE_SIZE

    @staticmethod
    def torrent_id_from_url(url: str) -> str | None:
        """
        统一详情页和直接取种链接的资源身份。

        :param url: 待识别的链接
        :return: 站内数字 ID 或 None
        """
        match = _DETAIL.fullmatch(url) or _DOWNLOAD.fullmatch(url)
        return match[1] if match else None

    @staticmethod
    def get_download_url(torrent_id: object) -> str:
        """
        从搜索检查点的公开 ID 恢复取种地址，密钥在取种时读取。

        :param torrent_id: 站内数字 ID
        :return: 不含凭据的固定下载地址，ID 无效时为空
        """
        tid = _number(torrent_id)
        return f"{_LIST}/download/{tid}" if tid else ""

    def _options(self) -> dict[str, Any]:
        """
        请求头仅交给固定地址的 HTTP 客户端。
        """
        return {"headers": {"X-API-KEY": self._key, "Accept": "application/json", "User-Agent": self._ua},
                "proxies": self._proxy, "timeout": self._timeout, "verify": True}

    @staticmethod
    def _params(keyword: str | None, mtype: MediaType | None, cat: str | None, page: int | None) -> dict[str, Any]:
        """
        将零起始页码转为行偏移。空关键词获取按发布时间倒序排列的最新资源。
        """
        params: dict[str, Any] = {
            "searchText": keyword or "", "index": max(0, page or 0) * DIGITALCORE_PAGE_SIZE, "limit": DIGITALCORE_PAGE_SIZE,
            "sort": "d", "order": "desc", "section": "all", "page": "search", "dead": "true",
            "extendedDead": "true", "extendedSearch": "false", "freeleech": "false",
            "stereoscopic": "false", "watchview": "false",
        }
        categories = [code for c in (cat or "").split(",") if (code := _number(c.strip()))]
        if not categories and mtype is not None and mtype in DIGITALCORE_CATEGORIES:
            categories = list(DIGITALCORE_CATEGORIES[mtype])
        if categories:
            params["categories[]"] = categories
        return params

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
            return self._fail("DigitalCore API Key 无效或权限不足")
        if response.status_code != 200:
            return self._fail(f"DigitalCore HTTP {response.status_code}")
        try:
            rows = response.json()
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            return self._fail("DigitalCore 未返回资源列表")
        results = [item for row in rows if (item := _torrent(row))]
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
        用一条最新记录验证 API 权限，不代表网页版登录有效。

        :return: 连接状态与可展示的原因
        """
        try:
            failed, _ = self._fetch({**self._params(None, None, None, 0), "limit": 1})
        except RateLimitExceededException as exc:
            return False, str(exc)
        return not failed, self.error_detail or "连接成功"

    def search(self, keyword: str | None = None, mtype: MediaType | None = None,
               cat: str | None = None, page: int | None = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        同步搜索名称、IMDb ID 或最新资源。

        :param keyword: 英文关键词或 IMDb ID，空值表示最新列表
        :param mtype: 未指定站内分类时使用的媒体类型
        :param cat: 逗号分隔的站内分类 ID
        :param page: 从零开始的页码
        :return: 错误标记与资源列表
        """
        return self._fetch(self._params(keyword, mtype, cat, page))

    async def async_search(self, keyword: str | None = None, mtype: MediaType | None = None,
                           cat: str | None = None, page: int | None = 0) -> tuple[bool, list[dict[str, Any]]]:
        """
        异步搜索，复用同步入口的分页和结果规则。

        :param keyword: 英文关键词或 IMDb ID，空值表示最新列表
        :param mtype: 未指定站内分类时使用的媒体类型
        :param cat: 逗号分隔的站内分类 ID
        :param page: 从零开始的页码
        :return: 错误标记与资源列表
        """
        if not self._key:
            return self._fail("请填写 DigitalCore API Key")
        params = self._params(keyword, mtype, cat, page)
        client = AsyncRequestUtils(**self._options(), follow_redirects=False)
        async with client.response_manager(method="GET", url=_LIST, params=params) as response:
            return self._parse(response)
