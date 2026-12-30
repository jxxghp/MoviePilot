# -*- coding: utf-8 -*-
"""
解析 Unit3D 站点的用户资料、流量、做种信息和未读站内信。
"""

import re
from typing import Optional
from urllib.parse import urlsplit

from lxml import etree

from app.foundation import size as size_tools
from app.foundation import temporal as time_tools
from app.foundation import text as text_tools
from app.foundation.dom import DomUtils
from app.modules.indexer.parser import MessageContent, SitePage, SiteParserBase, SiteSchema


class Unit3dSiteUserInfo(SiteParserBase):
    """
    Unit3D 架构站点的用户信息解析器。
    """

    schema = SiteSchema.Unit3d

    def _parse_user_base_info(self, html_text: SitePage) -> None:
        """
        解析用户名并将 Unit3D 的用户名作为用户标识供后续请求使用。
        """
        html_text = self._prepare_html_text(html_text)
        html = etree.HTML(html_text)
        try:
            tmps = html.xpath('//a[contains(@href, "/users/") and contains(@href, "settings")]/@href')
            if tmps:
                user_name_match = re.search(r"/users/(.+)/settings", tmps[0])
                if user_name_match and user_name_match.group().strip():
                    self.username = user_name_match.group(1)
                    self.userid = self.username
                    self._torrent_seeding_page = f"/users/{self.username}/active?perPage=100&client=&seeding=include"
                    self._user_detail_page = f"/users/{self.username}"

            tmps = html.xpath('//a[contains(@href, "bonus/earnings")]')
            if not tmps and self.username:
                tmps = html.xpath('//a[contains(@href, "/users/") and contains(@href, "/bonus/")]')
                tmps = [link for link in tmps
                        if urlsplit(link.get("href")).path.startswith(f"/users/{self.username}/bonus/")]
            if tmps:
                bonus_text = tmps[0].xpath("string(.)")
                bonus_match = re.search(r"([\d,.]+)", bonus_text)
                if bonus_match and bonus_match.group(1).strip():
                    self.bonus = text_tools.parse_float(bonus_match.group(1))
        finally:
            if html is not None:
                del html

    def _parse_site_page(self, html_text: SitePage) -> None:
        """
        Unit3D 不需要从站点首页解析额外的站点级数据。
        """
        pass

    def _parse_user_detail_info(self, html_text: str) -> None:
        """
        解析用户额外信息，加入时间，等级。

        :param html_text: 当前页面或 API 响应文本
        """
        html = etree.HTML(html_text)
        try:
            if not DomUtils.has_child_elements(html):
                return None

            # 用户等级
            user_levels_text = html.xpath('//div[contains(@class, "content")]//span[contains(@class, "badge-user")]/text()')
            if user_levels_text:
                self.user_level = user_levels_text[0].strip()

            # 加入日期
            join_at_text = html.xpath('//div[contains(@class, "content")]//h4[contains(text(), "注册日期") '
                                      'or contains(text(), "註冊日期") '
                                      'or contains(text(), "Registration date")]/text()')
            if join_at_text:
                self.join_at = time_tools.normalize_datetime(
                    join_at_text[0].replace('注册日期', '').replace('註冊日期', '').replace('Registration date', ''))
        finally:
            if html is not None:
                del html

    def _parse_user_torrent_seeding_info(self, html_text: str, multi_page: Optional[bool] = False) -> Optional[str]:
        """
        做种相关信息。

        :param html_text: 当前页面或 API 响应文本
        :param multi_page: 是否多页数据
        :return: 下页地址
        """
        html = etree.HTML(html_text)
        try:
            if not DomUtils.has_child_elements(html):
                return None

            size_col = 9
            seeders_col = 2
            # 搜索size列
            if html.xpath('//thead//th[contains(@class,"size")]'):
                size_col = len(html.xpath('//thead//th[contains(@class,"size")][1]/preceding-sibling::th')) + 1
            # 搜索seeders列
            if html.xpath('//thead//th[contains(@class,"seeders")]'):
                seeders_col = len(html.xpath('//thead//th[contains(@class,"seeders")]/preceding-sibling::th')) + 1

            page_seeding = 0
            page_seeding_size = 0
            page_seeding_info = []
            seeding_sizes = html.xpath(f'//tr[position()]/td[{size_col}]')
            seeding_seeders = html.xpath(f'//tr[position()]/td[{seeders_col}]')
            if seeding_sizes and seeding_seeders:
                page_seeding = len(seeding_sizes)

                for i in range(0, len(seeding_sizes)):
                    size = size_tools.parse_size(seeding_sizes[i].xpath("string(.)").strip())
                    seeders = text_tools.parse_int(seeding_seeders[i].xpath("string(.)").strip())

                    page_seeding_size += size
                    page_seeding_info.append([seeders, size])

            self.seeding += page_seeding
            self.seeding_size += page_seeding_size
            self.seeding_info.extend(page_seeding_info)

            # 是否存在下页数据
            next_page = None
            next_pages = html.xpath('//ul[@class="pagination"]/li[contains(@class,"active")]/following-sibling::li')
            if next_pages and len(next_pages) > 1:
                page_num = next_pages[0].xpath("string(.)").strip()
                if page_num.isdigit():
                    next_page = f"{self._torrent_seeding_page}&page={page_num}"
        finally:
            if html is not None:
                del html

        return next_page

    def _parse_user_traffic_info(self, html_text: str) -> None:
        """
        解析用户上传量、下载量和分享率。
        """
        html_text = self._prepare_html_text(html_text)
        upload_match = re.search(r"[^总]上[传傳]量?[:：_<>/a-zA-Z-=\"'\s#;]+([\d,.\s]+[KMGTPI]*B)", html_text,
                                 re.IGNORECASE)
        self.upload = size_tools.parse_size(upload_match.group(1).strip()) if upload_match else 0
        download_match = re.search(r"[^总子影力]下[载載]量?[:：_<>/a-zA-Z-=\"'\s#;]+([\d,.\s]+[KMGTPI]*B)", html_text,
                                   re.IGNORECASE)
        self.download = size_tools.parse_size(download_match.group(1).strip()) if download_match else 0
        ratio_match = re.search(r"分享率[:：_<>/a-zA-Z-=\"'\s#;]+([\d,.\s]+)", html_text)
        self.ratio = text_tools.parse_float(ratio_match.group(1)) if (
            ratio_match and ratio_match.group(1).strip()) else 0.0

    def _pase_unread_msgs(self) -> None:
        """
        莫妮卡首页没有可靠的未读数，登录后从收件箱统计，详情不可用时保留未读数量。
        """
        hostname = urlsplit(self._site_url).hostname or ""
        if hostname.removeprefix("www.") != "monikadesign.uk" or not self._has_valid_userid():
            return

        self._user_mail_unread_page = "/mail/inbox"
        self._sys_mail_unread_page = None
        self.message_read_force = True
        super()._pase_unread_msgs()
        self.message_unread_contents = [item for item in self.message_unread_contents if item[2]]

    def _parse_message_unread_links(self, html_text: str, msg_links: list[str]) -> Optional[str]:
        """
        从收件箱状态列识别未读站内信。访问详情会标为已读，仅收集本站的数字消息链接。

        :param html_text: 收件箱页面
        :param msg_links: 按收件箱顺序追加的未读消息路径，跨页去重
        :return: 下一页路径，本页没有新增未读消息时停止翻页
        """
        html = etree.HTML(html_text)
        if html is None:
            return None

        unread_links = html.xpath(
            '//tr[td[4]//span[contains(@class, "label-danger") or normalize-space(.)="未读"'
            ' or normalize-space(.)="未讀" or normalize-space(.)="Unread"]'
            ' or td[4]//i[contains(@class, "fa-cross") or contains(@class, "fa-times")]]/td[2]/a/@href'
        )
        previous_count = len(msg_links)
        for href in unread_links:
            path = href.strip().removeprefix(self._base_url)
            if re.fullmatch(r"/mail/message/[0-9]+", path) and path not in msg_links:
                msg_links.append(path)

        if len(msg_links) == previous_count:
            return None
        next_href = str(html.xpath('string((//a[@rel="next"]/@href)[last()])')).strip()
        next_page = next_href.removeprefix(self._base_url)
        if next_page.startswith("?"):
            next_page = f"/mail/inbox{next_page}"
        if re.fullmatch(r"/mail/inbox\?page=[0-9]+", next_page):
            return next_page
        return None

    def _parse_message_content(self, html_text: str) -> MessageContent:
        """
        提取站内信的原始标题、发送时间和正文，排除回复表单及侧栏操作。

        :param html_text: 站内信详情页
        :return: 标题、时间和正文，缺少正文区域时三项均为 None
        """
        html = etree.HTML(html_text)
        if html is None:
            return None, None, None
        bodies = html.xpath(
            '//div[contains(@class, "message-body")]'
            '|//main[contains(@class, "page__pm--message")]//section[1]/div[contains(@class, "panel__body")]'
        )
        if not bodies:
            return None, None, None

        title = html.xpath('normalize-space(//li[contains(@class, "breadcrumb--active")])')
        if not title:
            heading = html.xpath('normalize-space(//div[contains(@class, "block")]/h3 | //section/h2)')
            title = heading.removeprefix("Re:").strip()
        date = html.xpath(
            'normalize-space((//div[contains(@class, "message-headers")]//strong)[last()]'
            '/following-sibling::text()[1])'
        )
        if not date:
            date = html.xpath('string(//dl//time/@datetime)')

        body = bodies[0]
        etree.strip_elements(body, "script", "style", with_tail=False)
        for tag in body.xpath(".//br | .//p"):
            tag.tail = "\n" + (tag.tail or "")
        content = "\n".join(line.strip() for line in body.xpath("string(.)").splitlines() if line.strip())
        return title or None, date or None, content or None
