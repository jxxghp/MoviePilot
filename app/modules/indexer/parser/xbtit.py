"""
解析 XBTIT 站点的用户资料、流量及分页活动种子。
"""

import re
from datetime import datetime
from html import unescape
from typing import Optional

from lxml import etree

from app.foundation import text as text_tools
from app.modules.indexer.parser import MessageContent, SitePage, SiteParserBase, SiteSchema


class XbtitSiteUserInfo(SiteParserBase):
    """
    通过 Cookie 页面读取 XBTIT 用户资料，不支持站内消息。

    :cvar schema: XBTIT 站点框架标识
    """

    schema = SiteSchema.Xbtit

    def _parse_site_page(self, html_text: SitePage) -> None:
        """
        从个人面板链接取得当前用户 ID 并配置后续页面。

        :param html_text: 包含个人面板链接的首页 HTML
        :return: 无返回值，缺少身份时清空页面并记录错误
        """
        match = re.search(r"page=usercp&uid=(\d+)", unescape(self._prepare_html_text(html_text)))
        self.userid = match.group(1) if match else None
        self._user_traffic_page = None
        if not self.userid:
            self.err_msg = "未获取到用户ID"
            self._user_detail_page = None
            self._torrent_seeding_page = None
            return
        self._user_detail_page = f"index.php?page=userdetails&id={self.userid}"
        self._torrent_seeding_page = f"index.php?page=usercp&uid={self.userid}&pagename=active&active=1"

    def _parse_user_base_info(self, html_text: SitePage) -> None:
        """
        从欢迎栏提取用户名，缺失时使用用户 ID 占位。

        :param html_text: 站点首页 HTML
        :return: 无返回值，更新基础用户名
        """
        self.username = str(self.userid) if self.userid is not None else None
        document = etree.HTML(self._prepare_html_text(html_text))
        if document is None:
            return
        names = document.xpath('//b[contains(text(), "Welcome back")]/span[1]')
        if names:
            self.username = unescape("".join(names[0].itertext())).strip() or self.username

    def _parse_user_detail_info(self, html_text: str) -> None:
        """
        复用详情表格解析用户资料和流量，避免重复请求。

        :param html_text: 用户详情页 HTML
        :return: 无返回值，更新用户统计
        """
        self._parse_user_traffic_info(html_text)

    def _parse_user_traffic_info(self, html_text: str) -> None:
        """
        读取详情表格，注册时间按日/月/年解释，无限分享率沿用零值约定。

        :param html_text: 用户详情页 HTML
        :return: 无返回值，缺失字段保留原值，缺失分享率按流量计算
        """
        document = etree.HTML(html_text)
        if document is None:
            return
        fields = {}
        for label in document.xpath('//td[contains(concat(" ", normalize-space(@class), " "), " header ")]'):
            values = label.xpath('following-sibling::td[1]'
                                 '[contains(concat(" ", normalize-space(@class), " "), " lista ")]')
            if values:
                fields[unescape("".join(label.itertext())).strip()] = unescape(
                    "".join(values[0].itertext())
                ).strip()
        self.username = fields.get("Username") or self.username
        self.user_level = fields.get("Rank") or self.user_level
        if fields.get("Joined"):
            try:
                self.join_at = datetime.strptime(fields["Joined"], "%d/%m/%Y %H:%M:%S").strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            except ValueError:
                self.join_at = None
        if "Downloaded" in fields:
            self.download = self.num_filesize(fields["Downloaded"])
        if "Uploaded" in fields:
            self.upload = self.num_filesize(fields["Uploaded"])
        self.ratio = (text_tools.parse_float(fields["Ratio"].replace("∞", "0")) if fields.get("Ratio")
                      else self.upload / self.download if self.download else 0.0)
        if "Points" in fields:
            self.bonus = text_tools.parse_float(fields["Points"])

    def _parse_user_torrent_seeding_info(self, html_text: str, multi_page: bool = False) -> Optional[str]:
        """
        累计活动种子，下载行不计入做种明细，完成数累计各行 C 列。

        :param html_text: 当前活动种子页 HTML
        :param multi_page: 是否为后续页面；各页均累加到实例统计
        :return: 同一用户活动列表的连续下一页相对地址，无后续页时返回 None
        """
        document = etree.HTML(html_text)
        if document is None:
            return None
        rows = document.xpath('//td[normalize-space()="Active Torrents"]/ancestor::table[1]'
                              '//tr[count(td)=9]')
        for row in rows:
            cells = [unescape("".join(cell.itertext())).strip() for cell in row.xpath("./td")]
            status = cells[2].lower()
            if status not in ("seeder", "leecher"):
                continue
            size = self.num_filesize(cells[1])
            if status == "seeder":
                self.seeding += 1
                self.seeding_size += size
                self.seeding_info.append([text_tools.parse_int(cells[6]), size])
            else:
                self.leeching += 1
                self.leeching_size += size
            self.completed += text_tools.parse_int(cells[8])
        for select in document.xpath('//select[option[@selected]]'):
            pages = []
            current = None
            for option in select.xpath("./option"):
                route = unescape(option.get("value", ""))
                match = re.fullmatch(
                    rf"index\.php\?page=usercp&uid={self.userid}&pagename=active&active=(\d+)", route
                )
                if match:
                    page = int(match.group(1))
                    pages.append((page, route))
                    if option.get("selected") is not None:
                        current = page
            if current is not None:
                return next((route for page, route in pages if page == current + 1), None)
        return None

    def _parse_message_unread_links(self, html_text: str, msg_links: list[str]) -> None:
        """
        不解析 XBTIT 未读消息。

        :param html_text: 未使用的消息列表 HTML
        :param msg_links: 调用方的消息链接列表，保持不变
        :return: 返回 None，停止翻页
        """
        return None

    def _parse_message_content(self, html_text: str) -> MessageContent:
        """
        返回不支持的站内消息内容占位。

        :param html_text: 未使用的消息详情 HTML
        :return: 标题、时间和内容均为 None 的三元组
        """
        return None, None, None
