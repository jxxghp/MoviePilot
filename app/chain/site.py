"""
站点连通性、用户数据、Cookie 同步与消息交互编排。
"""

import base64
import re
import threading
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Tuple, Union
from urllib.parse import urljoin

from lxml import etree

from app.application.configuration import get_configured_system_config
from app.application.messaging.site import SiteInteractionHandler
from app.application.rss import RssHelper, ensure_site_rss
from app.application.security.cookie import CookieHelper
from app.application.site.access import site_access_allowed, site_url_access_allowed
from app.application.site.contract import (
    SiteCookieLoginSource,
    SiteMutation,
    SiteRepository,
    SiteSnapshot,
    SiteUserDataMutation,
)
from app.application.site.protocol import SiteConnectionResult, site_domain

# 站点资源包在启动时加载，静态检查环境可能无法解析其实现。
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.chain._interaction import InteractionChainMixin
from app.chain.base import ChainBase
from app.domain import site as site_rules
from app.domain.site import SiteUtils
from app.foundation import size as size_tools
from app.foundation import url as url_tools
from app.foundation.dom import DomUtils
from app.runtime.events import Event, eventmanager
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.message import Message
from app.schemas.site import SiteUserData
from app.schemas.types import EventType, MessageType, NotificationChannel

# 记录当前 CookieCloud 同步内调用 SiteChain.test() 时是否实际校验了站点 Cookie。
_COOKIE_VERIFIED_PROBE: ContextVar[Optional[list[bool]]] = ContextVar(
    "site_cookie_verified_probe",
    default=None,
)


def _normalize_cookie_pairs(cookie: Optional[str]) -> tuple[tuple[str, str], ...]:
    """
    将分号分隔的 Cookie 文本规范化为有序键值对，忽略空白与排列顺序差异。

    :param cookie: 原始 Cookie 请求头文本
    :return: 按键值稳定排序的 Cookie 二元组序列
    """
    if not cookie:
        return ()
    pairs: list[tuple[str, str]] = []
    for segment in str(cookie).split(";"):
        item = segment.strip()
        if not item:
            continue
        if "=" in item:
            name, value = item.split("=", 1)
            pairs.append((name.strip(), value.strip()))
        else:
            pairs.append((item, ""))
    return tuple(sorted(pairs))


class SiteResponsePort(Protocol):
    """
    声明站点链在响应有效期内读取的最小 HTTP 字段。

    :ivar status_code: 站点 HTTP 响应状态码
    :ivar reason: HTTP 状态原因短语，用于连接失败诊断
    :ivar text: 解码后的站点页面或接口正文
    :ivar content: 原始响应字节，用于图标等二进制资源
    """

    status_code: int
    reason: str
    text: str
    content: bytes

    def __bool__(self) -> bool:
        """
        保留 requests.Response 对错误状态返回 False 的兼容语义。

        :return: HTTP 状态小于 400 时为 True，错误状态为 False
        """
        ...

    def json(self) -> Any:
        """
        解析响应 JSON，格式错误继续向调用方抛出。

        :return: 解析后的 JSON 值，格式错误时传播解析异常
        """
        ...


class SiteHttpPort(Protocol):
    """
    声明站点探测所需的同步 HTTP 上下文能力。
    """

    def open(
        self,
        *,
        method: str,
        url: str,
        headers: Optional[Mapping[str, Any]] = None,
        cookie: Optional[str] = None,
        ua: Optional[str] = None,
        proxies: Optional[Mapping[str, Any]] = None,
        timeout: int = 20,
        json_body: Optional[Mapping[str, Any]] = None,
    ) -> AbstractContextManager[Optional[SiteResponsePort]]:
        """
        打开有界响应上下文，退出时必须关闭底层响应。

        :param method: HTTP 请求方法，如 GET 或 POST
        :param url: 站点页面或接口的完整请求地址
        :param headers: 额外请求头，None 表示未提供
        :param cookie: 站点认证 Cookie 文本，None 表示未提供
        :param ua: 本次使用的 User-Agent，None 时使用客户端默认值
        :param proxies: 协议到代理地址的映射，None 表示未指定代理
        :param timeout: 请求超时秒数，默认 20 秒
        :param json_body: JSON 请求体，None 表示不发送 JSON
        :return: 进入后提供响应或 None 的上下文管理器；退出时关闭底层响应
        """
        ...


class SiteBrowserPort(Protocol):
    """
    声明站点连通性测试所需的浏览器渲染能力。
    """

    def render(
        self,
        *,
        url: str,
        cookies: str,
        ua: str,
        proxies: Optional[Mapping[str, Any]],
        timeout: int,
    ) -> Optional[str]:
        """
        在受控浏览器会话内渲染页面并返回源码。

        :param url: 需要浏览器渲染的完整站点地址
        :param cookies: 站点认证 Cookie 文本
        :param ua: 浏览器请求使用的 User-Agent
        :param proxies: 协议到代理地址的映射，None 表示未指定代理
        :param timeout: 浏览器页面访问超时秒数
        :return: 渲染后的页面源码，未取得页面时为 None
        """
        ...


class SiteChallengePort(Protocol):
    """
    声明站点页面挑战识别能力。
    """

    def detected(self, html_text: str) -> bool:
        """
        返回页面是否命中 Cloudflare 等挑战特征。

        :param html_text: 待检测的站点 HTML 页面源码
        :return: 命中 Cloudflare 等浏览器挑战特征时为 True，否则为 False
        """
        ...


class SiteCookieCloudPort(Protocol):
    """
    声明 CookieCloud 同步入口的最小能力。
    """

    def download(self) -> Tuple[Optional[dict[str, str]], str]:
        """
        下载并解密按站点域名聚合的 Cookie。

        :return: 按站点域名聚合的 Cookie 映射与错误说明；配置或请求失败时映射为 None，
            无数据或解密失败时可为空字典，成功时错误说明为空字符串
        """
        ...


@dataclass(frozen=True, slots=True)
class _SiteAccessPorts:
    """
    保存一次原子发布的站点链技术端口。

    :param http: 有界 HTTP 响应访问端口
    :param browser: 站点页面浏览器渲染端口
    :param challenge: 站点页面挑战特征检测端口
    :param cookiecloud: CookieCloud 下载和解密端口
    """

    http: SiteHttpPort
    browser: SiteBrowserPort
    challenge: SiteChallengePort
    cookiecloud: SiteCookieCloudPort


@dataclass(frozen=True, slots=True)
class _SiteConnectionResponse:
    """
    保存 CookieCloud 新站点探测完成后的必要响应数据。

    :param status_code: 新站点探测得到的 HTTP 状态码
    :param text: 已复制的页面正文，用于登录状态与站点数据识别
    """

    status_code: int
    text: str


_site_ports_lock = threading.Lock()
_site_ports: Optional[_SiteAccessPorts] = None


def configure_site_ports(
    *,
    http: SiteHttpPort,
    browser: SiteBrowserPort,
    challenge: SiteChallengePort,
    cookiecloud: SiteCookieCloudPort,
) -> None:
    """
    由启动组合根一次发布站点链的全部技术端口。
    """
    global _site_ports
    ports = _SiteAccessPorts(
        http=http,
        browser=browser,
        challenge=challenge,
        cookiecloud=cookiecloud,
    )
    with _site_ports_lock:
        _site_ports = ports


def reset_site_ports() -> None:
    """
    原子清除站点链端口，支持重复关闭与失败回滚。
    """
    global _site_ports
    with _site_ports_lock:
        _site_ports = None


def _site_ports_snapshot() -> _SiteAccessPorts:
    """
    返回一致端口快照，未装配时稳定失败。
    """
    with _site_ports_lock:
        ports = _site_ports
    if ports is None:
        raise RuntimeError("站点链访问端口尚未由启动组合根装配")
    return ports


def _open_site_response(
    *,
    method: str,
    url: str,
    headers: Optional[Mapping[str, Any]] = None,
    cookie: Optional[str] = None,
    ua: Optional[str] = None,
    proxies: Optional[Mapping[str, Any]] = None,
    timeout: int = 20,
    json_body: Optional[Mapping[str, Any]] = None,
) -> AbstractContextManager[Optional[SiteResponsePort]]:
    """
    通过当前 HTTP 端口打开一个必定有界关闭的响应上下文。

    :param method: HTTP 请求方法
    :param url: 完整请求地址
    :param headers: 额外请求头
    :param cookie: 登录 Cookie
    :param ua: 用户代理字符串
    :param proxies: 代理配置
    :param timeout: 请求超时秒数
    :param json_body: JSON 请求体，None 表示不发送 JSON
    :return: 由调用方进入并负责退出的响应上下文
    """
    return _site_ports_snapshot().http.open(
        method=method,
        url=url,
        headers=headers,
        cookie=cookie,
        ua=ua,
        proxies=proxies,
        timeout=timeout,
        json_body=json_body,
    )


class SiteChain(InteractionChainMixin, ChainBase):
    """
    站点管理处理链
    """

    # 交互处理器类注入，供 InteractionChainMixin 的 parse_callback 委托
    _interaction_handler_type = SiteInteractionHandler

    def refresh_userdata(self, site: Optional[dict[str, Any]] = None) -> Optional[SiteUserData]:
        """
        刷新站点的用户数据

        :param site:  站点
        :return: 用户数据
        """
        if site and not site_access_allowed(site):
            return None
        userdata: SiteUserData = self.run_module("refresh_userdata", site=site)
        if userdata and userdata.userid and site:
            domain = site_domain(
                str(site.get("domain") or site.get("url") or "")
            )
            name = str(site.get("name") or domain)
            # 站点只返回未读数量时无法按消息去重，须在本次写库前与上次落库值比较
            unread_unchanged = bool(userdata.message_unread) and not userdata.message_unread_contents and next((
                # 同一天可能有多条记录且按采集时间倒序返回，只认最近一条成功记录
                item.message_unread for item in self.site_repository.get_userdata_latest()
                if item.domain == domain and not item.err_msg
            ), None) == userdata.message_unread
            self.site_repository.update_userdata(
                domain=domain,
                name=name,
                mutation=SiteUserDataMutation(userdata.model_dump()),
            )
            self.eventmanager.send_event(EventType.SiteRefreshed, {
                "site_id": site.get("id")
            })
            if not unread_unchanged:
                self._post_site_messages(site=site, userdata=userdata)
            # 低分享率警告
            if userdata.ratio and float(userdata.ratio) < 1 and not bool(
                    re.search(r"(贵宾|VIP?)", userdata.user_level or "", re.IGNORECASE)):
                self.post_message(Message(
                    mtype=MessageType.SiteMessage,
                    title="【站点分享率低预警】",
                    text=f"站点 {site.get('name')} 分享率 {userdata.ratio}，请注意！",
                    icon=self._site_notification_icon(site),
                ))
        return userdata

    @staticmethod
    def _site_notification_icon(site: Mapping[str, Any]) -> Optional[str]:
        """
        生成站点通知的来源图标引用，由支持来源图标的渠道交给客户端解析。

        :param site: 站点索引配置
        :return: ``site:<站点ID>`` 引用；站点没有有效编号时返回 None
        """
        site_id = site.get("id")
        return f"site:{site_id}" if isinstance(site_id, int) and site_id > 0 else None

    def _post_site_messages(self, site: dict[str, Any], userdata: SiteUserData) -> None:
        """
        发送站点未读消息，并按解析器提供的来源标识做持久化去重。

        :param site: 站点索引配置
        :param userdata: 本次刷新的站点用户数据
        """
        if not userdata.message_unread:
            return
        if not userdata.message_unread_contents:
            self.post_message(Message(
                mtype=MessageType.SiteMessage,
                title=f"站点 {site.get('name')} 收到 "
                f"{userdata.message_unread} 条新消息，请登陆查看",
                link=site.get("url"),
                icon=self._site_notification_icon(site),
            ))
            return
        for message in userdata.message_unread_contents:
            head, date, content, *metadata = message
            message_source = metadata[0] if metadata else None
            if message_source and self.messageoper.exists_by_source(message_source):
                continue
            msg_title = f"【站点 {site.get('name')} 消息】"
            msg_text = f"时间：{date}\n标题：{head}\n内容：\n{content}"
            self.post_message(Message(
                source=message_source,
                mtype=MessageType.SiteMessage,
                title=msg_title,
                text=msg_text,
                link=site.get("url"),
                icon=self._site_notification_icon(site),
            ))

    def refresh_userdatas(
            self,
            progress_callback: Optional[Callable[..., None]] = None,
    ) -> Optional[Dict[str, SiteUserData]]:
        """
        刷新启用站点的用户数据，并补抓缺失的图标。

        :param progress_callback: 定时服务进度更新回调
        """
        any_site_updated = False
        result: dict[str, SiteUserData] = {}
        sites = [site for site in SitesHelper().get_indexers()
                 if site.get("is_active") and site_access_allowed(site)]
        try:
            missing_icons = self.site_repository.get_missing_icon_site_ids()
        except Exception as error:
            logger.warning(f"查询待补抓图标的站点失败：{type(error).__name__}")
            missing_icons = set()
        total_num = len(sites)
        if progress_callback:
            progress_callback(
                value=0,
                text=f"开始刷新站点数据，共 {total_num} 个站点 ...",
                data={"total": total_num, "finished": 0},
            )
        for index, site in enumerate(sites, start=1):
            if runtime_stop_state.is_system_stopped:
                return None
            if progress_callback:
                progress_callback(
                    value=(index - 1) / total_num * 100 if total_num else 100,
                    text=f"正在刷新站点数据（{index}/{total_num}）{site.get('name')} ...",
                    data={
                        "total": total_num,
                        "finished": index - 1,
                        "current": site.get("id"),
                    },
                )
            userdata = self.refresh_userdata(site)
            site_id = site.get("id")
            if isinstance(site_id, int) and site_id in missing_icons:
                missing_icons.remove(site_id)
                self._recover_site_icon(site_id)
            if userdata and userdata.userid:
                any_site_updated = True
                site_name = str(site.get("name") or site.get("domain") or "")
                if site_name:
                    result[site_name] = userdata
            if progress_callback:
                progress_callback(
                    value=index / total_num * 100 if total_num else 100,
                    text=f"站点数据（{index}/{total_num}）刷新完成",
                    data={"total": total_num, "finished": index},
                )
        if any_site_updated:
            self.eventmanager.send_event(EventType.SiteRefreshed, {
                "site_id": "*"
            })
        if progress_callback:
            progress_callback(value=100, text="站点数据刷新完成")

        return result

    def _recover_site_icon(self, site_id: int) -> None:
        """
        仅从当前站点首页重新发现图标，单站失败不影响后续站点数据刷新。

        :param site_id: 本轮尚未缓存图标内容的站点主键
        """
        try:
            site = self.site_repository.get(site_id)
            if site and site.is_active and site.domain and site_url_access_allowed(site.url):
                self._cache_site_icon(site, site.domain, site.name, site.url)
        except Exception as error:
            logger.warning(f"站点 {site_id} 补抓图标失败：{type(error).__name__}")

    @staticmethod
    def __parse_favicon(
        url: str, cookie: str, ua: str, proxies: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[str, Optional[str]]:
        """
        解析站点图标地址，并读取其 Base64 编码内容。

        :param url: 站点地址
        :param cookie: 站点认证 Cookie 文本
        :param ua: 请求使用的 User-Agent
        :param proxies: 站点配置指定的代理
        :return: 图标完整地址及 Base64 编码内容，读取失败时内容为 None
        """
        favicon_url = urljoin(url, "favicon.ico")
        with _open_site_response(
            method="GET", url=url, cookie=cookie, timeout=30, ua=ua, proxies=proxies
        ) as res:
            if res:
                html_text = res.text
            else:
                logger.error(f"获取站点页面失败：{url_tools.url_origin_for_log(url)}")
                return favicon_url, None
        html = etree.HTML(html_text)
        try:
            if DomUtils.has_child_elements(html):
                fav_link = html.xpath('//head/link[contains(@rel, "icon")]/@href')
                if fav_link:
                    favicon_url = urljoin(url, fav_link[0])

            with _open_site_response(
                method="GET", url=favicon_url, proxies=proxies,
                cookie=cookie if url_tools.UrlUtils.same_origin(url, favicon_url) else None, timeout=15, ua=ua
            ) as res:
                if res and res.content:
                    return favicon_url, base64.b64encode(res.content).decode()
                logger.error(f"获取站点图标失败：{url_tools.url_origin_for_log(favicon_url)}")
        finally:
            if html is not None:
                del html
        return favicon_url, None

    def sync_cookies(
            self,
            manual: bool = False,
            progress_callback: Optional[Callable[..., None]] = None,
    ) -> Tuple[bool, str]:
        """
        通过CookieCloud同步站点Cookie

        :param manual: 是否手动同步
        :param progress_callback: 定时服务进度更新回调
        """

        logger.info("开始同步CookieCloud站点 ...")
        if progress_callback:
            progress_callback(value=0, text="开始下载 CookieCloud 数据 ...")
        cookies, msg = _site_ports_snapshot().cookiecloud.download()
        if not cookies:
            logger.error(f"CookieCloud同步失败：{msg}")
            if progress_callback:
                progress_callback(value=100, text=f"CookieCloud同步失败：{msg}")
            if manual:
                self.messagehelper.put(msg, title="CookieCloud同步失败", role="system", level="error")
            return False, msg
        siteshelper = SitesHelper()
        repository = self.site_repository
        rsshelper = RssHelper()
        total_num = len(cookies)
        update_count = add_count = fail_count = 0
        for index, (domain, cookie) in enumerate(cookies.items(), start=1):
            if runtime_stop_state.is_system_stopped:
                logger.info("系统正在停止，中断CookieCloud同步")
                return False, "系统正在停止，同步被中断"
            if progress_callback:
                progress_callback(
                    value=(index - 1) / total_num * 100 if total_num else 100,
                    text=f"正在同步 CookieCloud 站点（{index}/{total_num}）{domain} ...",
                    data={
                        "total": total_num,
                        "finished": index - 1,
                        "current": domain,
                    },
                )

            indexer = siteshelper.get_indexer(domain)
            site_info = repository.get_by_domain(domain)
            updated, added, failed, should_finalize = self._sync_cookiecloud_domain(
                domain=domain,
                cookie=cookie,
                indexer=indexer,
                site_info=site_info,
                repository=repository,
                rsshelper=rsshelper,
            )
            update_count += updated
            add_count += added
            fail_count += failed
            if not should_finalize:
                continue

            if indexer:
                self.eventmanager.send_event(EventType.SiteUpdated, {
                    "domain": domain,
                })
            if progress_callback:
                progress_callback(
                    value=index / total_num * 100 if total_num else 100,
                    text=f"CookieCloud 站点（{index}/{total_num}）同步完成",
                    data={"total": total_num, "finished": index},
                )
        ret_msg = f"更新了{update_count}个站点，新增了{add_count}个站点"
        if fail_count > 0:
            ret_msg += f"，{fail_count}个站点添加失败，下次同步时将重试，也可以手动添加"
        if manual:
            self.messagehelper.put(ret_msg, title="CookieCloud同步成功", role="system", level="success")
        logger.info(f"CookieCloud同步成功：{ret_msg}")
        if progress_callback:
            progress_callback(value=100, text=f"CookieCloud同步成功：{ret_msg}")
        return True, ret_msg

    def _sync_cookiecloud_domain(
            self,
            domain: str,
            cookie: str,
            indexer: Optional[dict[str, Any]],
            site_info: Optional[SiteSnapshot],
            repository: SiteRepository,
            rsshelper: RssHelper,
    ) -> Tuple[int, int, int, bool]:
        """
        处理单个域名，并返回计数与是否继续发送更新事件。
        """
        if site_info and not site_info.is_active:
            return 0, 0, 0, False
        if indexer and (not site_access_allowed(indexer) or (
            site_info is None and site_rules.is_music_only_site(indexer)
        )):
            # 纯音乐站点由用户手工接入，CookieCloud 不发起探测或自动创建。
            return 0, 0, 0, False
        if site_info and site_info.is_active:
            if self._should_skip_cookiecloud_update(domain, cookie, site_info):
                if not site_info.public and not str(site_info.rss or "").strip():
                    ensure_site_rss(domain, repository, helper=rsshelper)
                return 0, 0, 0, False
            logger.info(f"更新站点 {domain} Cookie ...")
            updated = repository.update_cookie(domain=domain, cookies=cookie)
            if updated.success:
                ensure_site_rss(domain, repository, helper=rsshelper)
            return 1, 0, 0, True
        if not indexer:
            return 0, 0, 0, True
        if self._cookiecloud_blacklisted(domain):
            logger.warning(f"站点 {domain} 已在黑名单中，不添加站点")
            return 0, 0, 0, False
        domain_url = self._cookiecloud_indexer_domain(indexer, domain)
        login_url = site_rules.resolve_page_url(domain_url, indexer.get("login_path"))
        proxy, response = self._cookiecloud_connect(login_url, cookie, indexer)
        if response is None:
            return 0, 0, 1, False
        if response.status_code not in [200, 500, 403]:
            logger.warning(f"站点 {indexer.get('name')} 连接状态码：{response.status_code}，无法添加站点")
            return 0, 0, 1, False
        if not indexer.get("public") and not SiteUtils.is_logged_in(response.text):
            logger.warning(f"站点 {indexer.get('name')} 登录失败，无法添加站点")
            return 0, 0, 1, False
        added = repository.add(SiteMutation({
            "name": indexer.get("name"),
            "url": domain_url,
            "domain": domain,
            "cookie": cookie,
            "rss": None,
            "proxy": 1 if proxy else 0,
            "public": 1 if indexer.get("public") else 0,
        }))
        if not added.success:
            logger.warning(f"站点 {domain} 添加失败：{added.message}")
            return 0, 0, 1, False
        ensure_site_rss(domain, repository, helper=rsshelper)
        return 0, 1, 0, True

    def _should_skip_cookiecloud_update(
            self,
            domain: str,
            cookie: str,
            site_info: SiteSnapshot,
    ) -> bool:
        """
        判断已激活站点是否可直接跳过 CookieCloud 的 Cookie 覆盖。

        仅当连通性测试通过且本次检测实际校验了 Cookie 登录态（或公开站点无需登录）时直接跳过；
        对于仅通过 API Key 或 Token 探活的适配器，若 CookieCloud 携带了与本地不同的非空 Cookie，
        仍需写入更新，避免依赖 Cookie 的签到等功能在过期后无法自愈。

        :param domain: 规范化站点域名
        :param cookie: CookieCloud 拉取到的 Cookie 文本
        :param site_info: 当前已保存的站点快照
        :return: True 表示跳过写入，False 表示应写入 CookieCloud Cookie
        """
        probe: list[bool] = []
        token = _COOKIE_VERIFIED_PROBE.set(probe)
        try:
            status, _ = self.test(domain)
        finally:
            _COOKIE_VERIFIED_PROBE.reset(token)
        if not status:
            return False
        cookie_verified = probe[-1] if probe else True
        if site_info.public or cookie_verified:
            logger.info(f"站点【{site_info.name}】连通性正常，不同步CookieCloud数据")
            return True
        incoming_cookie = str(cookie or "").strip()
        if not incoming_cookie:
            logger.info(f"站点【{site_info.name}】连通性正常，CookieCloud 无有效 Cookie，不同步CookieCloud数据")
            return True
        if _normalize_cookie_pairs(getattr(site_info, "cookie", None)) == _normalize_cookie_pairs(incoming_cookie):
            logger.info(f"站点【{site_info.name}】连通性正常且 Cookie 未变化，不同步CookieCloud数据")
            return True
        logger.info(f"站点【{site_info.name}】连通性检测未校验 Cookie，正在同步 CookieCloud 数据 ...")
        return False

    def _cookiecloud_blacklisted(self, domain: str) -> bool:
        """
        判断域名是否命中 CookieCloud 黑名单。
        """
        blacklist = self.runtime_config.cookiecloud_blacklist
        return bool(blacklist) and any(
            site_domain(domain) == site_domain(item)
            for item in str(blacklist).split(",")
        )

    @staticmethod
    def _cookiecloud_indexer_domain(indexer: dict[str, Any], sub_domain: str) -> str:
        """
        根据索引器主域名和扩展域名解析实际访问地址。
        """
        indexer_domain = indexer.get("domain")
        if isinstance(indexer_domain, str) and site_domain(indexer_domain) == sub_domain:
            return indexer_domain
        ext_domains = indexer.get("ext_domains")
        if isinstance(ext_domains, list):
            for ext_domain in ext_domains:
                if isinstance(ext_domain, str) and site_domain(ext_domain) == sub_domain:
                    return ext_domain
        return sub_domain

    def _cookiecloud_connect(
        self, domain_url: str, cookie: str, indexer: dict[str, Any]
    ) -> Tuple[bool, Optional[_SiteConnectionResponse]]:
        """
        连接新站点，必要时通过已配置代理重试。
        """
        ua = site_rules.resolve_site_user_agent(
            indexer.get("ua"),
            getattr(self.runtime_config, "site_user_agent", None),
            self.runtime_config.user_agent,
        )
        with _open_site_response(
            method="GET",
            url=domain_url,
            cookie=cookie,
            ua=ua,
        ) as response:
            if response is not None or not self.runtime_config.proxy_host:
                return False, self._site_connection_response(response)
        logger.info(f"站点 {indexer.get('name')} 初次连接失败，尝试通过代理重试...")
        with _open_site_response(
            method="GET",
            url=domain_url,
            cookie=cookie,
            ua=ua,
            proxies=self.runtime_config.proxy,
        ) as response:
            return True, self._site_connection_response(response)

    @staticmethod
    def _site_connection_response(
        response: Optional[SiteResponsePort],
    ) -> Optional[_SiteConnectionResponse]:
        """
        在关闭响应前投影 CookieCloud 新站点探测所需字段。
        """
        if response is None:
            return None
        return _SiteConnectionResponse(
            status_code=response.status_code,
            text=response.text,
        )

    @eventmanager.register(EventType.SiteUpdated)
    def complete_site_rss(self, event: Event) -> None:
        """
        手工新增、修改或更新 Cookie 提交后，补全缺失的站点 RSS。

        :param event: 已提交的站点更新事件；有效的手工 RSS 不会被覆盖
        """
        data = event.event_data if event and isinstance(event.event_data, dict) else {}
        domain = data.get("domain")
        if not isinstance(domain, str) or not domain:
            return
        if domain.startswith("http"):
            domain = site_domain(domain)
        ensure_site_rss(domain, self.site_repository)

    @eventmanager.register(EventType.SiteUpdated)
    def cache_site_icon(self, event: Event) -> None:
        """
        站点更新后缓存对应图标。

        :param event: 包含站点域名的更新事件
        :return: 无返回值
        """
        if not event:
            return
        event_data = event.event_data if isinstance(event.event_data, dict) else {}
        domain = event_data.get("domain")
        if not domain:
            return
        if str(domain).startswith("http"):
            domain = site_domain(domain)
        repository = self.site_repository
        siteshelper = SitesHelper()
        siteinfo = repository.get_by_domain(domain)
        if not siteinfo:
            logger.warn(f"未维护站点 {domain} 信息！")
            return
        indexer = siteshelper.get_indexer(domain)
        if not indexer:
            logger.warn(f"站点 {domain} 索引器不存在！")
            return
        logger.info(f"开始缓存站点 {indexer.get('name')} 图标 ...")
        icon_domain = indexer.get("domain")
        icon_name = indexer.get("name")
        if not isinstance(icon_domain, str) or not isinstance(icon_name, str):
            logger.warn(f"站点 {domain} 索引器缺少图标域名或名称！")
            return
        self._cache_site_icon(siteinfo, domain, icon_name, icon_domain)

    def _cache_site_icon(self, siteinfo: SiteSnapshot, domain: str, name: str, url: str) -> None:
        """
        抓取图标并在取得内容后写入缓存，失败时保留已有记录。

        :param siteinfo: 提供请求凭据、代理和用户代理的站点快照
        :param domain: 图标缓存使用的站点域名键
        :param name: 站点显示名称
        :param url: 发现图标的首页地址
        """
        icon_url, icon_base64 = self.__parse_favicon(
            url=url,
            cookie=siteinfo.cookie or "",
            proxies=self.runtime_config.proxy if siteinfo.proxy else None,
            ua=site_rules.resolve_site_user_agent(
                siteinfo.ua,
                getattr(self.runtime_config, "site_user_agent", None),
                self.runtime_config.user_agent,
            ),
        )
        if icon_base64 and self.site_repository.update_icon(
            name=name, domain=domain, icon_url=icon_url, icon_base64=icon_base64,
        ):
            logger.info(f"缓存站点 {name} 图标成功")
        else:
            logger.warning(f"缓存站点 {name} 图标失败")

    @eventmanager.register(EventType.SiteUpdated)
    def clear_site_data(self, event: Event) -> None:
        """
        站点更新后清理对应的站点配置。

        :param event: 包含站点域名的更新事件
        :return: 无返回值
        """
        if not event:
            return
        event_data = event.event_data if isinstance(event.event_data, dict) else {}
        domain = event_data.get("domain")
        if not domain:
            return
        domain_host = url_tools.host_label(domain)
        # 查询以"site.domain_host"开头的配置项，并清除
        # SystemConfigService 未提供 all()，无参 get() 经仓库返回全部配置字典
        systemconfig = get_configured_system_config()
        site_keys = systemconfig.get().keys()
        for key in site_keys:
            if key.startswith(f"site.{domain_host}"):
                logger.info(f"清理站点配置：{key}")
                systemconfig.delete(key)

    @eventmanager.register(EventType.SiteUpdated)
    def cache_site_userdata(self, event: Event) -> None:
        """
        站点更新后刷新对应的用户资料。

        :param event: 包含站点域名的更新事件
        :return: 无返回值
        """
        if not event:
            return
        event_data = event.event_data if isinstance(event.event_data, dict) else {}
        domain = event_data.get("domain")
        if not domain:
            return
        if str(domain).startswith("http"):
            domain = site_domain(domain)
        indexer = SitesHelper().get_indexer(domain)
        if not indexer:
            return
        self.refresh_userdata(site=indexer) or {}

    def test(self, url: str) -> Tuple[bool, str]:
        """
        测试站点连通性。

        专属适配器站点通过对应接口校验认证与连通性，其余站点检查网页可达性及
        已保存 Cookie 的登录状态。

        :param url: 站点域名
        :return: 是否连通及连接成功提示或失败原因
        """
        if not site_url_access_allowed(url):
            return False, "音乐功能已关闭"
        domain = site_domain(url)
        repository = self.site_repository
        site_info = repository.get_by_domain(domain)
        if not site_info:
            return False, f"站点【{url}】不存在"

        try:
            start_time = datetime.now()
            indexer = SitesHelper().get_indexer(domain) or {}
            current_site = {field.name: getattr(site_info, field.name) for field in fields(site_info)}
            result: Optional[SiteConnectionResult] = self.run_module(
                "test_site", site={**indexer, **current_site, "domain": site_info.url}, raise_exception=True,
            )
            cookie_verified = False
            if result is None:
                state, message = False, "站点 Module 未提供连接检测结果"
            elif result.supported:
                state, message = result.success, result.message
                cookie_verified = result.cookie_verified
            else:
                state, message = self.__test(
                    replace(
                        site_info,
                        url=site_rules.resolve_page_url(site_info.url, indexer.get("login_path")),
                    )
                )
                cookie_verified = not site_info.public
            probe = _COOKIE_VERIFIED_PROBE.get()
            if probe is not None:
                probe.append(cookie_verified)
            seconds = (datetime.now() - start_time).seconds
            if state:
                repository.success(domain=domain, seconds=seconds)
            else:
                repository.fail(domain)
            return state, message
        except Exception as e:
            return False, f"{str(e)}！"

    def __test(self, site_info: SiteSnapshot) -> Tuple[bool, str]:
        """
        通用站点连通性测试。

        按站点配置以直接请求或浏览器仿真访问页面，并对非公开站点校验 Cookie 登录状态。

        :param site_info: 待检测站点的只读配置快照
        :return: 是否连通及连接成功提示或失败原因
        """
        site_url = site_info.url
        site_cookie = site_info.cookie or ""
        ua = site_rules.resolve_site_user_agent(
            site_info.ua,
            getattr(self.runtime_config, "site_user_agent", None),
            self.runtime_config.user_agent,
        )
        if ua and not site_rules.is_valid_http_header_value(ua):
            logger.warning(
                f"站点【{site_info.name}】请求头 User-Agent 包含非法字符，无法发起连通性测试"
            )
            return False, "站点浏览器标识(UA)包含非法字符，请检查配置！"
        render = site_info.render
        public = site_info.public
        proxies = (self.runtime_config.proxy or {}) if site_info.proxy else {}
        proxy_server = self.runtime_config.proxy_server if site_info.proxy else None
        timeout = site_info.timeout or 60

        if render:
            ports = _site_ports_snapshot()
            page_source = ports.browser.render(
                url=site_url,
                cookies=site_cookie,
                ua=ua,
                proxies=proxy_server,
                timeout=timeout,
            ) or ""
            if not page_source:
                return False, "无法打开网站！"
            if not public and not SiteUtils.is_logged_in(page_source):
                if ports.challenge.detected(page_source):
                    return False, "无法通过Cloudflare！"
                return False, "仿真登录失败，Cookie已失效！"
        else:
            with _open_site_response(
                method="GET",
                url=site_url,
                cookie=site_cookie,
                ua=ua,
                proxies=proxies,
                timeout=timeout,
            ) as res:
                if res is not None and res.status_code in [200, 500, 403]:
                    content = res.text
                    if not public and not SiteUtils.is_logged_in(content):
                        if _site_ports_snapshot().challenge.detected(content):
                            msg = "站点被Cloudflare防护，请打开站点浏览器仿真"
                        elif res.status_code == 200:
                            msg = "Cookie已失效"
                        else:
                            msg = f"错误：{res.status_code} {res.reason}"
                        return False, f"{msg}！"
                    if res.status_code != 200:
                        return False, f"错误：{res.status_code} {res.reason}！"
                elif res is not None:
                    return False, f"错误：{res.status_code} {res.reason}！"
                else:
                    return False, "无法打开网站！"
        return True, "连接成功"

    def _interaction_handler(self) -> "SiteInteractionHandler":
        """
        构造 /sites 交互处理器，Cookie 更新动作由本链提供。
        """
        return SiteInteractionHandler(
            messenger=self,
            cookie_updater=self.update_cookie,
            repository=self.site_repository,
        )

    def remote_disable(self, arg_str: str, channel: NotificationChannel,
                       userid: Optional[Union[str, int]] = None, source: Optional[str] = None) -> None:
        """
        按远程命令中的编号禁用站点，并反馈操作结果。

        :param arg_str: 站点编号文本
        :param channel: 回复消息的渠道
        :param userid: 渠道用户标识，未提供时由渠道决定接收者
        :param source: 消息来源标识
        :return: 无返回值
        """
        if not arg_str:
            return
        arg_str = str(arg_str).strip()
        if not arg_str.isdigit():
            return
        site_id = int(arg_str)
        repository = self.site_repository
        site = repository.get(site_id)
        if not site:
            self.post_message(Message(
                channel=channel,
                title=f"站点编号 {site_id} 不存在！",
                userid=userid,
                save_history=False))
            return
        repository.update(site_id, SiteMutation({"is_active": False}))
        self.remote_list(channel=channel, userid=userid, source=source)

    def remote_enable(self, arg_str: str, channel: NotificationChannel,
                      userid: Optional[Union[str, int]] = None, source: Optional[str] = None) -> None:
        """
        按远程命令中的编号启用站点，并反馈操作结果。

        :param arg_str: 一个或多个站点编号
        :param channel: 回复消息的渠道
        :param userid: 渠道用户标识，未提供时由渠道决定接收者
        :param source: 消息来源标识
        :return: 无返回值
        """
        if not arg_str:
            return
        arg_strs = str(arg_str).split()
        repository = self.site_repository
        for arg_str in arg_strs:
            arg_str = arg_str.strip()
            if not arg_str.isdigit():
                continue
            site_id = int(arg_str)
            site = repository.get(site_id)
            if not site:
                self.post_message(Message(
                    channel=channel,
                    title=f"站点编号 {site_id} 不存在！",
                    userid=userid,
                    save_history=False))
                return
            repository.update(site_id, SiteMutation({"is_active": True}))
        self.remote_list(channel=channel, userid=userid, source=source)

    def update_cookie(self, site_info: SiteCookieLoginSource,
                      username: str, password: str, two_step_code: Optional[str] = None) -> Tuple[bool, str]:
        """
        根据用户名密码更新站点Cookie

        :param site_info: 站点信息
        :param username: 用户名
        :param password: 密码
        :param two_step_code: 二步验证码或密钥
        :return: (是否成功, 错误信息)
        """
        site_id = site_info.id
        site_url = site_info.url
        if site_id is None or not site_url:
            return False, "站点配置不完整"
        result = CookieHelper().get_site_cookie_ua(
            url=site_url,
            username=username,
            password=password,
            two_step_code=two_step_code,
            proxies=self.runtime_config.proxy_server if site_info.proxy else None,
            timeout=site_info.timeout or 60
        )
        if result:
            cookie, ua, msg = result
            if not cookie:
                return False, msg
            updated = self.site_repository.update(site_id, SiteMutation({
                "cookie": cookie,
                "ua": ua
            }))
            if updated is None:
                return False, "站点已删除，Cookie未保存"
            if updated.domain:
                ensure_site_rss(updated.domain, self.site_repository)
            return True, msg
        return False, "未知错误"

    def remote_cookie(self, arg_str: str, channel: NotificationChannel,
                      userid: Optional[Union[str, int]] = None, source: Optional[str] = None) -> None:
        """
        从远程命令读取凭据并更新站点 Cookie。

        :param arg_str: 站点编号、用户名、密码及可选二次验证码
        :param channel: 回复消息的渠道
        :param userid: 渠道用户标识，未提供时由渠道决定接收者
        :param source: 消息来源标识
        :return: 无返回值
        """
        err_title = "请输入正确的命令格式：/site_cookie [id] [username] [password] [2fa_code/secret]，" \
                    "[id]为站点编号，[uername]为站点用户名，[password]为站点密码，[2fa_code/secret]为站点二步验证码或密钥"
        if not arg_str:
            self.post_message(Message(
                channel=channel,
                source=source,
                title=err_title,
                userid=userid,
                save_history=False))
            return
        arg_str = str(arg_str).strip()
        args = arg_str.split()
        two_step_code = None
        if len(args) == 4:
            two_step_code = args[3]
        elif len(args) != 3:
            self.post_message(Message(
                channel=channel,
                source=source,
                title=err_title,
                userid=userid,
                save_history=False))
            return
        raw_site_id = args[0]
        if not raw_site_id.isdigit():
            self.post_message(Message(
                channel=channel,
                source=source,
                title=err_title,
                userid=userid,
                save_history=False))
            return
        site_id = int(raw_site_id)
        site_info = self.site_repository.get(site_id)
        if not site_info:
            self.post_message(Message(
                channel=channel,
                source=source,
                title=f"站点编号 {site_id} 不存在！",
                userid=userid,
                save_history=False))
            return
        self.post_message(Message(
            channel=channel,
            source=source,
            title=f"开始更新【{site_info.name}】Cookie&UA ...",
            userid=userid,
            save_history=False))
        username = args[1]
        password = args[2]
        status, msg = self.update_cookie(site_info=site_info,
                                         username=username,
                                         password=password,
                                         two_step_code=two_step_code)
        if not status:
            logger.error(msg)
            self.post_message(Message(
                channel=channel,
                source=source,
                title=f"【{site_info.name}】 Cookie&UA更新失败！",
                text=f"错误原因：{msg}",
                userid=userid,
                save_history=False))
        else:
            self.post_message(Message(
                channel=channel,
                source=source,
                title=f"【{site_info.name}】 Cookie&UA更新成功",
                userid=userid,
                save_history=False))

    def remote_refresh_userdatas(self, channel: NotificationChannel,
                                 userid: Optional[Union[str, int]] = None, source: Optional[str] = None) -> None:
        """
        刷新站点用户资料并向请求渠道发送流量汇总。

        :param channel: 回复消息的渠道
        :param userid: 渠道用户标识，未提供时由渠道决定接收者
        :param source: 消息来源标识
        :return: 无返回值
        """
        logger.info("收到命令，开始刷新站点数据 ...")
        self.post_message(Message(
            channel=channel,
            source=source,
            title="开始刷新站点数据 ...",
            userid=userid,
            save_history=False,
        ))
        site_datas = self.refresh_userdatas()
        if site_datas:
            messages = {}
            incUploads = 0
            incDownloads = 0
            today_date = datetime.now().strftime("%Y-%m-%d")

            for rand, site in enumerate(site_datas.keys()):
                upload = int(site_datas[site].upload or 0)
                download = int(site_datas[site].download or 0)
                updated_date = site_datas[site].updated_day
                if updated_date and updated_date != today_date:
                    updated_date = f"（{updated_date}）"
                else:
                    updated_date = ""

                if upload > 0 or download > 0:
                    incUploads += upload
                    incDownloads += download
                    messages[upload + (rand / 1000)] = (
                        f"【{site}】{updated_date}\n"
                        + f"上传量：{size_tools.format_compact_size(upload)}\n"
                        + f"下载量：{size_tools.format_compact_size(download)}\n"
                        + "————————————"
                    )
            if incDownloads or incUploads:
                sorted_messages = [messages[key] for key in sorted(messages.keys(), reverse=True)]
                sorted_messages.insert(0, f"【汇总】\n"
                                       f"总上传：{size_tools.format_compact_size(incUploads)}\n"
                                       f"总下载：{size_tools.format_compact_size(incDownloads)}\n"
                                       f"————————————")
                self.post_message(Message(
                    channel=channel,
                    source=source,
                    title="【站点数据统计】",
                    text="\n".join(sorted_messages),
                    userid=userid,
                    save_history=False
                ))
        else:
            self.post_message(Message(
                channel=channel,
                source=source,
                title="没有刷新到任何站点数据！",
                userid=userid,
                save_history=False,
            ))
