"""
读取戏台之上 API 用户资料及本人完整做种列表，失败时不提交半份统计。
"""

import json
import math
from typing import Optional

from app.adapters.network.http import RequestUtils
from app.application.site.throttle import defer_site_request, site_request_config, wait_for_site_request
from app.foundation import temporal as time_tools
from app.modules.indexer.parser import SitePage, SiteParserBase, SiteSchema
from app.modules.indexer.spider import stageabove
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.exception import RateLimitExceededException


class StageAboveSiteUserInfo(SiteParserBase):
    """
    使用长期 API Token 读取身份、流量、等级和做种统计，不回退到旧网页规则。
    """

    schema = SiteSchema.StageAbove
    request_mode = "apikey"
    allow_schema_fallback = False
    _size = 100

    def __init__(self, site_name: Optional[str], url: str, site_cookie: Optional[str], apikey: Optional[str],
                 token: Optional[str], request_utils: Optional[RequestUtils] = None, ua: Optional[str] = None,
                 emulate: bool = False, proxy: Optional[bool] = None, api_url: Optional[str] = None) -> None:
        """
        保留用户数据构造合同，API 使用无网页 Cookie 的独立客户端。

        :param site_name: 站点展示名称
        :param url: 站点根地址
        :param site_cookie: 保留旧合同，不参与 API 认证
        :param apikey: 首选 API Token
        :param token: API Key 为空时使用的 API Token
        :param request_utils: 可注入的统一传输客户端
        :param ua: 请求 User-Agent
        :param emulate: 保留旧合同，不启动浏览器仿真
        :param proxy: 是否使用站点代理
        :param api_url: 保留统一解析器构造合同的接口地址
        """
        super().__init__(site_name=site_name, url=url, site_cookie=None, apikey=apikey, token=token,
                         request_utils=request_utils or RequestUtils(), ua=ua, emulate=False, proxy=proxy,
                         api_url=api_url)

    def parse(self) -> None:
        """
        复用资料请求生命周期，任何 API 或分页失败都清除用户 ID，阻止半份数据持久化。
        """
        self.userid = None
        self.err_msg = None
        if not (str(self.apikey or "").strip() or str(self.token or "").strip()):
            self.err_msg = stageabove.TOKEN_REQUIRED
            self.close()
            return
        try:
            super().parse()
        except (TypeError, ValueError, RateLimitExceededException) as err:
            self.userid = None
            self.err_msg = str(err)
            logger.warning(f"{self._site_name} 用户数据刷新失败：{self.err_msg}")

    def _parse_site_page(self, html_text: SitePage) -> None:
        """
        设置 Bearer 请求头及当前用户接口，不访问首页或旧 NexusPHP 页面。

        :param html_text: API 模式下的空首页占位
        """
        self._rate_site = site_request_config(self._site_url)
        self._token = str(self.apikey or "").strip() or str(self.token or "").strip()
        self._addition_headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json",
                                  "User-Agent": self._ua}
        self._user_basic_page = f"{stageabove.API_PREFIX}/auth/me"
        self._user_traffic_page = None
        self._user_detail_page = None
        self._torrent_seeding_page = None
        self._user_mail_unread_page = None
        self._sys_mail_unread_page = None
        self.seeding = 0
        self.seeding_size = 0
        self._seeding_page = 0
        self._seeding_total: Optional[int] = None

    def _get_page_content(self, url: str, params: Optional[dict[str, object]] = None,
                          headers: Optional[dict[str, Optional[str]]] = None,
                          method: Optional[str] = None) -> str:
        """
        在共享额度下 GET JSON，禁止网页 Cookie、跨域重定向和响应原文日志。

        :param url: 当前用户、资料或做种接口的完整 URL
        :param params: 可选查询参数
        :param headers: 保留基类签名，始终使用长期令牌认证
        :param method: 保留基类签名，本站读取固定使用 GET
        :return: 已校验 data 的 JSON 文本
        :raises ValueError: 连接、认证或业务信封无效
        :raises RateLimitExceededException: 站点限流，已建立共享冷却
        """
        wait_for_site_request(self._rate_site)
        response = self._request_utils.get_res(
            url=url, params=params, headers=self._addition_headers, cookies=None, allow_redirects=False,
            proxies=get_runtime_setting("PROXY") if self._proxy else {}, timeout=60,
        )
        try:
            return json.dumps(stageabove.response_data(response))
        except RateLimitExceededException as err:
            defer_site_request(self._rate_site, str(err))
            raise
        finally:
            if response is not None:
                response.close()

    def _parse_user_base_info(self, html_text: SitePage) -> None:
        """
        当前会话确认身份后再读取相应用户详情，Cookie 或令牌中的信息不替代身份校验。

        :param html_text: 当前用户接口的 data JSON
        :raises ValueError: 用户身份无效
        """
        data = json.loads(str(html_text))
        user = data.get("user")
        if not isinstance(user, dict) or not isinstance(user.get("username"), str) or not user["username"].strip():
            raise ValueError("戏台之上 API 未返回有效用户资料")
        self.userid = stageabove.integer(user.get("id"), 1)
        if user.get("enabled") in (False, "no"):
            raise ValueError("戏台之上账号已被禁用")
        self.username = user["username"]
        self._user_detail_page = f"{stageabove.API_PREFIX}/users/{self.userid}"
        self._torrent_seeding_page = (
            f"{stageabove.API_PREFIX}/users/{self.userid}/resources?type=seeding&page=1&per_page={self._size}"
        )

    def _parse_user_detail_info(self, html_text: str) -> None:
        """
        读取本人资料的字节流量、盘缠、等级、注册时间和活动计数。

        :param html_text: 用户详情的 data JSON
        :raises ValueError: 身份不一致或关键统计缺失
        """
        user = json.loads(html_text)
        if stageabove.integer(user.get("id"), 1) != self.userid:
            raise ValueError("戏台之上 API 返回了其他用户的资料")
        stats = user.get("stats")
        if not isinstance(stats, dict):
            raise ValueError("戏台之上 API 用户资料缺少活动统计")
        self.upload = stageabove.integer(user.get("uploaded"))
        self.download = stageabove.integer(user.get("downloaded"))
        self.ratio = round(self.upload / self.download, 3) if self.download else 0.0
        try:
            self.bonus = float(user.get("seedbonus"))
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError("戏台之上 API 盘缠数值无效") from err
        if not math.isfinite(self.bonus):
            raise ValueError("戏台之上 API 盘缠数值无效")
        self.user_level = user.get("class_name") or str(user.get("class", ""))
        self.join_at = time_tools.normalize_datetime(user.get("added"))
        self.leeching = stageabove.integer(stats.get("leeching"))
        self.uploaded = stageabove.integer(stats.get("uploads"))

    def _parse_user_torrent_seeding_info(self, html_text: str, multi_page: bool = False) -> Optional[str]:
        """
        汇总本人做种的全部分页，校验页码、记录数和总数，不把多客户端做种误当重复数据。

        :param html_text: 本人资源列表的 data JSON
        :param multi_page: 是否已进入后续分页
        :return: 下一页的本站相对路径，全部完成时返回 None
        :raises ValueError: 分页结构无效或记录不完整
        """
        data = json.loads(html_text)
        items = data.get("items")
        total = stageabove.integer(data.get("total"))
        if not isinstance(items, list) or (self._seeding_total is not None and total != self._seeding_total):
            raise ValueError("戏台之上 API 做种分页结构无效或总数变化")
        self._seeding_total = total
        self._seeding_page += 1
        if (data.get("type") != "seeding" or stageabove.integer(data.get("page"), 1) != self._seeding_page
                or stageabove.integer(data.get("per_page"), 1) != self._size):
            raise ValueError("戏台之上 API 返回了错误做种分页")
        expected = min(self._size, max(total - (self._seeding_page - 1) * self._size, 0))
        if len(items) != expected:
            raise ValueError("戏台之上 API 做种列表不完整")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("戏台之上 API 做种条目无效")
            stageabove.integer(item.get("torrent_id"), 1)
            self.seeding_size += stageabove.integer(item.get("size"))
        self.seeding += len(items)
        if self.seeding > total or (not items and self.seeding < total):
            raise ValueError("戏台之上 API 做种列表不完整")
        if self.seeding < total:
            return (
                f"/{stageabove.API_PREFIX}/users/{self.userid}/resources"
                f"?type=seeding&page={self._seeding_page + 1}&per_page={self._size}"
            )
        return None

    def _parse_user_traffic_info(self, html_text: str) -> None:
        """
        流量已经从用户详情读取，无需额外请求。

        :param html_text: 保留基类协议的未使用响应
        """

    def _parse_message_unread_links(self, html_text: str, msg_links: list[str]) -> Optional[str]:
        """
        本次适配不读取或改变站内消息。

        :param html_text: 保留基类协议的未使用响应
        :param msg_links: 保留基类协议的消息链接容器
        :return: 无后续消息页
        """
        return None

    def _parse_message_content(self, html_text: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """
        保留消息解析接口，不读取或改变站内消息。

        :param html_text: 保留基类协议的未使用响应
        :return: 三个空值
        """
        return None, None, None
