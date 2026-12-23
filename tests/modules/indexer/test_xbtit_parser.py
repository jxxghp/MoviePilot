"""
用合成页面验证 XBTIT 身份、资料、活动种子分页及请求隔离。
"""

from html import escape
from unittest.mock import Mock, call

import pytest
from requests import Response

from app.modules.indexer.parser import SiteSchema
from app.modules.indexer.parser.xbtit import XbtitSiteUserInfo

HOME = """
<a href="index.php?page=userdetails&amp;id=99999">other-user</a>
<table class="lista"><tr>
<td><b>Welcome back <span style="color:green">tester</span></b></td>
<td><b>Rank: Athlete</b></td></tr><tr>
<td><a href="index.php?page=usercp&amp;uid=12345">My Panel</a></td>
</tr></table><a href="logout.php">(Logout)</a>
"""
DETAIL = """
<table class="lista">
<tr><td class="header">Username</td><td class="lista"><span>tester</span></td></tr>
<tr><td class="header">Rank</td><td class="lista">Athlete</td></tr>
<tr><td class="header">Joined</td><td class="lista">04/05/2020 07:23:37</td></tr>
<tr><td class="header">Downloaded</td><td class="lista">2 GB</td></tr>
<tr><td class="header">Uploaded</td><td class="lista">1.5 TB</td></tr>
<tr><td class="header">Ratio</td><td class="lista">768.25&nbsp;<img alt="" /></td></tr>
<tr><td class="header">Points</td><td class="lista">12,345.60</td></tr>
</table>
"""


@pytest.fixture
def parser() -> XbtitSiteUserInfo:
    """
    构造仅能使用模拟请求的解析器。

    :return: 无真实网络连接的 XBTIT 解析器
    """
    return XbtitSiteUserInfo(
        site_name="合成站点", url="https://xbtit.test/", site_cookie="synthetic-cookie",
        apikey=None, token=None, request_utils=Mock(),
    )


def _active_page(page: int) -> str:
    """
    生成包含分页、做种、下载、非活动及无关表格的页面。

    :param page: 当前页码，一为首页，二为末页
    :return: 合成活动列表 HTML
    """
    options = "".join(
        f'<option {"selected" if number == page else ""} '
        f'value="index.php?page=usercp&amp;uid=12345&amp;pagename=active&amp;active={number}">'
        f'{number}</option>' for number in (1, 2)
    )
    seeder = ("seed", "1.5 GB", "seeder", "0 KB", "0 KB", "∞", "1,234", "7", "139")
    leecher = ("leech", "2 GB", "leecher", "1 GB", "0 KB", "0", "5", "9", "3")
    stopped = ("stop", "9 GB", "stopped", "0", "0", "0", "20", "30", "50")
    rows = (seeder, leecher, stopped) if page == 1 else (seeder,)
    body = "".join(
        "<tr>" + "".join(f'<td class="lista"><span>{value}</span></td>' for value in row) + "</tr>"
        for row in rows
    )
    header = "".join(f'<td class="header">{label}</td>'
                     for label in ("File", "Size", "Status", "Downloaded", "Uploaded", "Ratio", "S", "L", "C"))
    return (f'<select><option selected value="unrelated">ignore</option></select>'
            f'<form name="change_pageactive"><select name="pages">{options}</select></form>'
            f'<table><tr><td colspan="9"><b>Active Torrents</b></td></tr>'
            f'<tr>{header}</tr>{body}<tr><td>malformed</td></tr></table>'
            f'<table>{body}</table>')


def _response(content: str) -> Response:
    """
    封装由模拟客户端返回的 UTF-8 页面。

    :param content: 合成 HTML 正文
    :return: 状态码为 200 的离线响应
    """
    response = Response()
    response.status_code = 200
    response.encoding = "utf-8"
    response._content = content.encode("utf-8")
    return response


@pytest.mark.parametrize("homepage", [HOME, HOME.replace("&amp;", "&")])
def test_identity_uses_own_panel(parser: XbtitSiteUserInfo, homepage: str) -> None:
    """
    忽略其他用户详情链接，同时支持转义与未转义的个人面板地址。

    :param parser: 隔离解析器
    :param homepage: 两种实体形式的首页
    """
    parser._parse_site_page(homepage)
    parser._parse_user_base_info(homepage)
    assert parser.schema == SiteSchema.Xbtit
    assert (parser.userid, parser.username) == ("12345", "tester")
    assert parser._user_detail_page == "index.php?page=userdetails&id=12345"
    assert parser._user_traffic_page is None
    assert parser._torrent_seeding_page == "index.php?page=usercp&uid=12345&pagename=active&active=1"


def test_detail_fields(parser: XbtitSiteUserInfo) -> None:
    """
    验证详情字段及日月均小于十二时的日期顺序。

    :param parser: 隔离解析器
    """
    parser._parse_user_detail_info(DETAIL)
    assert (parser.username, parser.user_level) == ("tester", "Athlete")
    assert (parser.upload, parser.download) == (int(1.5 * 1024**4), 2 * 1024**3)
    assert (parser.ratio, parser.bonus) == (768.25, 12345.6)
    assert parser.join_at == "2020-05-04 07:23:37"


@pytest.mark.parametrize("ratio,expected", [("∞", 0), ("", 768), ("&nbsp;", 768)])
def test_ratio_empty_or_infinite(parser: XbtitSiteUserInfo, ratio: str, expected: float) -> None:
    """
    无限分享率使用零值，空白分享率使用流量回退。

    :param parser: 隔离解析器
    :param ratio: 页面分享率文本
    :param expected: 预期分享率
    """
    parser._parse_user_traffic_info(DETAIL.replace("768.25", ratio))
    assert parser.ratio == expected


def test_missing_fields_and_invalid_date(parser: XbtitSiteUserInfo) -> None:
    """
    缺失字段保留身份且零下载不除零，无效日期不阻断流量解析。

    :param parser: 隔离解析器
    """
    parser.userid = "12345"
    parser._parse_user_base_info("<html></html>")
    parser._parse_user_traffic_info("<html></html>")
    assert parser.username == "12345" and parser.ratio == 0
    parser._parse_user_traffic_info(DETAIL.replace("04/05/2020 07:23:37", "invalid"))
    assert parser.join_at is None and parser.download == 2 * 1024**3


def test_active_pages_accumulate(parser: XbtitSiteUserInfo) -> None:
    """
    只统计活动列表，做种明细不包含下载行，分页不覆盖前页统计。

    :param parser: 隔离解析器
    """
    parser._parse_site_page(HOME)
    size = int(1.5 * 1024**3)
    assert parser._parse_user_torrent_seeding_info(_active_page(1)) == (
        "index.php?page=usercp&uid=12345&pagename=active&active=2"
    )
    assert (parser.seeding, parser.seeding_size, parser.seeding_info) == (1, size, [[1234, size]])
    assert (parser.leeching, parser.leeching_size, parser.completed) == (1, 2 * 1024**3, 142)
    assert parser._parse_user_torrent_seeding_info(_active_page(2), multi_page=True) is None
    assert (parser.seeding, parser.seeding_size, parser.seeding_info) == (2, 2 * size, [[1234, size]] * 2)
    assert (parser.leeching, parser.leeching_size, parser.completed) == (1, 2 * 1024**3, 281)


@pytest.mark.parametrize("next_route", [
    "https://other.test/index.php?page=usercp&uid=12345&pagename=active&active=2",
    "index.php?page=usercp&uid=99999&pagename=active&active=2",
    "index.php?page=usercp&uid=12345&pagename=active&active=3",
])
def test_pagination_rejects_unrelated_routes(parser: XbtitSiteUserInfo, next_route: str) -> None:
    """
    不跟随跨站、其他用户或跳号的分页地址。

    :param parser: 隔离解析器
    :param next_route: 不允许跟随的分页选项
    """
    parser._parse_site_page(HOME)
    content = _active_page(1).replace(
        "index.php?page=usercp&amp;uid=12345&amp;pagename=active&amp;active=2", escape(next_route)
    )
    assert parser._parse_user_torrent_seeding_info(content) is None


def test_missing_identity_clears_pages(parser: XbtitSiteUserInfo) -> None:
    """
    无个人面板时不复用旧身份或详情页面。

    :param parser: 隔离解析器
    """
    parser._parse_site_page(HOME)
    parser._parse_site_page('<a href="index.php?page=userdetails&amp;id=99999">other-user</a>')
    assert parser.userid is None and parser.err_msg == "未获取到用户ID"
    assert parser._user_detail_page is parser._user_traffic_page is parser._torrent_seeding_page is None


def test_empty_pages_and_messages(parser: XbtitSiteUserInfo) -> None:
    """
    空响应不抛异常，未支持的消息入口保持无操作。

    :param parser: 隔离解析器
    """
    parser._parse_user_base_info("")
    parser._parse_user_detail_info("")
    assert parser._parse_user_torrent_seeding_info("") is None
    links = []
    assert parser._parse_message_unread_links("", links) is None
    assert not links
    assert parser._parse_message_content("") == (None, None, None)


def test_parse_requests_each_page_once(parser: XbtitSiteUserInfo) -> None:
    """
    使用真实基类流程验证登录、详情、两页活动列表及客户端关闭。

    :param parser: 隔离解析器
    """
    request = Mock(get_res=Mock(side_effect=[_response(content) for content in (
        HOME, DETAIL, _active_page(1), _active_page(2)
    )]))
    parser._request_utils = request
    parser.parse()
    assert parser.err_msg is None and parser.username == "tester"
    assert (parser.seeding, parser.leeching, parser.completed) == (2, 1, 281)
    assert [entry.kwargs["url"] for entry in request.get_res.call_args_list] == [
        "https://xbtit.test/", "https://xbtit.test/index.php?page=userdetails&id=12345",
        "https://xbtit.test/index.php?page=usercp&uid=12345&pagename=active&active=1",
        "https://xbtit.test/index.php?page=usercp&uid=12345&pagename=active&active=2",
    ]
    request.close.assert_called_once_with()
    assert request.mock_calls[-1] == call.close()


def test_parse_logged_out_stops_requests(parser: XbtitSiteUserInfo) -> None:
    """
    未登录页面只请求首页，并关闭模拟客户端。

    :param parser: 隔离解析器
    """
    request = Mock(get_res=Mock(return_value=_response("<html>Login</html>")))
    parser._request_utils = request
    parser.parse()
    assert parser.err_msg and parser.userid is None
    request.get_res.assert_called_once()
    request.close.assert_called_once_with()
