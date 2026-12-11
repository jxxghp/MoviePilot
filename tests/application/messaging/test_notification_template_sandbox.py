"""
验证通知模板的只读展示上下文和同步资源限制，不访问外部服务。
"""

import json
from typing import Optional

import pytest
from jinja2 import TemplateError, filters

from app.application.messaging.template import sandbox
from app.application.messaging.template.context import MAX_TEXT_LENGTH, project_context
from app.application.messaging.template.render import TemplateRenderError, render_content, validate_templates
from app.application.messaging.template.sandbox import compile_field, render_field
from app.domain.context import MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metavideo import MetaVideo
from app.schemas.file import FileItem
from app.schemas.message import Message
from app.schemas.notification import NotificationTemplate
from app.schemas.tmdb import TmdbEpisode, TmdbEpisodeCrew, TmdbEpisodeGuestStar
from app.schemas.transfer import TransferInfo
from app.schemas.types import ContentType, MediaSource, MediaType, NotificationChannel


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


@pytest.mark.parametrize("expression", [
    "__torrentinfo__.site_cookie",
    "__torrentinfo__['site_cookie']",
    "__torrentinfo__.__class__",
    "nested.site_cookie",
    "nested.api_token",
    "nested.apiKey",
    "nested._private",
])
def test_private_sensitive_and_callable_fields_are_absent(expression: str) -> None:
    """
    属性读取、索引和嵌套 JSON 都不暴露凭据、私有状态或模型方法。
    """
    context = {
        "__torrentinfo__": TorrentInfo(title="资源", site_cookie="credential"),
        "nested": {"site_cookie": "credential", "api_token": "credential", "apiKey": "credential", "_private": "credential"},
    }
    with pytest.raises(TemplateError):
        render_field("{{ " + expression + " }}", context)
    assert "credential" not in render_field("{{ __torrentinfo__ }} / {{ nested }}", context)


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
    "{{ data.update({'name': 'changed'}) }}",
    "{{ data.rows.append('changed') }}",
    "{{ data.clear() }}",
    "{{ data.pop('name') }}",
    "{{ 'x'.format() }}",
    "{{ namespace() }}",
    "{{ cycler(1, 2) }}",
    "{{ dict(a=1) }}",
])
def test_mutating_or_unapproved_calls_are_rejected(source: str) -> None:
    """
    禁止容器写操作及未批准的可调用对象，并保留原上下文。
    """
    context = {"data": {"name": "original", "rows": [1, 2]}}
    with pytest.raises((TemplateError, ValueError)):
        render_field(source, context)
    assert context == {"data": {"name": "original", "rows": [1, 2]}}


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
    "{{ 'x' | format(1000000000) }}",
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


@pytest.mark.parametrize("source", ["{{", "{{ value | attr('title') }}", "{{ value | missing_filter }}", "x" * 32769])
def test_validation_uses_same_source_policy_as_rendering(source: str) -> None:
    """
    保存校验和正式渲染对语法及被禁过滤器应用相同规则。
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


@pytest.mark.parametrize("source", ["{{", "{{ value | attr('title') }}", "{{ value | missing_filter }}",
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


@pytest.mark.parametrize("expression", [
    "__transferinfo__.target_diritem.path",
    "__transferinfo__.file_list",
    "__transferinfo__['file_list_new']",
    "__transferinfo__.fail_list",
    "files | map(attribute='path') | list",
])
def test_transfer_paths_cannot_bypass_public_projection(expression: str) -> None:
    """
    路径列表和嵌套文件路径均不可读取，安全失败交由调用方回退，公开文件数仍可读。
    """
    transfer = TransferInfo(
        file_count=2, total_size=1024, target_diritem=FileItem(name="媒体目录", path="/private/root"),
        file_list=["/private/source/movie.mkv"], file_list_new=["/private/root/movie.mkv"],
        fail_list=["/private/failure/movie.mkv"],
    )
    context = {"__transferinfo__": transfer, "files": [{"name": "movie.mkv", "path": "/private/root/movie.mkv"}]}
    projected = project_context(context)
    assert not {"file_list", "file_list_new", "fail_list"}.intersection(projected["__transferinfo__"])
    assert "path" not in projected["__transferinfo__"]["target_diritem"]
    assert "/private" not in render_field("{{ __transferinfo__ | tojson }} / {{ files | tojson }}", context)
    with pytest.raises(TemplateRenderError) as captured:
        render_content(Message(channel=NotificationChannel.Telegram),
                       NotificationTemplate(text="{{ " + expression + " }}"), context)
    assert captured.value.diagnostic.field == "text"
    assert "/private" not in captured.value.diagnostic.message
    assert render_field("{{ __transferinfo__.file_count }} / {{ __transferinfo__.target_diritem.name }}", context) == (
        "2 / 媒体目录"
    )
