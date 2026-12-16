"""
验证 SiteSpider 站点字段模板在沙箱中编译与渲染的安全性和兼容性。
"""

from unittest.mock import Mock

import pytest
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment
from pyquery import PyQuery

from app.modules.indexer import spider as spider_module
from app.modules.indexer.spider import SiteSpider

SAMPLE_HTML = """
<table>
  <tr class="torrent-row">
    <td class="title-main">Demo.Movie.2024.1080p</td>
    <td class="title-opt">BluRay</td>
    <td class="tags">HDR</td>
    <td class="subject">国英双语</td>
    <td class="date-cell">2024-05-01 12:30:00</td>
  </tr>
  <tr class="torrent-row">
    <td class="title-main">Second.Movie.2025.2160p</td>
    <td class="title-opt">WEB-DL</td>
    <td class="tags">DV</td>
    <td class="subject">中字</td>
    <td class="date-cell">2025-06-02 08:15:00</td>
  </tr>
</table>
"""

UNSAFE_FIELD_TEMPLATES = [
    "{{ ''.__class__ }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ lipsum.__globals__ }}",
    "{{ fields.__class__.__mro__ }}",
]


def _build_template_indexer(
    *,
    title_template: str = "{{ fields.title_default|replace('.', ' ') }}{% if fields.title_optional %} [{{ fields.title_optional }}]{% endif %}",
    description_template: str = "{% if fields.tags %}[{{ fields.tags }}] {% endif %}{{ fields.subject }}",
    date_template: str = "{{ fields.date_added or fields.date_elapsed }}",
) -> dict:
    """
    构造覆盖 title、description、date 三个 Jinja2 模板字段的离线站点配置。

    :param title_template: 标题字段模板文本
    :param description_template: 副标题字段模板文本
    :param date_template: 发布日期字段模板文本
    :return: 可传入 SiteSpider 的站点索引配置字典
    """
    return {
        "id": "template-site",
        "name": "TemplateSite",
        "domain": "https://tracker.example/",
        "torrents": {
            "list": {"selector": "tr.torrent-row"},
            "fields": {
                "title_default": {"selector": "td.title-main"},
                "title_optional": {"selector": "td.title-opt"},
                "title": {"text": title_template},
                "tags": {"selector": "td.tags"},
                "subject": {"selector": "td.subject"},
                "description": {"text": description_template},
                "date_added": {"selector": "td.date-cell > span"},
                "date_elapsed": {"selector": "td.date-elapsed"},
                "date": {"text": date_template},
            },
        },
    }


def test_site_spider_renders_normal_field_templates_and_reuses_sandbox(monkeypatch) -> None:
    """
    验证正常站点字段模板在 Python 解析路径下输出一致，并复用预编译模板与共享沙箱环境。

    :param monkeypatch: 隔离原生 Rust 解析以覆盖 Python 模板路径的夹具
    """
    monkeypatch.setattr(spider_module.rust_accel, "parse_indexer_torrents", Mock(return_value=None))
    first_spider = SiteSpider(_build_template_indexer())
    second_spider = SiteSpider(_build_template_indexer())

    assert set(first_spider._field_templates) == {"title", "description", "date"}
    assert isinstance(first_spider._field_templates["title"].environment, SandboxedEnvironment)
    assert (
        first_spider._field_templates["title"].environment
        is second_spider._field_templates["title"].environment
    )
    assert (
        first_spider._field_templates["title"].environment
        is first_spider._field_templates["description"].environment
    )

    rows = first_spider.parse(SAMPLE_HTML)

    assert not first_spider.is_error
    assert len(rows) == 2
    assert rows[0]["title"] == "Demo Movie 2024 1080p [BluRay]"
    assert rows[0]["description"] == "[HDR] 国英双语"
    assert rows[0]["pubdate"] == "2024-05-01 12:30:00"
    assert rows[1]["title"] == "Second Movie 2025 2160p [WEB-DL]"
    assert rows[1]["description"] == "[DV] 中字"
    assert rows[1]["pubdate"] == "2025-06-02 08:15:00"


@pytest.mark.parametrize("field_name", ["title", "description", "date"])
@pytest.mark.parametrize("unsafe_template", UNSAFE_FIELD_TEMPLATES)
def test_site_spider_rejects_unsafe_field_templates(
    field_name: str,
    unsafe_template: str,
    monkeypatch,
) -> None:
    """
    验证 title、description、date 任一字段模板访问内部对象时均被沙箱拒绝，
    单字段解析直接抛出 SecurityError，整页解析记录错误并丢弃恶意条目。

    :param field_name: 注入不安全模板的字段名
    :param unsafe_template: 包含不安全属性访问的模板文本
    :param monkeypatch: 隔离原生解析并捕获错误日志的夹具
    """
    monkeypatch.setattr(spider_module.rust_accel, "parse_indexer_torrents", Mock(return_value=None))
    error_log = Mock()
    monkeypatch.setattr(spider_module.logger, "error", error_log)

    kwargs = {f"{field_name}_template": unsafe_template}
    spider = SiteSpider(_build_template_indexer(**kwargs))
    row_query = PyQuery(SAMPLE_HTML, parser="html")("tr.torrent-row").eq(0)

    if field_name == "title":
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_title(row_query)
    elif field_name == "description":
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_description(row_query)
    else:
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_date(row_query, spider.fields["date"])

    rows = spider.parse(SAMPLE_HTML)

    assert rows == []
    assert error_log.call_count == 2


@pytest.mark.parametrize("field_name", ["title", "description", "date"])
def test_site_spider_fallback_compilation_also_uses_sandbox(field_name: str) -> None:
    """
    验证未命中预编译缓存时，三个字段的即时编译回退路径同样经过沙箱拦截。

    :param field_name: 待验证即时编译回退路径的字段名
    """
    kwargs = {f"{field_name}_template": "{{ ''.__class__.__mro__[1].__subclasses__() }}"}
    spider = SiteSpider(_build_template_indexer(**kwargs))
    spider._field_templates.clear()
    row_query = PyQuery(SAMPLE_HTML, parser="html")("tr.torrent-row").eq(0)

    if field_name == "title":
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_title(row_query)
    elif field_name == "description":
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_description(row_query)
    else:
        with pytest.raises(SecurityError):
            spider._SiteSpider__get_date(row_query, spider.fields["date"])
