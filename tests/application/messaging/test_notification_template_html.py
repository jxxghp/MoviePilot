"""
通知模板的受限 Telegram HTML 自动转义与最终协议校验测试。
"""

import pytest

from app.application.messaging.template.render import (
    TemplateRenderError,
    render_content,
    validate_templates,
)
from app.schemas.message import Message
from app.schemas.notification import NotificationTemplate, NotificationTemplateDefaults, TemplateRenderedMessage
from app.schemas.types import ContentType


def _render_html(source: str, context: dict[str, object]) -> str:
    """
    将一段 HTML 富文本模板经正式业务消息渲染器输出。
    """
    result = render_content(
        Message(ctype=ContentType.DownloadAdded),
        NotificationTemplate(rich_message=source),
        context,
    )
    assert result.rich_message is not None
    return result.rich_message


def test_html_dynamic_values_are_escaped_and_static_entities_are_not_double_escaped() -> None:
    """
    动态值作为文本自动转义，静态标签与安全实体保持 HTML 语义。
    """
    output = _render_html("<b>{{ title_year }}</b> &amp; <i>静态</i>", {"title_year": "<script>坏</script> & \"值\""})
    assert output == "<b>&lt;script&gt;坏&lt;/script&gt; &amp; &#34;值&#34;</b> &amp; <i>静态</i>"


def test_html_macros_capture_and_conditional_output_are_revalidated() -> None:
    """
    宏、捕获块与条件分支可输出安全标记，分支最终 HTML 必须合法。
    """
    macro = "{% macro bold(value) %}<b>{{ value }}</b>{% endmacro %}{{ bold(title_year) }}"
    assert _render_html(macro, {"title_year": "A&B"}) == "<b>A&amp;B</b>"

    capture = "{% set captured %}<i>{{ title_year }}</i>{% endset %}<p>{{ captured }}</p>"
    assert _render_html(capture, {"title_year": "A&B"}) == "<p><i>A&amp;B</i></p>"

    conditional = "{% if enabled %}<b>是</b>{% else %}<i>否</i>{% endif %}"
    assert _render_html(conditional, {"enabled": True}) == "<b>是</b>"
    assert _render_html(conditional, {"enabled": False}) == "<i>否</i>"


def test_html_dynamic_url_is_checked_after_autoescape() -> None:
    """
    动态链接先按属性上下文转义，再以最终 URL 协议重新校验。
    """
    assert _render_html('<a href="{{ url }}">详情</a>', {"url": "https://example.test/?a=1&b=2"}) == (
        '<a href="https://example.test/?a=1&amp;b=2">详情</a>'
    )
    with pytest.raises(TemplateRenderError) as error:
        _render_html('<a href="{{ url }}">详情</a>', {"url": "javascript:alert(1)"})
    assert error.value.diagnostic.field == "rich_message"
    assert error.value.diagnostic.line is None
    assert error.value.diagnostic.column is None


@pytest.mark.parametrize("rich_message_format,source", [
    ("markdown", "**继承** {{ title_year }}"), ("html", "<b>继承</b>"),
])
def test_inherited_rich_message_format_is_not_overridden_by_template_default(
    rich_message_format: str, source: str,
) -> None:
    """
    只修改标题时，继承的业务富文本与内部实际格式保持不变。
    """
    message = Message(ctype=ContentType.DownloadAdded, rich_message=source, rich_message_format=rich_message_format)
    result = render_content(message, NotificationTemplate(title="新标题"), {})
    assert result.rich_message == source
    assert result.rich_message_format == rich_message_format
    assert message.rich_message == source


def test_explicit_empty_rich_message_clears_inheritance_with_html_format() -> None:
    """
    显式空字符串清除继承富文，省略富文本字段则保留继承来源。
    """
    message = Message(ctype=ContentType.DownloadAdded, rich_message="**继承**", rich_message_format="markdown")
    result = render_content(message, NotificationTemplate(title="新标题", rich_message=""), {})
    assert result.rich_message == ""
    assert result.rich_message_format == "html"
    assert validate_templates({"downloadAdded": {"rich_message": ""}}) == {"downloadAdded": {"rich_message": ""}}


def test_custom_rich_is_html_without_persisting_a_format_field() -> None:
    """
    自定义富文本自动按 HTML 转义，配置始终只保存三种文字字段。
    """
    fields = {"rich_message": "<b>{{ title_year }}</b>"}
    rendered = render_content(
        Message(ctype=ContentType.DownloadAdded, rich_message="**旧正文**"),
        NotificationTemplate.model_validate(fields), {"title_year": "A&B"},
    )
    assert rendered.rich_message == "<b>A&amp;B</b>"
    assert rendered.rich_message_format == "html"
    assert validate_templates({"downloadAdded": fields}) == {"downloadAdded": fields}
    with pytest.raises(ValueError):
        validate_templates({"downloadAdded": {**fields, "rich_message_format": "html"}})


def test_public_template_schemas_do_not_export_internal_format() -> None:
    """
    模板、默认源码和预览响应均不暴露内部格式，三字段仍拒绝显式空值。
    """
    for model in (NotificationTemplate, NotificationTemplateDefaults, TemplateRenderedMessage):
        assert "rich_message_format" not in model.model_json_schema()["properties"]
    for field in ("title", "text", "rich_message"):
        schema = NotificationTemplate.model_json_schema()["properties"][field]
        assert schema["type"] == "string"
        assert "anyOf" not in schema


@pytest.mark.parametrize("view,html", [("rich", None), ("rich", " "), ("plain", "<p>正文</p>")])
def test_preview_response_requires_html_only_in_rich_view(view, html) -> None:
    """
    仅富文本视图要求可展示 HTML，渲染响应没有独立 Markdown 字段。
    """
    assert "markdown" not in TemplateRenderedMessage.model_fields
    with pytest.raises(ValueError):
        TemplateRenderedMessage(format=view, html=html)


def test_save_validation_rejects_static_html_and_accepts_dynamic_html_template() -> None:
    """
    配置保存时校验静态 HTML 结构，并允许在最终渲染阶段受检的变量。
    """
    with pytest.raises(ValueError):
        validate_templates({"downloadAdded": {"title": "标题", "rich_message": "<script>执行</script>"}})
    fields = {"title": "标题", "rich_message": "<b>{{ title_year }}</b>"}
    assert validate_templates({"downloadAdded": fields}) == {"downloadAdded": fields}


@pytest.mark.parametrize("source", [
    "{% if title_year %}<script>执行</script>{% endif %}",
    "<p>{{ '<script>执行</script>' | safe }}</p>",
    '''{{ '<a href="%s">未格式化</a>' | safe }}''',
    '''{{ '<ol start="{0}"><li>未格式化</li></ol>' | safe }}''',
    '''{{ '<a href="relative/%s">静态相对地址</a>' | safe | format(title_year) }}''',
    '{% autoescape false %}<p>{{ title_year }}</p>{% endautoescape %}',
    '<a href="{{ title_year }}" onclick="bad()">详情</a>',
])
def test_save_rejects_html_bypasses_even_in_jinja_branches(source: str) -> None:
    """
    保存时检查所有静态分支与显式标记的字面量，禁止关闭自动转义。
    """
    with pytest.raises(ValueError):
        validate_templates({"downloadAdded": {"rich_message": source}})


def test_safe_fragments_keep_html_and_other_values_remain_escaped() -> None:
    """
    显式标记的片段可在列表中插入，普通变量及受信格式串中的动态参数仍自动转义。
    """
    source = "<ul>{{ fragment | safe }}</ul>{{ '<b>%s</b>' | safe | format(title) }} {{ title }}"
    fields = {"rich_message": source}
    assert validate_templates({"downloadAdded": fields}) == {"downloadAdded": fields}
    assert _render_html(source, {"fragment": "<li>电影</li>", "title": "A&B"}) == (
        "<ul><li>电影</li></ul><b>A&amp;B</b> A&amp;B"
    )


@pytest.mark.parametrize("source", [
    "<details>{{ header | safe }}正文</details>",
    "{% set heading = header | safe %}<details>{{ heading }}正文</details>",
])
def test_safe_heading_uses_its_insertion_context(source: str) -> None:
    """
    直接输出和赋值后的标题片段按相同规则保存，实际内容仍须提供合法标题。
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {"header": "<summary>标题</summary>"}) == (
        "<details><summary>标题</summary>正文</details>"
    )
    with pytest.raises(TemplateRenderError, match="summary"):
        _render_html(source, {"header": "<b>标题</b>"})


@pytest.mark.parametrize(("source", "value", "expected"), [
    ('''{{ '<ol start="%s"><li>项目</li></ol>' | safe | format(value) }}''', 3, '<ol start="3"><li>项目</li></ol>'),
    ('''{{ '<a href="%s">详情</a>' | safe | format(value) }}''', 'https://example.org/film',
     '<a href="https://example.org/film">详情</a>'),
    ('''{{ '<img src="%s">' | safe | format(value) }}''', 'https://example.org/cover.jpg',
     '<img src="https://example.org/cover.jpg">'),
    ('''{{ ('<a href="%(url)s">详情</a>' | safe) % dict(url=value) }}''', 'https://example.org/',
     '<a href="https://example.org/">详情</a>'),
    ('''{{ ('<ol start="{0}"><li>项目</li></ol>' | safe).format(value) }}''', 3, '<ol start="3"><li>项目</li></ol>'),
    ('''{% set fmt = '<a href="{url}">详情</a>' | safe %}{{ fmt.format_map(dict(url=value)) }}''',
     'https://example.org/', '<a href="https://example.org/">详情</a>'),
])
def test_safe_format_attributes_use_rendered_values(source: str, value: object, expected: str) -> None:
    """
    受信格式串的动态属性在保存时保留占位语义，最终按链接或编号规则复验。
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {"value": value}) == expected
    with pytest.raises(TemplateRenderError, match="href|src|start"):
        _render_html(source, {"value": "无效值"})


def test_html_format_methods_escape_dynamic_values() -> None:
    """
    显式受信格式片段的内容保留结构，普通动态值在各种格式化写法下均转义一次。
    """
    source = "{{ ('<b>{0}</b>' | safe).format(title) }} {{ ('<i>%(title)s</i>' | safe) % dict(title=title) }}"
    assert _render_html(source, {"title": "A&B"}) == "<b>A&amp;B</b> <i>A&amp;B</i>"


@pytest.mark.parametrize("fragment", [
    "<script>坏</script>", '<a href="javascript:bad">点击</a>', '<b onclick="bad()">值</b>', "<b>未闭合",
])
def test_safe_cannot_skip_final_html_validation(fragment: str) -> None:
    """
    动态标记仍须在实际输出中通过标签、链接、属性和嵌套检查，预览与投递均不返回部分结果。
    """
    source = "<p>{{ fragment | safe }}</p>"
    for draft in (True, False):
        with pytest.raises(TemplateRenderError) as error:
            render_content(Message(ctype=ContentType.DownloadAdded), NotificationTemplate(rich_message=source),
                           {"fragment": fragment}, validate_draft=draft)
        assert error.value.diagnostic.field == "rich_message"


@pytest.mark.parametrize("mode", ["first", "second", "third"])
def test_save_preserves_mutually_exclusive_attribute_branches(mode: str) -> None:
    """
    互斥 if/elif/else 的属性不会在静态检查中合并为重复属性。
    """
    source = '<a {% if mode == "first" %}href="https://a.example/"{% elif mode == "second" %}href="https://b.example/"{% else %}href="https://c.example/"{% endif %}>详情</a>'
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    expected = {"first": "a", "second": "b", "third": "c"}[mode]
    assert _render_html(source, {"mode": mode}) == f'<a href="https://{expected}.example/">详情</a>'


def test_conditional_attributes_are_validated_together_with_the_opening_tag() -> None:
    """
    分段不能把未完成的起始标签当作普通文字，也不能漏掉未选分支的不支持属性。
    """
    source = '<a {% if enabled %}href="https://a.example/"{% else %}href="javascript:bad"{% endif %}>详情</a>'
    with pytest.raises(TemplateRenderError, match="href"):
        validate_templates({"downloadAdded": {"rich_message": source}})


@pytest.mark.parametrize("separator", ["\r", "\u2028", "\n"])
def test_static_attribute_offsets_follow_html_parser_newlines(separator: str) -> None:
    """
    混合换行不改变动态属性的替换位置，静态与最终结构保持一致。
    """
    source = '<p>一' + separator + '二</p>\n<a href="{{ url }}">详情</a>'
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert 'https://example.test/' in _render_html(source, {"url": "https://example.test/"})


@pytest.mark.parametrize("source,context", [
    ('{% for item in items %}<b>{{ item }}</b>{% else %}<i>空</i>{% endfor %}', {"items": []}),
    ('<a {% if value == "%}" %}href="https://a.example/"{% else %}href="https://b.example/"{% endif %}>链接</a>', {"value": "%}"}),
    ('{# {% else %} #}<b>{{ "{% endif %}" }}</b>', {}),
    ('{% raw %}<b>{% else %}</b>{% endraw %}', {}),
])
def test_static_branches_follow_jinja_lexical_boundaries(source: str, context: dict[str, object]) -> None:
    """
    循环空分支及字符串、注释和 raw 中的控制文字不得破坏静态分支栈。
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, context)


@pytest.mark.parametrize("count", [7, 8, 20])
def test_independent_html_branches_render_without_cartesian_limit(count: int) -> None:
    """
    重复条件保持一致，跨越原组合上限的独立条件仍可正常保存并按实际数据选择分支。
    """
    source = '{% if value %}<b>是</b>{% else %}<i>否</i>{% endif %}' * 8
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    independent = "".join(
        "{% if value" + str(index) + " %}<b>是</b>{% else %}<i>否</i>{% endif %}" for index in range(count)
    )
    assert validate_templates({"downloadAdded": {"rich_message": independent}})
    assert _render_html(independent, {"value0": True}) == "<b>是</b>" + "<i>否</i>" * (count - 1)
    invalid = "<details>缺少标题</details>"
    for template in (independent + invalid, invalid + independent):
        with pytest.raises(TemplateRenderError, match="summary"):
            validate_templates({"downloadAdded": {"rich_message": template}})


@pytest.mark.parametrize("invalid", ["<script>坏</script>", '<a href="javascript:bad">坏</a>', '<b onclick="x">坏</b>'])
def test_overflow_keeps_lexical_checks_and_final_validation(invalid: str) -> None:
    """
    列表中的条件超过组合预算后，末尾未选中的非法标记仍在保存时被拒绝，实际结构和动态地址仍须复验。
    """
    items = "".join("{% if v" + str(index) + " %}<li>项目</li>{% endif %}" for index in range(20))
    with pytest.raises(TemplateRenderError, match="rich_message"):
        validate_templates({"downloadAdded": {"rich_message": "<ul>" + items + "{% if bad %}" + invalid + "{% endif %}</ul>"}})
    source = '<ul>' + items + '{% if bad %}<b>结构错误</b>{% endif %}<li><a href="{{ url }}">链接</a></li></ul>'
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {"v19": True, "url": "https://example.org"}) == (
        '<ul><li>项目</li><li><a href="https://example.org">链接</a></li></ul>'
    )
    with pytest.raises(TemplateRenderError, match="列表"):
        _render_html(source, {"bad": True, "url": "https://example.org"})
    with pytest.raises(TemplateRenderError, match="href"):
        _render_html(source, {"url": "javascript:bad"})


@pytest.mark.parametrize("tag", ["tr", "caption"])
def test_atomic_table_content_obeys_single_part_budget_at_save_and_render(tag) -> None:
    """
    静态和动态表格均在保存或正式渲染时计入不可拆分的行、标题及外层标签。
    """
    cell = "<tr><td>内容</td></tr>" if tag == "tr" else "<caption>内容</caption>"
    source = "<table>" + cell + "</table>"
    long_text = "界" * 11000
    with pytest.raises(TemplateRenderError, match="无法安全分段"):
        validate_templates({"downloadAdded": {"rich_message": source.replace("内容", long_text)}})
    dynamic = source.replace("内容", "{{ value }}")
    assert validate_templates({"downloadAdded": {"rich_message": dynamic}})
    with pytest.raises(TemplateRenderError, match="无法安全分段"):
        _render_html(dynamic, {"value": long_text})


@pytest.mark.parametrize("wrapper,fragment", [
    ("ol", '<li value="3">第三项</li>'), ("pre", '<code class="language-python">pass</code>'),
])
def test_macro_parent_attributes_are_checked_at_insertion(wrapper, fragment) -> None:
    """
    静态检查识别宏的属性及属性值，实际父元素在渲染后的插入位置验证。
    """
    source = "{% macro item() %}" + fragment + "{% endmacro %}" + f"<{wrapper}>{{{{ item() }}}}</{wrapper}>"
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {}) == f"<{wrapper}>{fragment}</{wrapper}>"


def test_save_allows_conditional_structure_and_runtime_checks_selected_branch() -> None:
    """
    静态扫描允许条件生成不同合法结构，运行时仍完整验证实际分支。
    """
    source = '{% if enabled %}<b>{% else %}<i>{% endif %}值{% if enabled %}</b>{% else %}</i>{% endif %}'
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {"enabled": True}) == "<b>值</b>"
    assert _render_html(source, {"enabled": False}) == "<i>值</i>"


@pytest.mark.parametrize("source", [
    "{% set label = '说明' %}<details><p>{{ label }}</p></details>",
    "{% if enabled %}<p>合法</p>{% else %}<details><p>缺少标题</p></details>{% endif %}",
    "{% raw %}<details>{# 原样保留的正文 #}<summary>标题</summary></details>{% endraw %}",
    "{% macro unused() %}<b>正文</b>{% endmacro %}<details><p>缺少标题</p></details>",
    "{% set unused = header | safe %}<details><p>缺少标题</p></details>",
])
def test_jinja_does_not_disable_static_html_structure_checks(source: str) -> None:
    """
    赋值、未选分支和原样正文均保留可确定的 HTML 结构检查。

    :param source: 含无效折叠结构的 Jinja 源文
    """
    with pytest.raises(TemplateRenderError, match="summary"):
        validate_templates({"downloadAdded": {"rich_message": source}})


@pytest.mark.parametrize("source", [
    "{% macro entries() %}<li>项目</li>{% endmacro %}<ul>{{ entries() }}</ul>",
    "{% set entries %}<li>项目</li>{% endset %}<ul>{{ entries }}</ul>",
])
def test_generated_html_fragment_checks_structure_at_its_insertion_point(source: str) -> None:
    """
    生成片段的外层结构以实际渲染时的插入位置为准。

    :param source: 从宏或捕获块插入列表项的模板
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, {}) == "<ul><li>项目</li></ul>"


def test_draft_compiles_each_field_once(monkeypatch) -> None:
    """
    草稿静态检查结果直接用于渲染，所有自定义字段各编译一次。
    """
    from app.application.messaging.template.sandbox import _BoundedEnvironment

    original = _BoundedEnvironment.from_string
    compiled = []

    def from_string(environment, source, *args, **kwargs):
        """
        记录 Jinja 编译，并继续执行实际沙箱。
        """
        compiled.append(environment.autoescape)
        return original(environment, source, *args, **kwargs)

    monkeypatch.setattr(_BoundedEnvironment, "from_string", from_string)
    draft = NotificationTemplate(title="{{ name }}", text="正文", rich_message="<b>{{ name }}</b>")
    result = render_content(
        Message(ctype=ContentType.DownloadAdded), draft, {"name": "预览"}, validate_draft=True,
    )
    assert (result.title, result.text, result.rich_message) == ("预览", "正文", "<b>预览</b>")
    assert compiled == [False, False, True]


def test_inherited_html_is_validated_without_reexecuting_template() -> None:
    """
    从业务消息继承的 HTML 也必须通过最终校验，花括号保持常量。
    """
    message = Message(ctype=ContentType.DownloadAdded, rich_message="<script>坏</script>", rich_message_format="html")
    with pytest.raises(TemplateRenderError):
        render_content(message, NotificationTemplate(title="标题"), {})
    message.rich_message = "<b>{{ title_year }}</b>"
    assert render_content(message, NotificationTemplate(title="标题"), {}).rich_message == message.rich_message

def test_selected_fields_render_once_without_generating_unused_defaults(monkeypatch) -> None:
    """
    用户选择的字段只渲染一次，未选中的默认模板不预先执行。
    """
    from app.application.messaging.template import render
    from app.schemas.notification import NotificationTemplate

    sources = []
    original = render._render_field

    def capture(field, source, context, rich_message_format="markdown"):
        """
        记录实际渲染来源并委托原有字段渲染器，保留来源格式参数。

        :param field: 被渲染的文字字段
        :param source: 选定模板源文
        :param context: 当前上下文
        :param rich_message_format: 选定富文本格式
        :return: 原有渲染器生成的字段文字
        """
        sources.append(source)
        return original(field, source, context, rich_message_format)

    monkeypatch.setattr(render, "_render_field", capture)
    rendered = render.render_content(
        Message(ctype=ContentType.DownloadAdded),
        NotificationTemplate(title="自定义标题", text="自定义正文", rich_message=""),
        {},
    )
    assert rendered.title == "自定义标题"
    assert sources == ["自定义标题", "自定义正文", ""]



@pytest.mark.parametrize("fields", [{"title": None}, {"image": "地址"}, {"text": 12}])
def test_new_template_rejects_non_content_or_invalid_values(fields) -> None:
    """
    外部模板仅接受文字和 HTML 格式标识，拒绝显式空值与其他消息属性。
    """
    from pydantic import ValidationError

    from app.schemas.notification import NotificationTemplate

    with pytest.raises(ValidationError):
        NotificationTemplate.model_validate(fields)



@pytest.mark.parametrize("rich_message_format", ["markdown", "html"])
@pytest.mark.parametrize("text", ["新正文", ""])
def test_plain_customization_does_not_inherit_stale_rich_body(rich_message_format, text) -> None:
    """
    自定义普通正文必须清除可能遮住它的系统富文本正文。
    """
    from app.application.messaging.template.render import render_content
    from app.schemas.notification import NotificationTemplate

    message = Message(
        ctype=ContentType.DownloadAdded, title="标题", text="旧正文",
        rich_message="旧富文本", rich_message_format=rich_message_format,
    )
    rendered = render_content(message, NotificationTemplate(text=text), {})
    assert rendered.text == text
    assert rendered.rich_message is None
    assert message.rich_message == "旧富文本"

@pytest.mark.parametrize("source,context", [
    ('<img src="{{ poster }}">', {"poster": "https://fixture.example/a.jpg?x=1&y=2"}),
    ('<img src="https://{{ host }}/{{ image }}">', {"host": "fixture.example", "image": "a.jpg"}),
    ('<img src="{{ root }}/a.jpg">', {"root": "https://fixture.example"}),
    ('<pre><code class="{{ language_class }}">x</code></pre>', {"language_class": "language-python"}),
    ('<pre><code class="language-{{ language }}">x</code></pre>', {"language": "c++"}),
    ('<ol reversed><li>{{ overview }}{{ overview }}{{ overview }}{{ overview }}{{ overview }}</li><li>tail</li></ol>',
     {"overview": "x" * 6546}),
    ('<ol reversed><li>' + 'x' * 32728 + '</li><li>tail</li></ol>', {}),
    ('<ol reversed><li>a</li><li>' + '界' * 10910 + '</li>' + '<li>z</li>' * 9 + '</ol>', {}),
    ('<ol reversed><li>a</li><li>b</li><li>' + '界' * 10910 + 'x</li></ol>', {}),
    ('<a href="https://fixture.example/{{ slug }}">{{ title_year }}</a>', {"slug": "a", "title_year": "href=x"}),
    ('<ol reversed start="{{ start }}" type="A"><li type="i" value="{{ number }}">x</li></ol>', {"start": -2, "number": 3}),
    ('<ol type="a" start="{{ start }}"><li value="{{ number }}" type="I">x</li></ol>', {"start": 0, "number": 4}),
])
def test_save_and_final_render_accept_dynamic_attributes_in_actual_context(source, context) -> None:
    """
    URL 前缀和多属性编号只在真实属性边界生成占位，保存及最终值共用规则。
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    assert _render_html(source, context)


@pytest.mark.parametrize("source", [
    '<img src="javascript:{{ poster }}">', '<img src="//{{ host }}/a.jpg">',
    '<pre><code class="wrong-{{ language }}">x</code></pre>',
    '<ol start="2147483648"><li>x</li></ol>', '<ol start="{{ number }}" onclick="x"><li>x</li></ol>',
    '<pre>' + '界' * 11000 + '</pre>',
    '<ol><li>x</li><li>' + 'x' * 32743 + '</li></ol>',
    '<ol reversed><li>' + 'x' * 32732 + '</li><li>tail</li></ol>',
    '<ol reversed><li>a</li><li>' + '界' * 10910 + 'x</li>' + '<li>z</li>' * 9 + '</ol>',
    '<details><summary>标题</summary>' + '<p>x</p>' * 500 + '</details>',
])
def test_save_rejects_known_unsafe_source_and_unsplittable_semantics(source) -> None:
    """
    静态危险协议、无效属性和无法安全分段的容器在保存时已失败。
    """
    with pytest.raises(ValueError):
        validate_templates({"downloadAdded": {"rich_message": source}})


@pytest.mark.parametrize("source,context", [
    ('<img src="{{ poster }}">', {"poster": "javascript:alert(1)"}),
    ('<pre><code class="{{ language_class }}">x</code></pre>', {"language_class": "wrong-python"}),
    ('<pre><code class="{{ language_class }}">x</code></pre>', {"language_class": "language-python extra"}),
    ('<img src="{{ poster }}">', {"poster": "https://user:pass@fixture.example/x"}),
    ('<ol start="{{ number }}"><li>x</li></ol>', {"number": 2147483648}),
    ('<ol><li value="{{ number }}">x</li></ol>', {"number": "1 onload=bad"}),
    ('<pre>{{ overview }}</pre>', {"overview": "界" * 11000}),
    ('<details><summary>标题</summary>{{ overview }}</details>', {"overview": "界" * 11000}),
    ('<ol reversed><li>{{ overview }}{{ overview }}{{ overview }}{{ overview }}{{ overview }}</li><li>tail</li></ol>',
     {"overview": "x" * 6547}),
    ('<ol reversed><li>a</li><li>{{ overview }}{{ overview }}{{ overview }}{{ overview }}{{ overview }}x</li>'
     + '<li>z</li>' * 9 + '</ol>', {"overview": "x" * 6546}),
])
def test_final_dynamic_attributes_and_atomic_container_budget_are_revalidated(source, context) -> None:
    """
    保存允许的动态模板仍需完整检查最终协议、编号和语义容器大小。
    """
    assert validate_templates({"downloadAdded": {"rich_message": source}})
    with pytest.raises(TemplateRenderError) as error:
        _render_html(source, context)
    assert error.value.diagnostic.field == "rich_message"
    assert error.value.diagnostic.line is None
    assert error.value.diagnostic.column is None
