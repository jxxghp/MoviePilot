"""
验证通知模板的独立展示上下文和同步资源限制，不访问外部服务。
"""

import json
from copy import deepcopy
from typing import Optional

import pytest
from jinja2 import Template, TemplateError, filters

from app.application.messaging.message import TemplateContextBuilder
from app.application.messaging.template import sandbox
from app.application.messaging.template.context import (
    MAX_CONTEXT_DEPTH,
    MAX_CONTEXT_ITEMS,
    MAX_TEXT_LENGTH,
    TemplateSnapshot,
    project_context,
)
from app.application.messaging.template.render import TemplateRenderError, render_content, validate_templates
from app.application.messaging.template.sandbox import compile_field, render_field
from app.domain.context import MediaInfo, MusicAlbumInfo, MusicArtistInfo, MusicInfo, MusicRelease, TorrentInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.meta.metavideo import MetaVideo
from app.schemas.file import FileItem
from app.schemas.message import Message
from app.schemas.notification import NotificationTemplate
from app.schemas.tmdb import TmdbEpisode, TmdbEpisodeCrew, TmdbEpisodeGuestStar
from app.schemas.transfer import TransferInfo
from app.schemas.types import ContentType, MediaSource, MediaType, NotificationChannel


@pytest.mark.parametrize("name", ["path", "_label", "__custom__", "site_cookie", "enclosure", "page_url",
                                  "detail_link", "torrent_page_url", "api_token", "apiKey", "raw_data"])
def test_caller_dictionary_keeps_display_fields(name: str) -> None:
    """
    调用方提供的普通字典允许同名展示字段，嵌套私有键仍不可读。
    """
    context = {name: "顶层值", "nested": {name: "内部值"}}
    assert render_field("{{ " + name + " }}", context) == "顶层值"
    if name.startswith("_"):
        assert project_context(context)["nested"] == {}
        with pytest.raises(TemplateError):
            render_field("{{ nested." + name + " }}", context)
    else:
        assert render_field("{{ nested." + name + " }}", context) == "内部值"


def test_raw_torrent_mutation_is_rejected() -> None:
    """
    真实 TorrentInfo 的公开 from_dict 不能借模板修改下游业务对象。
    """
    torrent = TorrentInfo(title="原始标题", site_cookie="credential")
    with pytest.raises((TemplateError, ValueError)):
        render_field("{{ __torrentinfo__.from_dict({'title': '篡改'}) }}", {"__torrentinfo__": torrent})
    assert torrent.title == "原始标题"
    assert torrent.site_cookie == "credential"
    assert render_field("{{ __torrentinfo__.from_dict }}", {"__torrentinfo__": torrent}) == ""


def test_torrent_exclusions_follow_type_across_nested_aliases() -> None:
    """
    按实际类型排除下载凭据、候选标识和动态属性，别名、列表与整体序列化遵守同样规则。
    """
    torrent = TorrentInfo(site_cookie="credential", enclosure="credential", search_resource_id="credential",
                          site_order=3, pri_order=5, site_proxy=True, site_downloader="qb", site_ua="UA")
    setattr(torrent, "extra_field", "credential")
    context = {"__torrentinfo__": torrent, "other": {"rows": [torrent], "enclosure": "展示值"}}
    assert render_field("{{ __torrentinfo__.site_order }}/{{ other.rows[0].pri_order }} "
                        "{{ other.rows[0].site_downloader }} {{ other.enclosure }}", context) == "3/5 qb 展示值"
    assert render_field("{{ __torrentinfo__.site_cookie }}{{ other.rows[0]['enclosure'] }}", context) == ""
    assert "credential" not in render_field("{{ __torrentinfo__ | tojson }} {{ other | tojson }}", context)
    with pytest.raises(TemplateError):
        render_field("{{ __torrentinfo__.__class__ }}", context)


def test_media_and_music_sources_keep_public_fields_without_credentials() -> None:
    """
    四个影视来源及音乐专辑、曲目、艺术家均能展示来源字段，嵌套原文不能带出凭据。
    """
    media = MediaInfo(popularity=8.5, production_companies=[{"name": "电影公司"}], content_rating="PG")
    sources = ("tmdb_info", "douban_info", "bangumi_info", "anilist_info")
    for key in sources:
        setattr(media, key, {"site": key, "credits": [{"name": "演员", "apiKey": "credential"}]})
    track = MusicInfo(title="歌曲", isrc="XYZ", raw_data={"disc": 1, "access_token": "credential"})
    album = MusicAlbumInfo(tracks=[track], releases=[MusicRelease(date="2026-01-02")],
                           raw_data={"label": "唱片公司", "clientSecret": "credential"})
    context = {
        "media": media, "album": album, "artist": MusicArtistInfo(country="中国", raw_data={"id": 9, "cookie": "credential"}),
        "meta": MetaMusic(album="专辑", track_number=2, artists=["歌手"]),
    }
    assert render_field("{{ media.popularity }} {{ media.production_companies[0].name }} {{ media.content_rating }} "
                        "{{ album.tracks[0].isrc }} {{ album.releases[0].year }} {{ artist.country }} "
                        "{{ meta.album }} {{ meta.track_number }} {{ meta.artist }}", context) == (
        "8.5 电影公司 PG XYZ 2026 中国 专辑 2 歌手"
    )
    values = project_context(context)
    for key in sources:
        assert values["media"][key] == {"site": key, "credits": [{"name": "演员"}]}
    assert render_field("{{ album.raw_data.label }} {{ album.tracks[0].raw_data.disc }} {{ artist.raw_data.id }}",
                        context) == "唱片公司 1 9"
    assert "credential" not in json.dumps(values)
    assert "credential" not in render_field("{{ media | tojson }} {{ album | tojson }} {{ artist | tojson }}", context)


def test_source_projection_prunes_only_deep_and_cyclic_references() -> None:
    """
    保留最后一层可见字段，循环回边不影响兄弟节点或其他分支共享的数据。
    """
    shared = {"name": "演员"}
    source = {"cast": [shared], "director": shared}
    source["cycle"] = source
    source["cast"].append(source["cast"])
    node = source
    for level in range(2, MAX_CONTEXT_DEPTH + 2):
        node["level"] = level
        node["next"] = {}
        node = node["next"]
    media = MediaInfo(title="电影")
    media.tmdb_info = source
    result = project_context({"media": media})["media"]["tmdb_info"]
    assert "cycle" not in result and result["cast"] == [shared] and result["director"] == shared
    result["director"]["name"] = "导演"
    assert result["cast"][0]["name"] == shared["name"] == "演员"
    for level in range(2, MAX_CONTEXT_DEPTH):
        assert result["level"] == level
        result = result["next"]
    assert result == {} and "cycle" in source


def test_source_limits_preserve_regular_fields_and_shallow_siblings() -> None:
    """
    先保留后置的普通字段和同层短值，超长文本不截成伪链接，数组只取预算内的前缀。
    """
    media = MediaInfo(title="长片")
    media.tmdb_info = {"cast": [{"name": "主演"}] * MAX_CONTEXT_ITEMS, "huge": "x" * MAX_TEXT_LENGTH, "rating": 8.5}
    context = {"media": media, "suffix": "后置", "extra": "字" * (MAX_TEXT_LENGTH - 1024)}
    result = project_context(context)
    cast = result["media"]["tmdb_info"]["cast"]
    assert 0 < len(cast) < MAX_CONTEXT_ITEMS and cast[0] == {"name": "主演"}
    assert "huge" not in result["media"]["tmdb_info"]
    assert result["extra"] == context["extra"]
    assert render_field("{{ media.title }} {{ media.tmdb_info.rating }} {{ suffix }}", context) == "长片 8.5 后置"


@pytest.mark.parametrize("prefix", [[], ["第一首"]])
def test_source_array_stops_at_first_over_budget_string(prefix: list[str]) -> None:
    """
    数组中的超长标题不能让后续曲目占用它的索引，同层其他数组仍可使用剩余预算。
    """
    media = MusicInfo(raw_data={"titles": [*prefix, "长" * MAX_TEXT_LENGTH, "后续曲目"], "artists": ["艺人"]})
    projected = project_context({"media": media})["media"]["raw_data"]
    assert projected == {"titles": prefix, "artists": ["艺人"]}


@pytest.mark.parametrize("trimmed", [False, True])
def test_snapshot_and_delivery_keep_range_global(trimmed: bool) -> None:
    """
    快照完整与来源裁剪两条路径均应与正式投递一样使用内置循环函数。
    """
    context = {"range": "1-3", "media": MusicInfo(raw_data={"notes": "文" * MAX_TEXT_LENGTH} if trimmed else {})}
    snapshot = TemplateSnapshot(context, {"range": "1-3"})
    source = "{% for n in range(3) %}{{ n }}{% endfor %}"
    assert render_field(source, snapshot) == render_field(source, context) == "012"
    assert snapshot.response_values()["range"] == "1-3"


@pytest.mark.parametrize("trimmed", [False, True])
def test_field_changes_do_not_reach_other_fields_or_preview_directory(trimmed: bool) -> None:
    """
    完整目录与裁剪后重新投影都要隔离嵌套数据，字段写入不能破坏后续响应的整数键转换。
    """
    context = {"seasons": {1: {"episodes": [2, 1]}}, "media": MusicInfo(raw_data={"name": "文" * MAX_TEXT_LENGTH} if trimmed else {})}
    snapshot = TemplateSnapshot(context, {})
    field = snapshot.for_render({"seasons"})
    field["seasons"][1]["episodes"].sort()
    field["seasons"].pop(1)
    assert render_field("{{ seasons[1].episodes | join(',') }}", snapshot) == "2,1"
    assert snapshot.response_values()["seasons"] == {"1": {"episodes": [2, 1]}}
    assert context["seasons"] == {1: {"episodes": [2, 1]}}


def test_source_projection_omits_unsafe_nodes_without_mutating_input() -> None:
    """
    仅来源分支忽略不支持的节点和含凭据链接，保留合法空值和普通链接。
    """
    url = "https://example.test/album?id=1"
    raw = {"url": url, "_internal": 1, "nested": [None, 0, False, "", object(), 2 ** 130, float("inf")],
           "track": {"url": f"{url}&passkey=credential", "id": 42}, "credentials": "credential",
           "private": "https://user:credential@example.test/", "session": {"Authorization": "credential"}}
    media = MusicInfo(raw_data=raw)
    values = project_context({"media": media, "custom": {"apiKey": "公开"}})
    assert values["media"]["raw_data"] == {
        "url": url, "nested": [None, 0, False, ""], "track": {"id": 42}, "session": {},
    }
    assert values["custom"]["apiKey"] == "公开" and "url" in raw["track"]


@pytest.mark.parametrize("url", ["https://pt.example/custom?id=42&lang=zh#comments", "/view/abc-123#files"])
def test_torrent_page_link_survives_projection_and_html_escaping(url: str) -> None:
    """
    站点自定义路径、参数和锚点原样保留在正式通知与快照中，富文本属性仅转义一次。
    """
    torrent = TorrentInfo(page_url=url, site_name="站点", enclosure="credential")
    context = TemplateContextBuilder().build(torrentinfo=torrent)
    for values in (context, project_context(context)):
        assert render_field("{{ torrent_page_url }}|{{ __torrentinfo__.page_url }}", values) == f"{url}|{url}"
        assert render_field('<a href="{{ torrent_page_url }}">{{ site_name }}</a>', values, autoescape=True) == (
            f'<a href="{url.replace("&", "&amp;")}">站点</a>'
        )
        assert "credential" not in render_field("{{ __torrentinfo__ }}", values)


def test_projection_keeps_public_objects_lists_and_filters() -> None:
    """
    保留媒体属性、枚举属性、列表循环和常用过滤器的展示能力。
    """
    context = {
        "__mediainfo__": MediaInfo(title="示例", year="2026", type=MediaType.MOVIE),
        "__torrentinfo__": TorrentInfo(title="资源", site_name="站点", labels=["免费", "中字"]),
        "__episodes_info__": [TmdbEpisode(episode_number=1, name="开始"), TmdbEpisode(episode_number=2, name="结束")],
    }
    source = (
        "{{ __mediainfo__.title_year }} {{ __mediainfo__.type.value }} "
        "{{ __torrentinfo__.labels | join(' / ') }} "
        "{% for episode in __episodes_info__ %}{{ episode.episode_number }}:{{ episode.name }};{% endfor %}"
        "{{ __episodes_info__ | map(attribute='name') | join(',') }} "
        "{{ missing | default('缺省') }}"
    )
    assert render_field(source, context) == "示例 (2026) 电影 免费 / 中字 1:开始;2:结束;开始,结束 缺省"


def test_music_meta_and_transfer_projection_detaches_nested_lists() -> None:
    """
    音乐、元数据和整理模型只保留展示字段，嵌套容器也不共享引用。
    """
    torrent = TorrentInfo(title="资源", labels=["免费"])
    context = {
        "__meta__": MetaVideo("Example.2026.S01E02.1080p"),
        "music": MusicInfo(title="歌曲", artists=["艺人"], album="专辑"),
        "__transferinfo__": TransferInfo(file_count=1, fileitem=FileItem(name="movie.mkv", pickcode="credential")),
        "__torrentinfo__": torrent,
    }
    projected = project_context(context)
    projected["__torrentinfo__"]["labels"].append("新值")
    assert torrent.labels == ["免费"]
    assert "pickcode" not in projected["__transferinfo__"]["fileitem"]
    assert render_field(
        "{{ music.artist }} / {{ __meta__.season_episode }} / {{ __transferinfo__.fileitem.name }} "
        "({{ __transferinfo__.file_count }})",
        context,
    ) == "艺人 / S01 E02 / movie.mkv (1)"


@pytest.mark.parametrize("source", [
    "{{ data | attr('__class__') }}", "{{ '{0.__class__}'.format(data) }}",
    "{{ '{data[_hidden]}'.format_map(dict(data=data)) }}",
])
def test_dynamic_access_uses_the_same_public_fields(source: str) -> None:
    """
    属性过滤器和格式化路径遵守与普通表达式相同的公开字段边界。
    """
    with pytest.raises(TemplateError):
        render_field(source, {"data": {"_hidden": "隐藏"}})


def test_template_local_state_survives_loops_and_resets_between_fields() -> None:
    """
    同一份已编译模板跨循环共享计数、列表与轮换位置，重复渲染不复用上次的局部状态。
    """
    source = (
        "{% set ns = namespace(total=0, names=[]) %}{% set label = cycler('甲', '乙') %}"
        "{% for part in title.strip().split('.') %}"
        "{% set ns.total = ns.total + 1 %}{% set _ = ns.names.append(label.next() ~ part.strip()) %}{% endfor %}"
        "{{ ns | attr('total') }} {{ ns.names | join('/') }} {{ label.current }}"
        "{% set _ = label.reset() %}{{ label.next() }}"
    )
    field = compile_field(source)
    context = {"title": "  电影. 第一季 .1080p  ", "namespace": 1, "cycler": 2, "dict": 3}
    snapshot = TemplateSnapshot(context, context)
    assert render_field(field, snapshot) == render_field(field, context) == "3 甲电影/乙第一季/甲1080p 乙甲"
    assert snapshot.response_values() == context


@pytest.mark.parametrize("source", [
    "{{ title.strip().lower().replace(' ', '.').removeprefix('mp.') }}",
    "{{ title.strip().startswith('MP') }} {{ title.rstrip().endswith('4K') }} {{ title.find('电影') }}",
    "{{ title.splitlines()[0].split()[-1] }} {{ '02'.isdigit() }} {{ '7'.zfill(3) }}",
    "{{ '%02d / %.1f' % (season, score) }} {{ '%(name)s' % data }}",
    "{{ '{:02d} / {:.1f}'.format(season, score) }} {{ '{name}'.format_map(data) }}",
    "{% set fmt = '{0[name]} {1:.{2}f}'.format %}{{ fmt(data, score, 2) }}",
    "{% set _ = rows.extend(['丁', '乙']) %}{% set _ = rows.sort() %}{{ rows.pop() }} {{ rows | join }}",
    "{% set _ = data.update(extra='乙') %}{{ data.setdefault('key', 1) }} {{ data.pop('extra') }}",
    "{% set sep = joiner(' / ') %}{% for tag in rows %}{{ sep() }}{{ tag }}{% endfor %}",
    "{% for key, items in [1, 2, 2] | groupby('real') %}{{ key }}={{ items | length }}{% endfor %}",
    "{{ missing | default('缺省') }}\n{{ none }} {{ title.strip() | upper }}",
    "{% autoescape true %}{{ '<文字>' }}{% endautoescape %}",
    "{% autoescape true %}<b>{{ 'A&B' }}</b>{% endautoescape %}{{ 'A&B' }}",
    "{% autoescape true %}{{ ('<i>片名</i>' | safe) ~ 'A&B' }}{% endautoescape %}",
    "{% autoescape true %}{{ ('<i>片名</i>' | safe) ~ subtitle }}{% endautoescape %}",
    "{{ namespace is defined }} {{ dict is callable }} {{ cycler is defined }} "
    "{{ joiner is callable }} {{ lipsum is not undefined }} {{ range is callable }}",
    "{{ '%(title)s' % seasons }}",
])
def test_legacy_expressions_match_original_jinja(source: str) -> None:
    """
    使用与重构前相同的原生渲染器作为对照，比较包含空白、格式化和副作用的真实输出。
    """
    values = {
        "title": "  MP 电影 4K ", "score": 8.25, "season": 3, "data": {"name": "电影"}, "rows": ["甲", "丙"],
        "seasons": {"title": "剧集", 1: "第一季"}, "subtitle": "A&B",
    }
    expected = Template(source).render(deepcopy(values))
    assert render_field(source, values) == render_field(source, TemplateSnapshot(values, {})) == expected
    assert values["rows"] == ["甲", "丙"] and values["data"] == {"name": "电影"}


def test_loop_controls_affect_only_the_nearest_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    跳过和中断只作用于最近的循环，静默追加不会输出返回值，跳过的迭代同样计入预算。
    """
    source = (
        "{% set result = [] %}{% for group in groups %}{% for n in group %}"
        "{% if n < 0 %}{% continue %}{% endif %}{% if n == 0 %}{% break %}{% endif %}"
        "{% do result.append(n) %}{% endfor %}{% endfor %}{{ result | join(',') }}"
    )
    assert render_field(source, {"groups": [[-1, 2, 0, 3], [4, -1, 5]]}) == "2,4,5"
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 100)
    with pytest.raises(ValueError, match="预算"):
        render_field("{% for n in range(500) %}{% continue %}{% endfor %}", {})
    assert render_field("{% for n in range(500) %}{{ n }}{% break %}{% endfor %}", {}) == "0"


@pytest.mark.parametrize("source", [
    "第一行\n{% break %}",
    "{% for n in [] %}{% else %}\n{% continue %}{% endfor %}",
    "{% for n in [1] %}{% macro inner() %}\n{% break %}{% endmacro %}{% endfor %}",
])
def test_invalid_loop_controls_report_template_line(source: str) -> None:
    """
    循环外和独立宏内的控制语句在保存时返回模板行号。
    """
    with pytest.raises(TemplateRenderError) as error:
        validate_templates({"downloadAdded": {"text": source}})
    assert error.value.diagnostic.field == "text" and error.value.diagnostic.line == 2


def test_native_globals_and_repeated_list_appends() -> None:
    """
    默认示例文本支持指定段落和词数，按条目追加不重复消耗已加入元素的预算。
    """
    assert render_field("{{ lipsum(1, false, 1, 2).split() | length }}", {}) == "1"
    assert render_field(
        "{% set rows = [] %}{% for i in range(1000) %}{% set _ = rows.append(i) %}{% endfor %}"
        "{{ rows | length }} {{ rows[-1] }}", {},
    ) == "1000 999"
    assert render_field(
        "{% set a = [] %}{% set b = [] %}{% for i in range(500) %}"
        "{% set _ = a.append(i) %}{% set _ = b.append(i) %}{% endfor %}"
        "{{ a | length }} {{ b[-1] }}", {},
    ) == "500 499"


def test_changes_to_nested_data_are_visible_only_to_the_current_field() -> None:
    """
    标题、正文、富文本分别修改同一业务字段的独立副本，预览与正式通知得到相同结果。
    """
    data = {"tags": ["甲"], "info": {"name": "电影"}}
    context = {"data": data}
    snapshot = TemplateSnapshot(context, {})
    template = NotificationTemplate(
        title="{% set _ = data.tags.append('乙') %}{{ data.tags | join }} {{ data.info.pop('name') }}",
        text="{% set _ = data.tags.insert(0, '丙') %}{{ data.tags | join }} {{ data.info.name }}",
        rich_message="<b>{{ data.tags | join }} {{ data.info.name }}</b>",
    )
    for values in (context, snapshot):
        rendered = render_content(Message(ctype=ContentType.DownloadAdded), template, values, validate_draft=True)
        assert (rendered.title, rendered.text, rendered.rich_message) == ("甲乙 电影", "丙甲 电影", "<b>甲 电影</b>")
    assert snapshot.response_values() == context == {"data": {"tags": ["甲"], "info": {"name": "电影"}}}


def test_dynamic_attributes_use_projected_fields_and_approved_methods() -> None:
    """
    动态属性可读取公开字段、字典构造结果与允许的字符串方法，未投影的业务字段仍然缺省。
    """
    context = {"media": MediaInfo(title="电影"), "key": "title", "torrent": TorrentInfo(site_cookie="credential")}
    source = (
        "{% set data = dict([('key', key)], obj=media, context=' 标签 ') %}"
        "{{ data.obj | attr(data.key) }} {{ (data.context | attr('strip'))() }} "
        "{{ torrent | attr('site_cookie') | default('无') }}"
    )
    assert render_field(source, context) == "电影 标签 无"


@pytest.mark.parametrize("source, expected", [
    ("{{ '%s %04d %.1f%%' | format('进度', 7, 81.25) }}", "进度 0007 81.2%"),
    ("{{ '%(value)s/%(value)s' | format(value='中文') }}", "中文/中文"),
    ("{{ '%*.*f' | format(6, 2, 8.25) }}", "  8.25"),
    ("{{ '--A-- B '.strip('- ').split() | join('/') }}", "A--/B"),
    ("{{ 'a,b'.split(sep=',') | join('-') }}", "a-b"),
    ("{{ 'a\\tb'.expandtabs(tabsize=4) }}", "a   b"),
    ("{{ 'ab'.translate({97: '甲'}) }}", "甲b"),
])
def test_native_text_operations(source: str, expected: str) -> None:
    """
    保留格式化的位置、命名及动态精度语义，拆分和清理支持常见参数。
    """
    assert render_field(source, {}) == expected


@pytest.mark.parametrize("source", [
    "{% set rows = [] %}{% set _ = rows.append(rows) %}",
    "{% set rows = [] %}{% set alias = dict(rows=rows) %}{% set _ = rows.append(alias) %}",
    "{% set rows = [] %}{% set _ = rows.append('x' * 70000) %}{% set _ = rows.append('y' * 70000) %}",
    "{% set a = [] %}{% set b = [] %}{% set _ = a.append('x' * 70000) %}{% set _ = b.append('y' * 70000) %}",
    "{% set a = [] %}{% set _ = a.append('x' * 70000) %}{% set _ = a.clear() %}{% set _ = a.append('y' * 70000) %}",
    "{% set bad = 'a\\tb'.expandtabs(tabsize=200000) %}",
    "{% set bad = 'aa'.translate({97: 'x' * 70000}) %}",
    "{% set bad = (1).to_bytes(length=200000) %}",
    "{% set rows = [] %}{% for i in range(5001) %}{% set _ = rows.append('') %}{% set _ = rows.append('') %}{% endfor %}",
    "{% set parts = text.split(',') %}",
    "{% set bad = '{:200000}'.format('x') %}",
    "{% set bad = '{:.{n}f}'.format(1, n=200000) %}",
    "{% set bad = '{x:200000}'.format_map(dict(x=1)) %}",
    "{% set bad = '1'.rjust(200000) %}",
    "{% set bad = '1'.zfill(200000) %}",
    "{% set bad = 'x'.replace('', 'x' * 70000) %}",
    "{% set bad = ('x' * 70000).join(['x', 'y', 'z']) %}",
    "{% set bad = lipsum(10000, true, 20, 100) %}",
    "{% set bad = '%(text)s%(text)s' | format(text='x' * 70000) %}",
])
def test_local_work_is_bounded_without_output(source: str) -> None:
    """
    局部变量的静默构造和追加也检查循环引用、元素数量以及累计文本，异常不影响后续字段。
    """
    with pytest.raises((ValueError, TemplateError)):
        render_field(source, {"text": "," * MAX_CONTEXT_ITEMS})
    assert render_field("{{ '  正常  '.strip() }}", {}) == "正常"


@pytest.mark.parametrize("source", [
    "{{ '%1000000000s' | format('x') }}",
    "{{ '%(n).1000000000f' | format(n=1) }}",
    "{{ '%*s' | format(-1000000000, 'x') }}",
    "{{ '%.*f' | format(1000000000, 0) }}",
])
def test_format_width_checked_before_conversion(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    在任何原生格式化分配前检查静态和动态宽度、精度。
    """
    def unexpected_format(*_args: object) -> str:
        """
        不实际执行可能产生超长字符串的转换。
        """
        raise AssertionError("超限参数不应传入原生格式化")

    monkeypatch.setattr(sandbox, "mod", unexpected_format)
    with pytest.raises(ValueError, match="宽度或精度"):
        render_field(source, {})


def test_string_enum_projection_preserves_legacy_template_semantics() -> None:
    """
    字符串枚举仍以历史字符串参与输出和条件判断，普通枚举才使用结构化投影。
    """
    context = {"source": MediaSource.TMDB}
    assert project_context(context)["source"] == "themoviedb"
    assert render_field("{% if source == 'themoviedb' %}命中{% endif %} {{ source }}", context) == "命中 themoviedb"


def test_dict_read_methods_and_normal_filters_work() -> None:
    """
    只读字典查询、筛选、排序、替换及缩进仍可用于正常模板。
    """
    source = (
        "{% for key, value in data.items() %}{{ key }}={{ value }};{% endfor %}"
        "{{ data.get('missing', 'fallback') }} "
        "{{ rows | selectattr('enabled') | map(attribute='name') | sort | join(',') }} "
        "{{ 'hello' | upper | replace('HE', 'YE') }} {{ 2 ** 3 }} {{ 'ab' * 2 }}"
    )
    context = {"data": {"a": 1}, "rows": [{"name": "b", "enabled": True}, {"name": "a", "enabled": True}]}
    assert render_field(source, context) == "a=1;fallback a,b YELLO 8 abab"
    assert render_field(
        "{% for group in rows | groupby('enabled') %}{{ group.grouper }}:"
        "{% for row in group.list %}{{ loop.cycle('a', 'b') }}{{ row.name }}{% endfor %}{% endfor %}",
        context,
    ) == "True:abba"
    assert render_field("{% filter upper %}abc{% endfilter %}", {}) == "ABC"


@pytest.mark.parametrize("source", [
    "{{ 'x' * 1000000000 }}",
    "{{ 1000000000 * 'x' }}",
    "{% set huge = 'x' * 1000000000 %}",
    "{% set huge = ('a' * 70000) ~ ('b' * 70000) %}",
    "{{ [0] * 1000000000 }}",
    "{{ 2 ** 1000000000 }}",
    "{{ 999999999999999999999999999999 ** 100 }}",
    "{{ '%1000000000s' % 'x' }}",
    "{{ 'x' | center(1000000000) }}",
    "{{ 'x' | replace('', 'a' * 10000) | replace('a', 'b' * 10000) }}",
    "{{ range(10000) | join('a' * 10000) }}",
    "{{ ('\n' * 1000) | indent(10000, true, true) }}",
])
def test_oversized_intermediates_are_rejected_before_expansion(source: str) -> None:
    """
    在原生操作分配巨大字符串或容器前拒绝放大，包括没有最终输出的赋值。
    """
    with pytest.raises((TemplateError, ValueError, OverflowError)):
        render_field(source, {})


@pytest.mark.parametrize("source", [
    "{% for i in range(10000) %}{% for j in range(10000) %}{% endfor %}{% endfor %}",
    "{% for i in range(10000) %}{% for j in range(10000) if false %}{% endfor %}{% endfor %}",
    "{% for i in range(1000000000) %}{% endfor %}",
    "{% for i in range(1000000000) | list %}{% endfor %}",
    "{% for row in range(1) recursive %}{{ loop(range(1)) }}{% endfor %}",
    "{% macro recurse() %}{{ recurse() }}{% endmacro %}{{ recurse() }}",
    "{% set text %}{% for i in range(10000) %}abcdefghijklmnopqrstuvwxyz{% endfor %}{% endset %}",
])
def test_iteration_recursion_and_buffered_outputs_share_budget(source: str) -> None:
    """
    无输出循环、过滤条件、宏递归和捕获块均不能绕过共享预算。
    """
    with pytest.raises((TemplateError, ValueError, OverflowError)):
        render_field(source, {})
    assert render_field("{{ value }}", {"value": "后续渲染"}) == "后续渲染"


def test_context_shape_limits_and_unsupported_objects() -> None:
    """
    拒绝循环引用、超深数据、未知对象及过大的文本，不调用任意对象方法。
    """
    cyclic = {}
    cyclic["next"] = cyclic
    deep = {"leaf": "value"}
    for _ in range(20):
        deep = {"next": deep}
    for context in (cyclic, deep, {"unknown": object()}, {"large": "x" * (MAX_TEXT_LENGTH + 1)},
                    {"rows": [0] * 10001}, {f"_private_{n}": 0 for n in range(10001)}):
        with pytest.raises(ValueError):
            project_context(context)


@pytest.mark.parametrize("source", ["{{", "{{ value | missing_filter }}", "x" * 32769])
def test_validation_uses_same_source_policy_as_rendering(source: str) -> None:
    """
    保存校验和正式渲染对语法及未知过滤器应用相同规则。
    """
    with pytest.raises((TemplateError, ValueError)):
        compile_field(source)
    with pytest.raises((TemplateError, ValueError)):
        render_field(source, {})


def test_validated_template_and_output_boundaries() -> None:
    """
    合法模板可先校验再渲染，累计正文长度在边界处准确受限。
    """
    compile_field("{{ title | upper }}{% for n in range(3) %}{{ n }}{% endfor %}")
    assert render_field("{{ title | upper }}{% for n in range(3) %}{{ n }}{% endfor %}", {"title": "movie"}) == "MOVIE012"
    assert render_field("{{ v }}x", {"v": "x" * (MAX_TEXT_LENGTH - 1)}) == "x" * MAX_TEXT_LENGTH
    with pytest.raises(ValueError):
        render_field("{{ value }}{{ value }}", {"value": "x" * 70000})


@pytest.mark.parametrize("constructor", ["[value, value]", "{'a': value, 'b': value}", "(value, value)"])
def test_silent_container_construction_is_bounded(constructor: str) -> None:
    """
    共享引用的展开成本在容器赋值时受限，不必等到输出或指数级比较。
    """
    source = "{% set value = [0] %}" + ("{% set value = " + constructor + " %}") * 25
    with pytest.raises(ValueError):
        render_field(source, {})


def test_comparisons_and_jinja_tests_consume_operand_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    重复比较长容器时按被遍历的元素扣预算，包含 Jinja 的相等测试。

    :param monkeypatch: 在用例结束时恢复字段预算上限
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 500)
    context = {"a": list(range(100)), "b": list(range(100))}
    for comparison in ("a == b", "a in [b]", "a is equalto(b)"):
        with pytest.raises(ValueError, match="预算"):
            render_field("{% for n in range(20) %}{% if " + comparison + " %}{% endif %}{% endfor %}", context)
    with pytest.raises(ValueError, match="预算"):
        render_field("{% for n in range(20) %}{% if a == b %}{% endif %}{% endfor %}", {
            "a": "x" * 50000, "b": "x" * 50000,
        })
    assert render_field("{% if 2 > 1 and 2 is even %}正常{% endif %}", {}) == "正常"


@pytest.mark.parametrize("source", ["{{ value is greaterthan(1073741824) }}", "{{ missing | default(1073741824) }}"])
def test_large_scalar_arguments_do_not_control_allocation(source: str) -> None:
    """
    比较与默认值的合法大整数不应套用输出宽度限制。
    """
    result = render_field(source, {"value": 2000000000})
    assert result in {"True", "1073741824"}


@pytest.mark.parametrize("source", [
    "{% macro item() %}值{% endmacro %}{{ item is defined }} {{ item is callable }}",
    "{% macro item() %}{% if caller is defined %}{{ caller() }}{% endif %}{% endmacro %}{% call item() %}值{% endcall %}",
])
def test_macro_state_tests_keep_approved_template_semantics(source: str) -> None:
    """
    已批准的宏可检查是否定义和可调用，调用块保留 caller 的存在性判断。
    """
    assert render_field(source, {}) in {"True True", "值"}


@pytest.mark.parametrize("source", [
    "{{ range(1000) | sum }}",
    "{% for n in range(2) %}{{ loop.changed(rows) }}{% endfor %}",
])
def test_native_consumers_share_element_budget(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    原生归约和 loop.changed 的容器比较按元素扣预算。
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 100)
    with pytest.raises(ValueError, match="预算"):
        render_field(source, {"rows": list(range(200))})


@pytest.mark.parametrize("separator", ["\r", "\u2028", "\n"])
@pytest.mark.parametrize("autoescape", [False, True])
def test_indent_guard_precedes_native_allocation(separator: str, autoescape: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    全部原生分行符都在缩进分配前计量，正文长度也进入结果上界。
    """
    environment = sandbox._HTML_ENVIRONMENT if autoescape else sandbox._ENVIRONMENT

    def unexpected_indent(*_args: object, **_kwargs: object) -> str:
        """
        拒绝调用原生缩进，防止回归测试真实分配超限结果。
        """
        raise AssertionError("不应执行原生缩进")

    monkeypatch.setitem(environment.filters, "indent", environment._wrap_function("indent", unexpected_indent))
    monkeypatch.setattr(sandbox, "MAX_TEXT_LENGTH", 1000)
    with pytest.raises(ValueError, match="放大"):
        render_field("{{ value | indent(100, true) }}", {"value": ("x" + separator) * 20}, autoescape=autoescape)


@pytest.mark.parametrize("arguments,expected", [("'a', 'a'", "a"), ("'a', 'b', 0", "a"), ("'a', 'b', 2", "bba")])
def test_replace_counts_net_growth_and_requested_count(arguments: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    等长替换和零次替换不放大结果，限次数时只替换指定数量。
    """
    monkeypatch.setattr(sandbox, "MAX_TEXT_LENGTH", 1000)
    result = render_field("{{ value | replace(" + arguments + ") }}", {"value": "a" * 600})
    assert len(result) == 600
    assert result.startswith(expected)


def test_loop_budget_stops_silent_work_and_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    在最终输出之前终止静默工作，失败后新的字段仍获得独立预算。

    :param monkeypatch: 为无输出循环设置可确定耗尽的小预算
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 20)
    with pytest.raises(ValueError, match="预算"):
        render_field("{% for n in range(21) %}{% endfor %}不应生成", {})
    assert render_field("{% for n in range(3) %}{{ n }}{% endfor %}", {}) == "012"


@pytest.mark.parametrize("source", ["{{ 'x' * 1000000000 }}", "{% set value = 2 ** 1000000000 %}"])
def test_expansion_guard_runs_before_native_operator(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    运算放大检查必须先于 Python 运算，不能依赖分配后的结果长度。

    :param source: 即使没有最终输出也必须拦截的放大表达式
    :param monkeypatch: 隔离原生运算替身，避免回归时真的分配巨量数据
    """
    def unexpected_operation(*_args: object) -> object:
        """
        标记不应被调用的原生运算边界。
        """
        raise AssertionError("巨大运算不应交给 Python 执行")

    monkeypatch.setitem(sandbox._ENVIRONMENT.binop_table, "*", unexpected_operation)
    monkeypatch.setitem(sandbox._ENVIRONMENT.binop_table, "**", unexpected_operation)
    with pytest.raises(ValueError):
        render_field(source, {})


def test_sort_attribute_combinations_share_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    多属性排序的组合读取成本必须计入预算，不能在原生排序内部放大。
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 1000)
    with pytest.raises(ValueError):
        render_field("{{ rows | sort(attribute='name,type,year') | length }}", {
            "rows": [{"name": str(index), "type": "电影", "year": index} for index in range(400)],
        })
    with pytest.raises(ValueError, match="排序属性组合"):
        render_field("{{ rows | sort(attribute='name,' * 64) | length }}", {
            "rows": [{"name": "电影"}],
        })


@pytest.mark.parametrize(("name", "source"), [
    ("batch", "{{ [1] | batch(1000000000, 'x') | list }}"),
    ("tojson", "{{ range(2500) | list | tojson(indent=131072) }}"),
    ("tojson", "{{ range(2500) | list | tojson(indent=' ' * 60000) }}"),
    ("urlize", "{{ ('https://a.co ' * 7000) | urlize(target='a' * 60000) }}"),
    ("urlize", "{{ ('https://a.co ' * 7000) | urlize(rel='a' * 60000) }}"),
    ("wordwrap", "{{ ('a' * 1000) | wordwrap(1, true, 'x' * 1000) }}"),
    ("wordwrap", "{{ ('a' * 1000) | wordwrap(1, true, 'x' * 1000, false) }}"),
    ("wordwrap", "{{ ('a' * 1000) | wordwrap(1, true, wrapstring='x' * 1000) }}"),
])
def test_filter_expansion_guard_precedes_native_allocation(
    name: str, source: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    JSON 缩进、链接重复属性及换行分隔符在原生分配前受限，不执行巨量内存复现。

    :param name: 被检查的放大型过滤器
    :param source: 单个参数合法但组合输出远超预算的表达式
    :param monkeypatch: 恢复序列化和链接转换边界
    """
    def unexpected_allocation(*_args: object, **_kwargs: object) -> str:
        """
        标记不应进入的序列化或链接内存分配边界。
        """
        raise AssertionError("超限过滤器不应进入原生分配")

    if name == "tojson":
        monkeypatch.setitem(sandbox._ENVIRONMENT.policies, "json.dumps_function", unexpected_allocation)
    elif name in {"wordwrap", "batch"}:
        monkeypatch.setitem(
            sandbox._ENVIRONMENT.filters, name,
            sandbox._ENVIRONMENT._wrap_function(name, unexpected_allocation),
        )
    else:
        monkeypatch.setattr(filters, "urlize", unexpected_allocation)
    with pytest.raises(ValueError):
        render_field(source, {})


def test_bounded_json_and_link_filters_keep_normal_behavior() -> None:
    """
    正常缩进的中文 JSON 和带短属性的链接继续使用原有过滤器语义。
    """
    value = {"title": "电影", "rows": [1, 2]}
    assert json.loads(render_field("{{ value | tojson(indent=2) }}", {"value": value})) == value
    result = render_field("{{ value | urlize(target='_blank', rel='help') }}", {"value": "https://example.org"})
    assert 'target="_blank"' in result
    assert 'href="https://example.org"' in result
    assert "help" in result


@pytest.mark.parametrize("arguments", ["2", "2, true, none", "2, true, '|'", "2, true, wrapstring='|'", "2, true, '|', false"])
def test_bounded_wordwrap_preserves_positional_and_named_arguments(arguments: str) -> None:
    """
    短文本换行保留 Jinja 的缺省、显式 None、位置和命名分隔符语义。

    :param arguments: 合法的原生过滤器参数，包含不应误当作分隔符的末尾布尔选项
    """
    separator = "|" if "'|'" in arguments else "\n"
    assert render_field("{{ 'abcdef' | wordwrap(" + arguments + ") }}", {}) == separator.join(["ab", "cd", "ef"])


def test_default_template_ignores_unused_full_episode_objects() -> None:
    """
    常规整季演职员数据不影响只使用扁平变量的默认标题、文件数及大小。
    """
    episodes = [TmdbEpisode(
        episode_number=number,
        crew=[TmdbEpisodeCrew(name="工作人员") for _ in range(20)],
        guest_stars=[TmdbEpisodeGuestStar(name="演员") for _ in range(10)],
    ) for number in range(1, 33)]
    context = {
        "title_year": "剧集 (2026)", "type": "电视剧", "file_count": 1,
        "total_size": "1 GB", "__episodes_info__": episodes,
    }
    with pytest.raises(ValueError):
        project_context(context)
    rendered = render_content(
        Message(channel=NotificationChannel.Wechat, ctype=ContentType.OrganizeSuccess),
        NotificationTemplate(), context,
    )
    assert rendered.title == "剧集 (2026) 已入库"
    assert rendered.text == "类型：电视剧，共1个文件，大小：1 GB"
    with pytest.raises(TemplateRenderError):
        render_content(Message(channel=NotificationChannel.Wechat),
                       NotificationTemplate(text="{{ __episodes_info__ | length }}"), context)


def test_projection_limits_computed_properties_before_expansion() -> None:
    """
    原对象的评分星级和季集属性也在展开列表或文本之前检查规模。
    """
    meta = MetaVideo("Example.S01E01")
    meta.end_episode = 1000000000
    for context in ({"__meta__": meta}, {"__mediainfo__": MediaInfo(vote_average=1000000000)}):
        with pytest.raises(ValueError):
            project_context(context)


@pytest.mark.parametrize("field", ["title", "text", "rich_message"])
@pytest.mark.parametrize("source", [
    "{% if %}",
    "{{ ''.__class__.__mro__ }}",
    "{{ __torrentinfo__.from_dict({'title': '篡改'}) }}",
    "{% for n in range(10000) %}{% for m in range(10000) %}{% endfor %}{% endfor %}",
    "{{ 10.0 ** 1000 }}",
    "{{ 'abc' | truncate(0) }}",
    "{{ {'a': 1} | random }}",
    "{{ " + "(" * 1000 + "1" + ")" * 1000 + " }}",
])
def test_render_content_enforces_security_and_atomic_diagnostics(field: str, source: str) -> None:
    """
    正式通知入口对每个字段应用同一安全边界，错误不回写消息或输出原始异常。
    """
    torrent = TorrentInfo(title="资源", site_cookie="credential")
    message = Message(channel=NotificationChannel.Telegram, title="旧标题", text="旧正文", rich_message="旧富文")
    template = NotificationTemplate.model_validate({"title": "新标题", field: source})
    with pytest.raises(TemplateRenderError) as captured:
        render_content(message, template, {"__torrentinfo__": torrent})
    assert captured.value.diagnostic.field == field
    if source == "{% if %}":
        assert captured.value.diagnostic.line == 1
    assert "credential" not in captured.value.diagnostic.message
    assert message.title == "旧标题"
    assert message.text == "旧正文"
    assert message.rich_message == "旧富文"
    assert message.content_generated is False
    assert torrent.title == "资源"


@pytest.mark.parametrize("field", ["title", "text"])
def test_render_content_keeps_bindings_and_literal_business_text(field: str) -> None:
    """
    定制标题或正文均保留宿主投递绑定和共享回执，未定制业务文字作为常量使用。
    """
    message = Message(
        ctype=ContentType.DownloadAdded, channel=NotificationChannel.Telegram,
        title="{{ existing }}", text="旧正文", image="host-image", link="https://example.test/details",
    )
    message.bind_delivery_connection("connection", "namespace")
    message.bind_task_recipient("authorization", 12, "immutable-user")
    message.set_notification_route_scope("scope")
    receipts = message.collect_delivery_results()
    rendered = render_content(message, NotificationTemplate.model_validate({field: "{{ __torrentinfo__.title | upper }}"}), {
        "__torrentinfo__": TorrentInfo(title="movie", site_cookie="credential"),
    })
    assert rendered.title == ("MOVIE" if field == "title" else "{{ existing }}")
    assert rendered.text == ("MOVIE" if field == "text" else "旧正文")
    assert (rendered.image, rendered.link) == ("host-image", "https://example.test/details")
    assert rendered.content_generated is True
    assert rendered.delivery_connection == message.delivery_connection
    assert rendered.task_recipient == message.task_recipient
    assert rendered.notification_route_scope == "scope"
    assert rendered.collect_delivery_results() is receipts
    assert message.title == "{{ existing }}"
    assert message.text == "旧正文"


@pytest.mark.parametrize("channel", [None, *NotificationChannel])
def test_rich_only_content_respects_channel_sendability(channel: Optional[NotificationChannel]) -> None:
    """
    富文本可单独供 Telegram 使用，其他渠道必须有标题或普通正文。
    """
    message = Message(ctype=ContentType.DownloadAdded, channel=channel)
    template = NotificationTemplate(title="", text="", rich_message="<b>可发送富文</b>")
    if channel == NotificationChannel.Telegram:
        assert render_content(message, template, {}).rich_message == "<b>可发送富文</b>"
    else:
        with pytest.raises(TemplateRenderError) as captured:
            render_content(message, template, {})
        assert captured.value.diagnostic.field == "text"
    assert render_content(message, NotificationTemplate(title="标题", text="", rich_message="富文"), {}).title == "标题"


def test_default_content_uses_same_object_projection() -> None:
    """
    系统默认字段和用户模板均可消费原业务上下文，保持正常通知可发送。
    """
    message = Message(channel=NotificationChannel.Wechat, ctype=ContentType.DownloadAdded)
    rendered = render_content(message, NotificationTemplate(), {
        "title_year": "电影 (2026)", "site_name": "站点", "__torrentinfo__": TorrentInfo(site_cookie="credential"),
    })
    assert rendered.title == "电影 (2026) 开始下载"
    assert rendered.text == "站点：站点"


@pytest.mark.parametrize("source", ["{{", "{{ value | missing_filter }}",
                                      "{{ " + "(" * 1000 + "1" + ")" * 1000 + " }}"])
def test_configuration_validation_uses_render_policy(source: str) -> None:
    """
    通知配置保存也使用正式沙箱的语法及能力限制，并归一化解析递归错误。
    """
    with pytest.raises(ValueError, match="downloadAdded.text"):
        validate_templates({"downloadAdded": {"text": source}})
    assert validate_templates({"downloadAdded": {"text": "{{ title | upper }}"}}) == {
        "downloadAdded": {"text": "{{ title | upper }}"},
    }


def test_silent_slices_consume_copy_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    即使切片结果没有输出，复制长列表的成本仍计入字段预算。

    :param monkeypatch: 隔离本次字段使用的小预算
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 500)
    with pytest.raises(ValueError, match="预算"):
        render_field("{% for n in range(20) %}{% set copy = rows[:] %}{% endfor %}", {"rows": list(range(200))})


@pytest.mark.parametrize("source", ["{{0}}" * 4500, "{% if true %}" * 70 + "x" + "{% endif %}" * 70])
def test_validation_bounds_ast_size_and_depth(source: str) -> None:
    """
    规模和深度超限的合法 Jinja 源码在执行前拒绝，保存与渲染应用同一规则。
    """
    with pytest.raises(ValueError, match="语法树"):
        compile_field(source)
    with pytest.raises(ValueError, match="语法树"):
        render_field(source, {})


@pytest.mark.parametrize("filter_name", ["join('', attribute=attribute_name)", "map(attribute=attribute_name) | list"])
def test_filter_attribute_paths_consume_budget(filter_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    原生过滤器的嵌套属性读取也计入字段预算，正常短路径仍能渲染。

    :param filter_name: 会在内部遍历属性路径的过滤器表达式
    :param monkeypatch: 隔离用于快速验证的小计算预算
    """
    monkeypatch.setattr(sandbox, "_MAX_STEPS", 1000)
    source = "{{ range(20) | " + filter_name + " }}"
    assert render_field(source, {"attribute_name": "real"})
    with pytest.raises(ValueError, match="预算"):
        render_field(source, {"attribute_name": ".".join(["real"] * 100)})
    assert render_field("{{ 1 }}", {}) == "1"


def test_empty_rendered_content_is_rejected() -> None:
    """
    即使富文渠道也必须有至少一个非空白字段，拒绝纯空白模板。
    """
    with pytest.raises(TemplateRenderError, match="可发送"):
        render_content(Message(channel=NotificationChannel.Telegram),
                       NotificationTemplate(title=" ", text="\n", rich_message=""), {})


def test_transfer_paths_are_visible_without_nested_download_credentials() -> None:
    """
    整理通知可展示路径、URI 和文件清单，源和目标文件及子项不携带网盘下载凭据。
    """
    child = FileItem(path="/movie.mkv", pickcode="credential", thumbnail="credential", url="credential")
    transfer = TransferInfo(
        file_count=2, fileitem=child, target_item=child,
        target_diritem=FileItem(name="媒体目录", storage="cloud", path="/root", children=[child]),
        file_list=["/source/movie.mkv"], file_list_new=["/root/movie.mkv"], fail_list=["/failure/movie.mkv"],
    )
    context = {"__transferinfo__": transfer, "files": [child]}
    result = render_field(
        "{% set info = __transferinfo__ %}{{ info.target_diritem.uri }} {{ info.file_list[0] }} "
        "{{ info['file_list_new'][0] }} {{ info.fail_list[0] }} {{ files | map(attribute='path') | join }}", context,
    )
    assert result == "cloud:/root /source/movie.mkv /root/movie.mkv /failure/movie.mkv /movie.mkv"
    assert "credential" not in render_field("{{ __transferinfo__ | tojson }} / {{ files | tojson }}", context)
