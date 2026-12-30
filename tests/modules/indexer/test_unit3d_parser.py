"""
验证 Unit3D 站点的用户资料、魔力值和未读站内信解析。
"""

# -*- coding: utf-8 -*-
from unittest.mock import Mock

import pytest

from app.modules.indexer.parser.unit3d import Unit3dSiteUserInfo
from app.runtime.config import settings

MONIKA_URL = "https://monikadesign.uk/"
USER_BASE_HTML = """
<html>
  <body>
    <form action="/logout"></form>
    <a href="/users/monica/settings">设置</a>
    <a href="/bonus/earnings">积分 1,234.5</a>
  </body>
</html>
"""


def _build_parser(url: str = "https://udm.example/") -> Unit3dSiteUserInfo:
    """
    构造一个用于测试的 Unit3D 解析器。

    :param url: 用于识别站点和拼接请求的首页地址
    :return: 使用虚构登录信息的解析器
    """
    return Unit3dSiteUserInfo(
        site_name="莫妮卡",
        url=url,
        site_cookie="test-cookie",
        apikey=None,
        token=None,
    )


def test_unit3d_user_name_is_used_as_valid_userid() -> None:
    """
    解析用户设置链接后，应允许详情页和做种页继续请求。
    """
    parser = _build_parser()

    parser._parse_user_base_info(USER_BASE_HTML)

    assert parser.username == "monica"
    assert parser.userid == "monica"
    assert parser._has_valid_userid()
    assert parser._user_detail_page == "/users/monica"
    assert parser._torrent_seeding_page.startswith("/users/monica/active?")
    assert parser.bonus == 1234.5


def test_unit3d_user_bonus_transaction_link():
    """
    魔力值交易入口仅解析当前用户，忽略其他用户链接。
    """
    parser = _build_parser()
    parser._parse_user_base_info('''<a href="/users/monica/settings">设置</a>
        <a href="/users/other/bonus/transactions/create">999</a>
        <a href="https://monikadesign.uk/users/monica/bonus/transactions/create">33,035,774</a>''')
    assert parser.bonus == 33035774


def test_unit3d_earnings_link_has_priority():
    """
    保留标准 earnings 入口的解析优先级。
    """
    parser = _build_parser()
    parser._parse_user_base_info(USER_BASE_HTML +
                                '<a href="/users/monica/bonus/transactions/create">999</a>')
    assert parser.bonus == 1234.5


def test_monikadesign_reads_only_unread_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    首页没有未读数时从收件箱统计，跨页去重并排除已读、外站和非详情链接。

    :param monkeypatch: 临时启用消息读取并回放各页响应
    """
    parser = _build_parser(MONIKA_URL)
    monkeypatch.setattr(settings, "SITE_MESSAGE", True)
    pages = {
        MONIKA_URL: USER_BASE_HTML,
        f"{MONIKA_URL}users/monica": "",
        f"{MONIKA_URL}mail/inbox": """
            <table class="table"><tbody>
              <tr><td><a href="/users/other">发件人</a></td>
                  <td><a href="https://monikadesign.uk/mail/message/42">审核结果</a></td>
                  <td>刚刚</td><td><span class="label label-danger">新</span></td></tr>
              <tr><td></td><td><a href="/mail/message/41">未读提醒</a></td>
                  <td></td><td><span class="label label-success">已读</span></td></tr>
              <tr><td></td><td><a href="https://other.example/mail/message/40">站外</a></td>
                  <td></td><td><span>未读</span></td></tr>
              <tr><td></td><td><a href="/mail/mark-all-read">操作</a></td>
                  <td></td><td><span>未读</span></td></tr>
            </tbody></table>
            <a rel="next" href="/mail/inbox?page=2">下一页</a>
        """,
        f"{MONIKA_URL}mail/inbox?page=2": """
            <table><tr><td></td><td><a href="/mail/message/42">重复</a></td>
                <td></td><td><span>未读</span></td></tr>
              <tr><td></td><td><a href="/mail/message/39">新消息</a></td>
                <td></td><td><span>未读</span></td></tr></table>
            <a rel="next" href="//other.example/mail/inbox?page=3">下一页</a>
        """,
        f"{MONIKA_URL}mail/message/42": """
            <li class="breadcrumb--active">审核结果</li>
            <div class="block"><h3>Re: 审核结果</h3>
              <div class="row message-headers">
                <div><strong>主题：</strong>Re: 审核结果</div>
                <div><strong>发送时间：</strong> 2026-12-21 09:30:00</div>
              </div>
              <div class="row message-body"><div class="col-sm-12">种子 <b>#42</b><br>已通过。</div></div>
              <form><textarea>回复内容</textarea></form>
            </div>
        """,
        f"{MONIKA_URL}mail/message/39": """
            <div class="block"><h3>Re: 新消息</h3>
              <div class="message-headers"><strong>Sent:</strong> 2026-12-20 18:30:00</div>
              <div class="message-body">欢迎加入</div>
            </div>
        """,
        f"{MONIKA_URL}index.php": "<div>上传量：2 GiB</div>",
        f"{MONIKA_URL}users/monica/active?perPage=100&client=&seeding=include": "",
    }

    def get_page(url: str, **_kwargs: object) -> str:
        """
        每页只允许请求一次，重复请求或访问未知地址时失败。

        :param url: 解析器请求的绝对地址
        :param _kwargs: 页面请求的可选参数
        :return: 对应的离线页面
        """
        return pages.pop(url)

    monkeypatch.setattr(parser, "_get_page_content", get_page)
    parser.parse()

    assert parser.message_unread == 2
    assert parser.message_unread_contents == [
        ("审核结果", "2026-12-21 09:30:00", "种子 #42\n已通过。"),
        ("新消息", "2026-12-20 18:30:00", "欢迎加入"),
    ]
    assert parser.upload == 2 * 1024 ** 3
    assert not pages


@pytest.mark.parametrize("detail", ["", "<form>请重新登录</form>"])
def test_monikadesign_keeps_count_when_detail_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, detail: str,
) -> None:
    """
    收件箱重复返回同一页时停止翻页，详情失效时保留数量供消息链发送提醒。

    :param monkeypatch: 替换收件箱和详情页请求
    :param detail: 无法读取正文的详情响应
    """
    parser = _build_parser(MONIKA_URL)
    parser._parse_user_base_info(USER_BASE_HTML)
    inbox = """
        <table><tr><td></td><td><a href="/mail/message/7">提醒</a></td>
          <td></td><td><span>未读</span></td></tr></table>
        <a href="?page=2" rel="next">下一页</a>
    """
    request = Mock(side_effect=[inbox, inbox, detail])
    monkeypatch.setattr(parser, "_get_page_content", request)

    parser._pase_unread_msgs()

    assert request.call_count == 3
    assert parser.message_unread == 1
    assert parser.message_unread_contents == []


def test_monikadesign_panel_message() -> None:
    """
    面板式站内信从侧栏读取绝对时间，并排除后续的回复区。
    """
    parser = _build_parser(MONIKA_URL)
    inbox = """
        <table><tr><td></td><td><a href="/mail/message/7">提醒</a></td>
          <td></td><td><i class="fa fa-cross text-red"></i></td></tr></table>
    """
    links: list[str] = []
    assert parser._parse_message_unread_links(inbox, links) is None
    assert links == ["/mail/message/7"]
    detail = """
        <main class="page__pm--message">
          <section><h2>Re: 提醒</h2><div class="panel__body"><p>第一行</p><p>第二行</p></div></section>
          <section><h2>回复</h2><div class="panel__body"><form>提交</form></div></section>
          <aside><dl><dd><time datetime="2026-12-20 17:00:00">昨天</time></dd></dl></aside>
        </main>
    """
    assert parser._parse_message_content(detail) == ("提醒", "2026-12-20 17:00:00", "第一行\n第二行")


@pytest.mark.parametrize(("url", "enabled"), [(MONIKA_URL, False), ("https://udm.example/", True)])
def test_unit3d_skips_inbox_outside_monikadesign_refresh(
    monkeypatch: pytest.MonkeyPatch, url: str, enabled: bool,
) -> None:
    """
    关闭站点消息或刷新其他 Unit3D 站点时跳过收件箱。

    :param monkeypatch: 替换页面请求和消息开关
    :param url: 当前站点首页地址
    :param enabled: 是否启用站点消息
    """
    parser = _build_parser(url)
    monkeypatch.setattr(settings, "SITE_MESSAGE", enabled)

    def get_page(url: str, **_kwargs: object) -> str:
        """
        仅允许读取用户资料、流量和做种页。

        :param url: 当前请求的站点地址
        :param _kwargs: 页面请求的可选参数
        :return: 带有登录标记的用户页面
        """
        assert "/mail/" not in url and "messages.php" not in url
        return USER_BASE_HTML

    monkeypatch.setattr(parser, "_get_page_content", get_page)
    parser.parse()

    assert parser.userid == "monica"
    assert parser.message_unread == 0
    assert not parser.message_unread_contents
