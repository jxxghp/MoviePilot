"""
验证RSS 内容获取、解析与种子信息转换。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.application.rss as rss_module
import app.chain.torrents as torrents_module
from app.adapters.network.http import RequestUtils
from app.adapters.system import rust as rust_accel
from app.application.rss import (
    RssHelper,
    configure_rss_ports,
    extract_rss_torrent_metadata,
    reset_rss_ports,
)
from app.application.site.protocol import site_domain
from app.chain.torrents import TorrentsChain
from app.modules.filter import FilterModule


def test_rss_site_domain_prefers_configured_multilevel_domain():
    """
    RSS 站点域名匹配应保留配置中的多级域名，并为普通域名回退。
    """
    assert site_domain("https://u2.dmhy.org/getrss.php") == "u2.dmhy.org"
    assert site_domain("https://tracker.example.com/rss") == "example.com"


def test_rss_helper_decodes_utf8_xml_before_python_parser():
    """
    RSS 解码应先修正 XML 文本，再交给 Python 解析兜底路径处理。
    """
    xml = """
    <?xml version="1.0" encoding="UTF-8"?>
    <rss>
      <channel>
        <item>
          <title><![CDATA[警察故事4：简单任务 2160p]]></title>
          <description><![CDATA[中文简介]]></description>
          <link>https://example.com/details/4</link>
          <pubDate>2026-06-25T10:30:00Z</pubDate>
        </item>
      </channel>
    </rss>
    """.strip()

    class FakeHttpPort:
        """
        测试用 RSS HTTP Port，避免真实网络请求。
        """

        def get(self, **_kwargs):
            """
            返回带错误 HTTP 默认编码的 RSS 响应对象。
            """
            return SimpleNamespace(
                status_code=200,
                content=xml.encode("utf-8"),
                text=xml.encode("utf-8").decode("ISO-8859-1"),
                apparent_encoding="utf-8",
                encoding="ISO-8859-1",
            )

        @staticmethod
        def decode_xml(response, **kwargs):
            """
            复用真实编码策略验证 Port 边界前后的旧行为。
            """
            return RequestUtils.get_decoded_xml_content(response, **kwargs)

    class FakeBrowserPort:
        """
        占位浏览器 Port，本用例不会触达。
        """

        @staticmethod
        def render(**_kwargs):
            """
            拒绝意外浏览器访问。
            """
            raise AssertionError("不应访问浏览器")

    class FakeParserPort:
        """
        关闭原生解析以验证 Python 解析兜底。
        """

        @staticmethod
        def parse(_content, _max_items):
            """
            返回 None 触发 Python 解析。
            """
            return None

    configure_rss_ports(
        http=FakeHttpPort(), browser=FakeBrowserPort(), parser=FakeParserPort()
    )

    try:
        result = RssHelper().parse("https://example.com/rss")
    finally:
        reset_rss_ports()

    assert result[0]["title"] == "警察故事4：简单任务 2160p"
    assert result[0]["description"] == "中文简介"


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_rss_helper_extracts_labels_and_subtitle_in_both_parsers(engine):
    """
    Rust 快速路径与 Python 回退路径均应解析 RSS 中的 tags/labels、torznab 属性及显式副标题。
    """
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <item>
          <title>Clayface 2026 2160p MA WEB-DL DDP5.1 Atmos H.265-DepWeb</title>
          <subtitle><![CDATA[泥面人 2026 简繁中字]]></subtitle>
          <tags>官方,中字,国语</tags>
          <torznab:attr name="tag" value="特效" />
          <torznab:attr name="seeders" value="20" />
          <link>https://example.com/details.php?id=101</link>
          <enclosure url="https://example.com/download.php?id=101" length="1048576" />
          <pubDate>2026-12-09T10:30:00Z</pubDate>
        </item>
        <item>
          <title>Another Show S01E01 1080p WEB-DL</title>
          <subtitle>   </subtitle>
          <small_descr>另一部剧集 第一季</small_descr>
          <tags><tag>中字</tag><tag>中字</tag><tag>官种</tag></tags>
          <labels><label>DIY</label></labels>
          <link>https://example.com/details.php?id=102</link>
          <pubDate>2026-12-09T11:30:00Z</pubDate>
        </item>
        <item>
          <title>Only Tags 2026 1080p</title>
          <tags>中字</tags>
          <link>https://example.com/details.php?id=104</link>
        </item>
        <item>
          <title>Only Subtitle 2026 1080p</title>
          <subtitle>仅副标题</subtitle>
          <link>https://example.com/details.php?id=105</link>
        </item>
        <item>
          <title></title>
          <tags>跳过</tags>
          <link>https://example.com/details.php?id=106</link>
        </item>
        <item>
          <title>Missing Link 2026</title>
          <tags>跳过</tags>
        </item>
        <item>
          <title>No Extra Metadata 2026 1080p</title>
          <description>纯描述</description>
          <link>https://example.com/details.php?id=103</link>
        </item>
      </channel>
    </rss>"""

    class FakeHttpPort:
        """
        返回预置多格式标签 RSS 报文的测试端口。
        """

        @staticmethod
        def get(**_kwargs):
            """
            返回包含标签和副标题的 200 响应。
            """
            return SimpleNamespace(
                status_code=200,
                content=xml.encode("utf-8"),
                text=xml,
                reason="OK",
            )

        @staticmethod
        def decode_xml(response, **_kwargs):
            """
            直接返回 UTF-8 报文文本。
            """
            return response.text

    class FakeBrowserPort:
        """
        占位浏览器端口。
        """

        @staticmethod
        def render(**_kwargs):
            """
            禁止触发浏览器渲染。
            """
            raise AssertionError("不应访问浏览器")

    class SelectableParserPort:
        """
        按测试参数切换 Rust 原生解析或 Python 回退路径。
        """

        @staticmethod
        def parse(content, max_items):
            """
            按参数执行真实 Rust 解析或返回 None 触发 Python 解析。
            """
            if engine == "python":
                return None
            return rust_accel.parse_rss_items(content, max_items)

    configure_rss_ports(
        http=FakeHttpPort(), browser=FakeBrowserPort(), parser=SelectableParserPort()
    )
    try:
        items = RssHelper().parse("https://example.com/rss")
    finally:
        reset_rss_ports()

    assert len(items) == 5
    assert items[0]["subtitle"] == "泥面人 2026 简繁中字"
    assert items[0]["labels"] == ["官方", "中字", "国语", "特效"]
    assert items[1]["subtitle"] == "另一部剧集 第一季"
    assert items[1]["labels"] == ["中字", "官种", "DIY"]
    assert "subtitle" not in items[2]
    assert items[2]["labels"] == ["中字"]
    assert items[3]["subtitle"] == "仅副标题"
    assert "labels" not in items[3]
    assert "subtitle" not in items[4]
    assert "labels" not in items[4]


def test_rust_rss_path_does_not_build_a_second_lxml_tree(monkeypatch):
    """
    Rust 已返回显式副标题和标签时，RSS 快速路径不再重复创建 lxml XML 树。
    """
    xml = """<rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel><item>
        <title>Clayface 2026</title>
        <subtitle>泥面人 2026</subtitle>
        <tags>官方,中字</tags>
        <torznab:attr name="tag" value="特效" />
        <link>https://example.com/1</link>
      </item></channel>
    </rss>"""

    class FakeHttpPort:
        """返回固定 RSS 文本的测试 HTTP 端口。"""

        @staticmethod
        def get(**_kwargs):
            """返回成功的 RSS 响应。"""
            return SimpleNamespace(
                status_code=200,
                content=xml.encode("utf-8"),
                text=xml,
                reason="OK",
            )

        @staticmethod
        def decode_xml(response, **_kwargs):
            """返回响应中的已解码 XML。"""
            return response.text

    class FakeBrowserPort:
        """禁止该用例意外触发浏览器回退。"""

        @staticmethod
        def render(**_kwargs):
            """报告不应发生的浏览器调用。"""
            raise AssertionError("不应访问浏览器")

    class RustParserPort:
        """通过 Rust 适配器执行流式 RSS 解析。"""

        @staticmethod
        def parse(content, max_items):
            """返回带显式扩展字段的 Rust 结果。"""
            return rust_accel.parse_rss_items(content, max_items)

    monkeypatch.setattr(
        rss_module,
        "_parse_xml_root",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Rust RSS 快速路径不应二次解析 XML")
        ),
    )
    configure_rss_ports(
        http=FakeHttpPort(), browser=FakeBrowserPort(), parser=RustParserPort()
    )
    try:
        items = RssHelper().parse("https://example.com/rss")
    finally:
        reset_rss_ports()

    assert items[0]["subtitle"] == "泥面人 2026"
    assert items[0]["labels"] == ["官方", "中字", "特效"]


def test_extract_rss_torrent_metadata_handles_plain_and_rich_html_descriptions():
    """
    短文本描述保留为副标题，整页 HTML 详情不得污染副标题但应提取结构化标签与显式副标题行。
    """
    # 普通短副标题
    desc, labels = extract_rss_torrent_metadata({
        "title": "Clayface 2026 2160p WEB-DL",
        "description": "<p>泥面人 &amp; 2026 国语中字</p>",
    })
    assert desc == "泥面人 & 2026 国语中字"
    assert labels == []

    # 与主标题完全重复的描述不重复填充副标题
    dup_desc, dup_labels = extract_rss_torrent_metadata({
        "title": "Clayface 2026 2160p WEB-DL",
        "description": "Clayface 2026  2160p WEB-DL",
    })
    assert dup_desc is None
    assert dup_labels == []

    # NexusPHP 整页 HTML 详情：跳过正文，仅提取显式标签徽章与副标题/标签行
    rich_html = (
        '<span class="tag-zz">中字</span><span class="label_official">官方</span><br/>'
        '副标题：泥面人 2026 杜比全景声<br/>'
        '标签：国语 / 中字 / 这是一段明显超出标签最大长度限制的说明文字不应被当作标签<br/>'
        '<img src="https://example.com/poster.jpg" /><br/>'
        '◎译　　名 泥面人<br/>MediaInfo: Complete name ...'
    )
    rich_desc, rich_labels = extract_rss_torrent_metadata({
        "title": "Clayface 2026 2160p WEB-DL",
        "description": rich_html,
    })
    assert rich_desc == "泥面人 2026 杜比全景声"
    assert rich_labels == ["中字", "官方", "国语"]

    # 无结构化头部的多行/超长正文不得泄露进副标题
    long_plain = "\n".join(f"第{idx}行详情介绍" for idx in range(1, 6))
    assert extract_rss_torrent_metadata({"title": "Show", "description": long_plain}) == (None, [])
    assert extract_rss_torrent_metadata({"title": "Show", "description": "A" * 250}) == (None, [])
    assert extract_rss_torrent_metadata({"title": "Show", "subtitle": "A" * 250}) == (None, [])

    # 支持嵌套标签序列与忽略空值
    _, nested_labels = extract_rss_torrent_metadata({
        "title": "Show",
        "labels": [None, ["中字", "国语"], "中字, 官方"],
        "tags": "特效",
    })
    assert nested_labels == ["中字", "国语", "官方", "特效"]


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        pytest.param(
            '<p><a href="https://www.themoviedb.org/tv/223911">TMDB</a> · '
            '<a href="https://movie.douban.com/subject/35679839/">豆瓣</a></p>',
            None,
            id="only-media-links",
        ),
        pytest.param(
            '<p>仙逆 第173集 <a href="https://www.themoviedb.org/tv/223911">TMDB</a></p>',
            "仙逆 第173集 TMDB",
            id="subtitle-with-media-link",
        ),
        pytest.param(
            '<a href="https://tracker.example/details.php?id=1">仙逆 第173集</a>',
            "仙逆 第173集",
            id="subtitle-linked-to-details",
        ),
    ],
)
def test_extract_rss_torrent_metadata_ignores_descriptions_with_only_media_links(description, expected):
    """
    仅含影视资料站链接的描述不是副标题，含正文或链接到种子详情页的描述应保留。

    :param description: RSS 条目的原始描述
    :param expected: 预期副标题；没有有效副标题时为 None
    """
    subtitle, labels = extract_rss_torrent_metadata({
        "title": "Renegade Immortal S01E173 2023 2160p WEB-DL H265 DDP2.0-ADWeb",
        "description": description,
    })
    assert subtitle == expected
    assert labels == []


def test_torrents_rss_logs_success_count(monkeypatch):
    """
    RSS 成功解析后应输出每个站点的种子条数，便于排查空结果和限流。
    """
    site = {
        "id": 7,
        "name": "测试PT站",
        "domain": "https://tracker.example/",
        "rss": "https://tracker.example/torrentrss.php",
        "cookie": "c=1",
        "ua": "TestUA",
        "proxy": False,
        "pri": 1,
        "downloader": None,
        "media_type": "movie",
    }
    sites_helper = Mock()
    sites_helper.get_indexer.return_value = site
    monkeypatch.setattr(torrents_module, "SitesHelper", lambda: sites_helper)
    monkeypatch.setattr(
        RssHelper,
        "parse",
        lambda *_args, **_kwargs: [
            {"title": "Clayface 2026 2160p WEB-DL", "link": "https://tracker.example/1"},
            {"title": "Clayface 2026 1080p WEB-DL", "link": "https://tracker.example/2"},
        ],
    )
    info = Mock()
    monkeypatch.setattr(torrents_module.logger, "info", info)

    torrents = TorrentsChain().rss("tracker.example")

    assert len(torrents) == 2
    info.assert_any_call("站点 tracker.example RSS 获取到 2 条种子")


def test_torrents_rss_populates_description_and_labels_for_filter_rules(monkeypatch):
    """
    RSS 订阅模式构造的 TorrentInfo 应携带副标题和标签，使纯英文标题可命中 CNSUB/CNVOI/GZ 规则。
    """
    site = {
        "id": 7,
        "name": "测试PT站",
        "domain": "https://tracker.example/",
        "rss": "https://tracker.example/torrentrss.php?itags=1",
        "cookie": "c=1",
        "ua": "TestUA",
        "proxy": False,
        "pri": 1,
        "downloader": None,
        "media_type": "movie",
    }
    sites_helper = Mock()
    sites_helper.get_indexer.return_value = site
    monkeypatch.setattr(torrents_module, "SitesHelper", lambda: sites_helper)
    monkeypatch.setattr(
        RssHelper,
        "parse",
        lambda *_args, **_kwargs: [
            {
                "title": "Clayface 2026 2160p MA WEB-DL DDP5.1 Atmos H.265-DepWeb",
                "subtitle": "泥面人 2026",
                "description": '<img src="https://tracker.example/poster.jpg" /><br/>◎译 名 泥面人',
                "labels": ["官方", "中字", "国语"],
                "enclosure": "https://tracker.example/download.php?id=501",
                "link": "https://tracker.example/details.php?id=501",
                "size": 1024,
                "pubdate": None,
            },
            {
                "title": "Clayface 2026 2160p MA WEB-DL DDP5.1 Atmos H.265-RawWeb",
                "description": '<img src="https://tracker.example/poster.jpg" /><br/>No tags here',
                "enclosure": "https://tracker.example/download.php?id=502",
                "link": "https://tracker.example/details.php?id=502",
                "size": 1024,
                "pubdate": None,
            },
        ],
    )

    torrents = TorrentsChain().rss("tracker.example")
    assert len(torrents) == 2
    assert torrents[0].description == "泥面人 2026"
    assert torrents[0].labels == ["官方", "中字", "国语"]
    assert torrents[1].description is None
    assert torrents[1].labels == []

    filter_module = object.__new__(FilterModule)
    filter_module.rule_set = dict(FilterModule.builtin_rule_set)
    filter_module.rulehelper = SimpleNamespace(
        get_rule_group_by_media=lambda **_kwargs: [
            SimpleNamespace(name="中字国语官种", rule_string="CNSUB & CNVOI & GZ")
        ]
    )
    matched = filter_module.filter_torrents(
        rule_groups=["中字国语官种"],
        torrent_list=torrents,
    )
    assert [item.title for item in matched] == [torrents[0].title]
