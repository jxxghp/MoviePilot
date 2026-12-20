# -*- coding: utf-8 -*-
"""
解析 Rousi.pro PeerGo 站点的用户资料、流量和做种信息。
"""

import json
from typing import Any, Optional, Tuple
from urllib.parse import urljoin

from app.adapters.network.http import RequestUtils
from app.domain import site as site_rules
from app.foundation import temporal as time_tools
from app.modules.indexer.parser import SitePage, SiteParserBase, SiteSchema
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

_WORKGROUP_TITLE_SUFFIXES = {
    "membership_ended": "资格已结束",
    "marked": "月度未达标标记",
}
_RATIO_WATCH_TITLES = {
    "watching": "分享率观察中",
    "grace_started": "分享率观察期已开始",
    "warning": "分享率预警",
    "download_restricted": "分享率不达标，下载已受限",
    "satisfied": "分享率观察已达标",
    "manually_cleared": "分享率观察已手动解除",
}
_HNR_STATUS_TITLES = {
    "grace_started": "H&R 宽限期已开始",
    "download_restricted": "H&R 下载已受限",
    "satisfied": "H&R 已达标",
}
_HNR_APPEAL_TITLES = {
    "appeal_approved": "H&R 申诉已批准",
    "appeal_rejected": "H&R 申诉已驳回",
}
_NOTIFICATION_PAGE_LIMIT = 50


def _coerce_notification_count(value: Any) -> Optional[int]:
    """
    安全转换通知接口的计数字段，兼容整数、数字字符串与异常响应信封。

    网关异常或上游字段类型变化时，``unread_count``/``total`` 可能返回
    ``"abc"``、``"3.0"``、对象或数组；直接 ``int()`` 会抛异常并击穿整站
    用户资料刷新。无法可靠转换时返回 None，由调用方按实际条目数降级。

    :param value: 接口返回的计数字段原始值
    :return: 非负整数；无法可靠转换或为负数时返回 None
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                return None
            if not number.is_integer() or number < 0:
                return None
            return int(number)
        return parsed if parsed >= 0 else None
    return None


def _notification_field(item: dict[str, Any], key: str) -> str:
    """
    读取通知条目中的文本字段。

    :param item: 通知条目
    :param key: 字段名
    :return: 字段文本；缺失或为空时返回空字符串
    """
    return str(item.get(key) or "")


def _amount_notification_title(item: dict[str, Any], kind: str) -> str:
    """
    生成魔力值打赏或赠送通知标题。

    :param item: 通知条目
    :param kind: 通知类型，content_tip 或 member_gift
    :return: 可读标题
    """
    if kind == "content_tip":
        prefix, action = "content_tip", "打赏"
    else:
        prefix, action = "member_gift", "赠送"
    sender = item.get(f"{prefix}_sender_display_name") or item.get(f"{prefix}_sender_username") or "站点成员"
    amount = item.get(f"{prefix}_net_amount")
    amount_text = str(amount) if amount is not None else ""
    return f"收到 {sender} {action}的 {amount_text} 魔力值"


class RousiSiteUserInfo(SiteParserBase):
    """
    Rousi.pro PeerGo 用户数据解析器。

    使用具有 profile:read 权限的个人 API Key 访问兼容资料接口。
    """

    schema = SiteSchema.RousiPro
    request_mode = "apikey"

    def _parse_site_page(self, html_text: SitePage) -> None:
        """
        配置 API 请求地址和请求头。
        使用 PeerGo MoviePilot 兼容的 /profile 接口获取用户信息。
        """
        self._base_url = f"https://{site_rules.extract_domain(self._site_url)}"
        self._user_basic_page = "api/v1/profile"
        self._user_basic_params = {}
        self._user_basic_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.apikey}",
        }

        # Rousi.pro API v1 在单个接口返回所有信息，无需额外页面
        self._user_traffic_page = None
        self._user_detail_page = None
        self._torrent_seeding_page = None
        self._user_mail_unread_page = None
        self._sys_mail_unread_page = None

    def _parse_logged_in(self, html_text: str) -> bool:
        """
        判断是否登录成功。
        API 认证模式下，通过 HTTP 状态码判断，此处始终返回 True
        """
        return True

    def _parse_user_base_info(self, html_text: SitePage) -> None:
        """
        解析用户基本信息。
        通过 API v1 接口获取用户完整信息，包括上传下载量、做种数据等

        API 响应示例：
        {
            "code": 0,
            "message": "success",
            "data": {
                "id": 1,
                "username": "example",
                "level_text": "Lv.5",
                "registered_at": "2024-01-01T00:00:00Z",
                "uploaded": 1073741824,
                "downloaded": 536870912,
                "ratio": 2.0,
                "karma": 1000.5,
                "seeding_leeching_data": {
                    "seeding_count": 10,
                    "seeding_size": 10737418240,
                    "leeching_count": 2,
                    "leeching_size": 2147483648
                }
            }
        }
        """
        if not html_text:
            return

        try:
            if isinstance(html_text, dict):
                raise TypeError("the JSON object must be str, bytes or bytearray, not dict")
            data = json.loads(html_text)
        except json.JSONDecodeError:
            logger.error(f"{self._site_name} JSON 解析失败")
            return

        if not isinstance(data, dict):
            self.err_msg = "用户数据响应结构无效"
            logger.warning(f"{self._site_name} API 响应结构无效")
            return

        if data.get("code") != 0:
            self.err_msg = str(data.get("message") or "未知错误")
            logger.warning(f"{self._site_name} API 错误: {self.err_msg}")
            return

        user_info = data.get("data")
        if not isinstance(user_info, dict):
            return

        # 基本信息
        self.userid = user_info.get("id")
        self.username = user_info.get("username")
        self.user_level = user_info.get("level_text") or user_info.get("role_text")

        # 注册时间：统一格式为 YYYY-MM-DD HH:MM:SS
        registered_at = user_info.get("registered_at")
        join_at = time_tools.normalize_datetime(registered_at) if isinstance(registered_at, str) else None
        if join_at:
            # 确保格式为 YYYY-MM-DD HH:MM:SS (19位)
            if len(join_at) >= 19:
                self.join_at = join_at[:19]
            else:
                self.join_at = join_at

        # 流量信息
        self.upload = int(user_info.get("uploaded") or 0)
        self.download = int(user_info.get("downloaded") or 0)
        self.ratio = round(float(user_info.get("ratio") or 0), 2)

        # 魔力值（站点称为 karma）
        self.bonus = float(user_info.get("karma") or 0)

        # 做种/下载中数据
        sl_data = user_info.get("seeding_leeching_data", {})
        self.seeding = int(sl_data.get("seeding_count") or 0)
        self.seeding_size = int(sl_data.get("seeding_size") or 0)
        self.leeching = int(sl_data.get("leeching_count") or 0)
        self.leeching_size = int(sl_data.get("leeching_size") or 0)

    def _parse_user_traffic_info(self, html_text: str) -> None:
        """
        解析用户流量信息。
        Rousi.pro API v1 在 _parse_user_base_info 中已完成所有解析，此方法无需实现
        """
        pass

    def _parse_user_detail_info(self, html_text: str) -> None:
        """
        解析用户详细信息。
        Rousi.pro API v1 在 _parse_user_base_info 中已完成所有解析，此方法无需实现
        """
        pass

    def _parse_user_torrent_seeding_info(self, html_text: str, multi_page: Optional[bool] = False) -> Optional[str]:
        """
        解析用户做种信息。
        Rousi.pro API v1 在 _parse_user_base_info 中已通过 seeding_leeching_data 获取做种数据

        :param html_text: 页面内容
        :param multi_page: 是否多页数据
        :return: 下页地址（无下页返回 None）
        """
        return None

    def _parse_message_unread_links(self, html_text: str, msg_links: list[str]) -> Optional[str]:
        """
        解析未读消息链接。
        Rousi.pro API v1 暂未提供消息相关接口

        :param html_text: 页面内容
        :param msg_links: 消息链接列表
        :return: 下页地址（无下页返回 None）
        """
        return None

    def _parse_message_content(self, html_text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        解析消息内容。
        Rousi.pro 通知正文已由 _pase_unread_msgs 读取通知接口时生成。

        :param html_text: 页面内容
        :return: (标题, 日期, 内容)
        """
        return None, None, None

    def _pase_unread_msgs(self) -> None:
        """
        读取 Rousi.pro 站内未读通知。

        通知接口使用站点登录会话 Cookie 鉴权，个人 API Key 无法读取消息；
        未配置 Cookie 时跳过消息解析，不影响 API 用户资料刷新。
        """
        cookie = str(self._site_cookie or "").strip()
        if not cookie:
            logger.debug(f"{self._site_name} 未配置站点 Cookie，跳过站内消息解析")
            return
        notification_items, unread_count = self.__fetch_unread_notifications(cookie)
        self.message_unread = unread_count if unread_count is not None else len(notification_items)
        self.__append_notification_messages(notification_items)

    def __get_notification_page(self, cookie: str, offset: int) -> Optional[dict[str, Any]]:
        """
        读取指定偏移的未读通知分页响应。

        :param cookie: 站点会话 Cookie
        :param offset: 分页偏移量
        :return: 成功时返回响应 JSON 对象，失败时返回 None
        """
        headers = {"Accept": "application/json, text/plain, */*"}
        if self._ua:
            headers["User-Agent"] = self._ua
        res = RequestUtils(
            headers=headers,
            timeout=60,
            proxies=get_runtime_setting("PROXY") if self._proxy else None,
        ).get_res(
            url=urljoin(self._base_url, "api/v1/me/notifications"),
            params={"limit": _NOTIFICATION_PAGE_LIMIT, "offset": offset, "unread_only": "true"},
            cookies=cookie,
        )
        if not res or res.status_code != 200:
            logger.warning(f"{self._site_name} 站点解析消息失败，状态码: {res.status_code if res else '无响应'}")
            return None
        try:
            payload = res.json()
        except TypeError, ValueError:
            logger.warning(f"{self._site_name} 站点消息响应不是有效 JSON")
            return None
        return payload if isinstance(payload, dict) else None

    def __fetch_unread_notifications(self, cookie: str) -> tuple[list[dict[str, Any]], Optional[int]]:
        """
        分页读取站点未读通知。

        :param cookie: 站点会话 Cookie
        :return: 通知条目列表与接口返回的未读数；第一页失败时返回空列表和 None
        """
        offset = 0
        notification_items: list[dict[str, Any]] = []
        unread_count: Optional[int] = None
        count_warning_logged = False
        while True:
            payload = self.__get_notification_page(cookie, offset)
            if payload is None:
                # 首页失败保持空结果契约；后续页失败则保留已取条目。
                return ([], None) if offset == 0 else (notification_items, unread_count)
            if unread_count is None:
                unread_count = _coerce_notification_count(payload.get("unread_count"))
                if unread_count is None and not count_warning_logged:
                    logger.warning(
                        "%s 通知 unread_count 字段无法解析，未读数按实际条目数降级",
                        self._site_name,
                    )
                    count_warning_logged = True
            page_items = payload.get("items")
            if not isinstance(page_items, list) or not page_items:
                break
            notification_items.extend(item for item in page_items if isinstance(item, dict))
            offset += len(page_items)
            total = _coerce_notification_count(payload.get("total"))
            if total is not None and total > 0:
                if offset >= total:
                    break
            elif len(page_items) < _NOTIFICATION_PAGE_LIMIT:
                # total 缺失或非法时按本页是否取满判断末页，避免超过一页的未读被截断。
                break
        return notification_items, unread_count

    def __append_notification_messages(self, notification_items: list[dict[str, Any]]) -> None:
        """
        将未读通知条目转换为待通知消息，并保留去重来源。

        :param notification_items: 通知条目列表
        """
        for item in notification_items:
            if item.get("read_at"):
                continue
            head = self.__format_notification_title(item)
            date = time_tools.normalize_datetime(item.get("created_at"))
            content = self.__format_notification_content(item)
            if not head or not date:
                continue
            logger.debug(f"{self._site_name} 标题 {head} 时间 {date} 内容 {content}")
            notification_id = item.get("id")
            if notification_id is not None:
                self.message_unread_contents.append((head, date, content, f"rousi-notification:{notification_id}"))
            else:
                self.message_unread_contents.append((head, date, content))

    @staticmethod
    def __format_notification_title(item: dict[str, Any]) -> Optional[str]:
        """
        根据通知类型和字段拼接可读标题。

        :param item: 通知条目
        :return: 可读标题；缺少类型时返回 None
        """
        kind = _notification_field(item, "kind").strip()
        if not kind:
            return None
        torrent_title = _notification_field(item, "torrent_title") or "种子"
        templates = {
            "torrent_reseed_requested": "有人请求补种「{torrent_title}」",
            "torrent_reseed_restored": "「{torrent_title}」已恢复做种",
            "torrent_reseed_rewarded": "「{torrent_title}」复活奖励已到账",
            "ratio_appeal": "分享率申诉处理结果",
        }
        if kind in templates:
            return templates[kind].format(torrent_title=torrent_title)
        if kind in ("content_tip", "member_gift"):
            return _amount_notification_title(item, kind)
        if kind == "workgroup_contribution":
            workgroup = item.get("workgroup_kind") or "工作组"
            suffix = _WORKGROUP_TITLE_SUFFIXES.get(
                _notification_field(item, "workgroup_disciplinary_action"), "贡献进度提醒"
            )
            return f"{workgroup}{suffix}"
        if kind == "ratio_watch":
            return _RATIO_WATCH_TITLES.get(_notification_field(item, "ratio_watch_status"), "分享率观察状态更新")
        if kind == "hnr":
            status_title = _HNR_STATUS_TITLES.get(_notification_field(item, "hnr_status"), "H&R 状态更新")
            return f"{status_title}：{torrent_title}"
        if kind == "hnr_appeal":
            status_title = _HNR_APPEAL_TITLES.get(_notification_field(item, "hnr_status"), "H&R 申诉处理结果")
            return f"{status_title}：{torrent_title}"

        outcome = "审核通过" if item.get("outcome") == "published" else "需要修改"
        return f"{outcome}：{torrent_title}"

    @staticmethod
    def __format_notification_content(item: dict[str, Any]) -> str:
        """
        根据通知条目生成可读正文，未知类型回退为移除内部字段后的 JSON。

        :param item: 通知条目
        :return: 通知正文
        """
        kind = str(item.get("kind") or "").strip()
        if kind == "torrent_reseed_requested":
            return "有成员请求补种。如果你仍保留完整文件，可以重新打开原来的种子任务继续做种。"
        if kind == "torrent_reseed_restored":
            return "Tracker 已观测到该种子重新有人做种。你可以在客户端继续下载。"
        if kind == "torrent_reseed_rewarded":
            return "你为该种子的有效做种时长已达标，奖励已记入魔力明细。"
        if kind == "content_tip":
            sender = (
                item.get("content_tip_sender_display_name") or item.get("content_tip_sender_username") or "站点成员"
            )
            amount = item.get("content_tip_net_amount")
            target = item.get("content_tip_target_title")
            content = f"{sender} 打赏了 {amount if amount is not None else ''} 魔力值"
            return f"{content}，目标：{target}" if target else content
        if kind == "member_gift":
            sender = (
                item.get("member_gift_sender_display_name") or item.get("member_gift_sender_username") or "站点成员"
            )
            amount = item.get("member_gift_net_amount")
            return f"{sender} 赠送了 {amount if amount is not None else ''} 魔力值"

        for field in (
            "reason",
            "workgroup_reason",
            "ratio_appeal_response",
            "hnr_appeal_response",
            "member_gift_message",
        ):
            value = item.get(field)
            if value:
                return str(value)

        detail = {key: value for key, value in item.items() if key not in ("id", "read_at", "created_at")}
        return json.dumps(detail, ensure_ascii=False)
