"""
Telegram 通知富 HTML 的白名单、实体、结构和分段边界测试。
"""

import pytest

from app.adapters.external.html import split_telegram_rich_html
from app.domain.html import (
    TELEGRAM_RICH_HTML_BYTE_LIMIT,
    TelegramRichHtmlError,
    telegram_rich_html_plain_text,
    validate_telegram_rich_html,
)


@pytest.mark.parametrize("source", [
    "<script>alert(1)</script>",
    '<b class="x">文本</b>',
    '<a href="javascript:alert(1)">链接</a>',
    '<a href="https://user:pass@example.test/">链接</a>',
    "<b><i>错序</b></i>",
    "<p><table><tr><td>错层</td></tr></table></p>",
    "<b>坏实体 &other;</b>",
    "<b>未转义 & 字符</b>",
    "<p style=\"color:red\">样式</p>",
    "<table>&amp;<tr><td>x</td></tr></table>",
    "<table><tr>&#65;<td>x</td></tr></table>",
    "<?instruction?>正文",
    '<a href="https://example.test:bad/">链接</a>',
    '<a href="https://example.test/\n">链接</a>',
    "<b>" * 65 + "深度" + "</b>" * 65,
    "<br>" * 5001,
])
def test_validator_rejects_unsafe_or_malformed_html(source: str) -> None:
    """
    标签、属性、链接、嵌套、实体及解析预算均必须符合 Telegram 的受限 HTML 合同。
    """
    with pytest.raises(TelegramRichHtmlError):
        validate_telegram_rich_html(source)


def test_validator_normalizes_safe_html_and_preserves_entities() -> None:
    """
    白名单 HTML 保留安全实体，普通文本中的特殊字符统一编码。
    """
    assert validate_telegram_rich_html("<b>标题 &amp; 正文</b>") == "<b>标题 &amp; 正文</b>"
    with pytest.raises(TelegramRichHtmlError):
        validate_telegram_rich_html("<b>标题 & 正文</b>")
    assert validate_telegram_rich_html('<a href="https://example.test/?a=1&amp;b=2">链接</a>') == (
        '<a href="https://example.test/?a=1&amp;b=2">链接</a>'
    )


@pytest.mark.parametrize("name", ["colspan", "rowspan"])
def test_long_span_digits_keep_html_field_diagnostics(name: str) -> None:
    """
    数字串先受限再转换整数，错误始终携带 HTML 位置。
    """
    source = '<table><tr><td ' + name + '="' + '9' * 5000 + '">x</td></tr></table>'
    with pytest.raises(TelegramRichHtmlError) as error:
        validate_telegram_rich_html(source)
    assert error.value.line == 1
    assert error.value.column is not None


@pytest.mark.parametrize("label", ["查看详情", "https://example.test/history", "<b>详情</b>"])
def test_plain_fallback_preserves_anchor_url_without_duplicates(label: str) -> None:
    """
    纯文本回退保留锚点地址，标签本身为 URL 时不重复。
    """
    url = "https://example.test/history"
    plain = telegram_rich_html_plain_text(f'<a href="{url}">{label}</a>')
    assert plain.count(url) == 1
    assert '<b>' not in plain


@pytest.mark.parametrize("span", ["0000001", "００１", "0" * 5000 + "1"])
def test_span_normalization_keeps_valid_decimal_spellings(span: str) -> None:
    """
    前导零及十进制数字保留既有语义，不通过大整数转换读取跨度。
    """
    source = f'<table><tr><td colspan="{span}">值</td></tr></table>'
    assert validate_telegram_rich_html(source) == '<table><tr><td colspan="1">值</td></tr></table>'


def test_validator_reports_line_and_column_for_invalid_html() -> None:
    """
    HTML 错误保留 1-based 行列，可供编辑器准确定位。
    """
    with pytest.raises(TelegramRichHtmlError) as error:
        validate_telegram_rich_html("<b>第一行</b>\n<script>坏内容</script>")
    assert error.value.line == 2
    assert error.value.column == 1


def test_splitter_keeps_entities_and_open_tags_inside_individual_chunks() -> None:
    """
    超长内联内容按 Unicode 字符边界分段，每段都能独立通过完整校验。
    """
    text = "界" * 11000
    chunks = split_telegram_rich_html(f"<b>{text[:10919]}>" + f"{text[10919:]}&amp;</b>")
    assert len(chunks) > 1
    assert all(len(chunk.encode("utf-8")) <= TELEGRAM_RICH_HTML_BYTE_LIMIT for chunk in chunks)
    assert all(validate_telegram_rich_html(chunk) == chunk for chunk in chunks)
    assert "".join(telegram_rich_html_plain_text(chunk) for chunk in chunks) == text[:10919] + ">" + text[10919:] + "&"


def test_validator_rejects_source_larger_than_explicit_safety_budget() -> None:
    """
    大于后端 128 KiB 源文限制的正文在解析前被拒绝。
    """
    with pytest.raises(TelegramRichHtmlError, match="安全输入限制"):
        validate_telegram_rich_html("x" * (128 * 1024 + 1))


def test_splitter_applies_block_limit_per_chunk_and_handles_void_tags() -> None:
    """
    整体超过五百区块仍可分段，void 元素不会形成未闭合的跨段上下文。
    """
    source = "<p>正文<br>下一行</p><hr>" * 300
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == 2
    assert all(validate_telegram_rich_html(chunk, block_limit=500) == chunk for chunk in chunks)
    assert sum(chunk.count("<p>") for chunk in chunks) == 300
    assert sum(chunk.count("<hr>") for chunk in chunks) == 300


@pytest.mark.parametrize("length", [10, 32700, 32730])
def test_rowspan_table_is_not_split_across_related_rows(length: int) -> None:
    """
    跨行单元格表格保持整表对应关系，超出单条容量时明确拒绝。
    """
    source = '<table><tr><td rowspan="2">归属A</td><td>' + 'x' * length + '</td></tr><tr><td>条目B</td></tr></table>'
    if length > 100:
        with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
            split_telegram_rich_html(source)
    else:
        assert split_telegram_rich_html(source) == [source]


@pytest.mark.parametrize("source", [
    '<table bordered><tbody><tr><td colspan="3">' + "界" * 20000 + "&amp;</td></tr></tbody></table>",
    '<table><tr><td>标签</td><td>' + "x" * 33000 + '</td><td>尾列</td></tr></table>',
])
def test_splitter_rejects_oversized_rows_instead_of_shifting_columns(source: str) -> None:
    """
    单行不能容纳时明确拒绝，避免从第二列断开后把续文当作第一列。
    """
    with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
        split_telegram_rich_html(source)


@pytest.mark.parametrize("section", ["", "tbody", "thead", "tfoot"])
def test_splitter_preserves_complete_table_rows_and_column_spans(section: str) -> None:
    """
    表格只能在完整行之间分段，保留行内列顺序、合并列和全部字符。
    """
    rows = [f'<tr><td>{index}</td><td colspan="2">' + "界" * 6000 + '</td><td>尾列</td></tr>' for index in range(3)]
    opening, closing = (f"<{section}>", f"</{section}>") if section else ("", "")
    source = f"<table bordered>{opening}{''.join(rows)}{closing}</table>"
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == 3
    for chunk, row in zip(chunks, rows):
        assert chunk == f"<table bordered>{opening}{row}{closing}</table>"
        assert validate_telegram_rich_html(chunk) == chunk
    assert "\n".join(telegram_rich_html_plain_text(chunk) for chunk in chunks) == telegram_rich_html_plain_text(source)


@pytest.mark.parametrize("source", [
    '<p><ins>下划线</ins><strike>删除</strike><mark>重点</mark>H<sub>2</sub>O<sup>2</sup><tg-spoiler>秘密</tg-spoiler></p>',
    '<h1>一</h1><h2>二</h2><h3>三</h3><h4>四</h4><h5>五</h5><h6>六</h6><footer>页脚</footer>',
    '<pre><code class="language-c++">  int main()\n    return 0;</code></pre>',
    '<ol start="-2" type="A" reversed><li value="0" type="i">零<ul><li>子项</li></ul></li></ol>',
    '<ul><li><input type="checkbox" checked/>完成</li><li><input type="checkbox">未完成</li></ul>',
    '<blockquote expandable><p>引用</p><cite>作者</cite></blockquote><aside>摘录<cite>作者</cite></aside>',
    '<details open><summary><b>标题</b></summary><p>正文</p><img src="https://fixture.example/a.jpg"/></details>',
    '<blockquote><table><tr><td>引用表格</td></tr></table></blockquote>',
    '<p>&apos;&nbsp;&hellip;&mdash;&ndash;&lsquo;&rsquo;&ldquo;&rdquo;</p>',
])
def test_common_rich_tags_accept_documented_attributes_and_structure(source: str) -> None:
    """
    常用标签遵守共同结构矩阵，void 元素规范化后仍可重复验证。
    """
    normalized = validate_telegram_rich_html(source)
    assert validate_telegram_rich_html(normalized) == normalized
    assert split_telegram_rich_html(source) == [normalized]


@pytest.mark.parametrize("source", [
    '<code class="language-python">x</code>', '<pre class="language-python">x</pre>',
    '<pre><code class="language-">x</code></pre>', '<pre><b>x</b></pre>', '<pre><code>x</code>尾部</pre>',
    '<ul>游离文字<li>项</li></ul>', '<ol><p>错层</p></ol>', '<li>游离项</li>',
    '<ul><li value="2">项</li></ul>', '<ol start="2147483648"><li>项</li></ol>',
    '<ol type="checkbox"><li>项</li></ol>', '<ol start="-2147483648" reversed><li>一</li><li>二</li></ol>',
    '<input type="checkbox">', '<ul><li>文字<input type="checkbox"></li></ul>',
    '<ul><li><input type="checkbox"><input type="checkbox"></li></ul>', '<ul><li><input type="text"></li></ul>',
    '<blockquote expandable="false">x</blockquote>', '<aside><p>x</p></aside>',
    '<cite>游离</cite>', '<blockquote><cite>a</cite>尾部</blockquote>', '<blockquote><cite>a</cite><cite>b</cite></blockquote>',
    '<details>缺失标题</details>', '<details><p>正文</p><summary>迟到</summary></details>',
    '<details><summary>a</summary><summary>b</summary></details>', '<summary>游离</summary>',
    '<details><summary><p>块标题</p></summary>x</details>', '<img src="tg://photo?id=1">',
    '<img src="/relative.jpg">', '<img src="https://u:p@fixture.example/x">', '<img src="javascript:alert(1)">',
    '<img src="https://fixture.example/x" alt="x">', '<p><img src="https://fixture.example/x"></p>',
    '<table><tr><td><img src="https://fixture.example/x"></td></tr></table>',
    '<img src="https://fixture.example/x"></img>', '<details open="false"><summary>x</summary>y</details>',
])
def test_common_rich_tags_reject_invalid_attributes_and_structure(source: str) -> None:
    """
    禁止属性、游离节点、错位媒体、重复标题和任务控件均返回可定位错误。
    """
    with pytest.raises(TelegramRichHtmlError) as error:
        validate_telegram_rich_html(source)
    assert error.value.line is not None and error.value.column is not None


@pytest.mark.parametrize("tag", ["pre", "blockquote", "aside"])
def test_semantic_containers_cannot_be_reopened_to_hide_overflow(tag: str) -> None:
    """
    超长语义容器在共同校验阶段失败，避免预览和正式发送使用不同结果。
    """
    with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
        validate_telegram_rich_html(f"<{tag}>" + "界" * 11000 + f"</{tag}>")


def test_nested_block_media_depth_and_table_column_budgets() -> None:
    """
    嵌套块、媒体、协议深度及跨行列宽均按最终结构计量。
    """
    with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
        validate_telegram_rich_html('<details><summary>标题</summary>' + '<p>项</p>' * 500 + '</details>')
    with pytest.raises(TelegramRichHtmlError, match="16"):
        validate_telegram_rich_html('<b>' * 17 + '深' + '</b>' * 17)
    with pytest.raises(TelegramRichHtmlError, match="20 列"):
        validate_telegram_rich_html('<table><tr><td colspan="20" rowspan="2">x</td></tr><tr><td>超宽</td></tr></table>')
    source = ''.join(f'<img src="https://fixture.example/{index}.jpg">' for index in range(51))
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == 2
    assert [chunk.count('<img ') for chunk in chunks] == [50, 1]
    assert ''.join(chunks) == source
    with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
        validate_telegram_rich_html('<blockquote>' + source + '</blockquote>')


@pytest.mark.parametrize("reversed_attr,start,expected", [('', 7, '8'), (' reversed', 7, '6')])
def test_ordered_list_splitting_preserves_numbering_media_and_semantics(reversed_attr, start, expected) -> None:
    """
    有序列表仅在完整项之间拆分，保留方向、编号样式、引用和每张图片一次。
    """
    item = '<li><blockquote expandable>引文<cite>作者</cite></blockquote>' + '界' * 6000
    source = f'<ol start="{start}" type="A"{reversed_attr}>' + item + '<img src="https://fixture.example/1.jpg"></li>'
    source += item + '<img src="https://fixture.example/2.jpg"></li></ol>'
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == 2
    assert f'start="{expected}"' in chunks[1]
    assert all(chunk.count('<li>') == 1 and chunk.count('<blockquote expandable>') == 1 for chunk in chunks)
    assert sum(chunk.count('https://fixture.example/1.jpg') for chunk in chunks) == 1
    assert sum(chunk.count('https://fixture.example/2.jpg') for chunk in chunks) == 1
    assert all('type="A"' in chunk for chunk in chunks)




@pytest.mark.parametrize("opening,second_attributes,large_length,expected_start,item_count,large_index,accepted", [
    ('<ol start="10" reversed>', '', 32731, '9', 3, 1, True),
    ('<ol start="100" reversed>', '', 32730, '99', 3, 1, True),
    ('<ol start="-1">', '', 32740, '0', 3, 1, True),
    ('<ol reversed start="10">', ' value="2147483647"', 32712, '9', 3, 1, True),
    ('<ol reversed>', '', 32731, '9', 10, 1, True),
    ('<ol reversed>', '', 32730, '99', 100, 1, True),
    ('<ol reversed>', '', 32730, '10', 11, 1, True),
    ('<ol reversed>', '', 32731, '1', 3, 2, True),
    ('<ol reversed>', '', 32731, '1', 12, 11, True),
    ('<ol reversed>', '', 32731, '1', 100, 99, True),
    ('<ol reversed>', '', 32731, '10', 11, 1, False),
    ('<ol reversed>', '', 32731, '11', 12, 1, False),
    ('<ol reversed>', '', 32731, '98', 99, 1, False),
    ('<ol reversed>', '', 32731, '99', 100, 1, False),
    ('<ol reversed>', '', 32730, '100', 101, 1, False),
])
def test_ordered_list_split_accounts_for_normalized_continuation_number(
    opening: str, second_attributes: str, large_length: int, expected_start: str,
    item_count: int, large_index: int, accepted: bool,
) -> None:
    """
    有序列表各项按真实续段编号计预算，保留显式 value、缩位边界及末项编号。
    """
    items = [f'<li{second_attributes}>{"x" * large_length}</li>' if index == large_index
             else '<li>z</li>' for index in range(item_count)]
    source = opening + ''.join(items) + '</ol>'
    if not accepted:
        for operation in (validate_telegram_rich_html, split_telegram_rich_html):
            with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
                operation(source)
        return
    validate_telegram_rich_html(source)
    chunks = split_telegram_rich_html(source)
    large_chunk = next(chunk for chunk in chunks if 'x' in chunk)
    assert len(chunks) == (2 if large_index == item_count - 1 else 3)
    assert f'start="{expected_start}"' in large_chunk.split(">", 1)[0]
    assert len(large_chunk.encode("utf-8")) == TELEGRAM_RICH_HTML_BYTE_LIMIT
    assert all(len(chunk.encode("utf-8")) <= TELEGRAM_RICH_HTML_BYTE_LIMIT for chunk in chunks)
    assert sum(chunk.count("x") for chunk in chunks) == large_length
    assert sum(chunk.count("<li") for chunk in chunks) == item_count
    if second_attributes:
        assert '<li value="2147483647">' in large_chunk


@pytest.mark.parametrize("start", ["9", "000000009", "+00000009"])
def test_ordered_list_boundary_uses_normalized_explicit_start_width(start: str) -> None:
    """
    规范化前导零或正号不会掩盖续段编号变长后超出单段预算。
    """
    small = f'<ol start="{start}"><li>x</li></ol>'
    assert validate_telegram_rich_html(small) == '<ol start="9"><li>x</li></ol>'
    source = f'<ol start="{start}"><li>a</li><li>{"x" * 32740}</li><li>z</li></ol>'
    with pytest.raises(TelegramRichHtmlError, match="无法安全分段"):
        validate_telegram_rich_html(source)


def test_plain_fallback_preserves_code_task_labels_quotes_and_image_only() -> None:
    """
    回退保留缩进、编号、任务状态、引用、折叠正文和仅图片可读链接。
    """
    source = '<pre><code>  a\n    b</code></pre><ol reversed><li><input type="checkbox" checked>已完成</li><li>待办</li></ol>'
    source += '<blockquote>引文<cite>作者</cite></blockquote><details><summary>详情</summary>正文</details>'
    plain = telegram_rich_html_plain_text(source)
    assert plain.startswith('  a\n    b\n')
    assert '2. [x] 已完成' in plain and '1. 待办' in plain
    assert '> 引文' in plain and '—— 作者' in plain and '详情\n正文' in plain
    assert telegram_rich_html_plain_text('<img src="https://fixture.example/only.jpg">') == '图片：https://fixture.example/only.jpg'

@pytest.mark.parametrize("whitespace", ["&#32;", "&nbsp;", "\n\t", "&#10;"])
@pytest.mark.parametrize("tag", ["ul", "ol"])
@pytest.mark.parametrize("long_list", [False, True])
def test_list_whitespace_entities_are_safe_between_items(whitespace, tag, long_list) -> None:
    """
    已校验的列表间空白实体不会被当作列表项读取，也不导致内部异常。
    """
    body = "界" * 6000 if long_list else ""
    source = f'<{tag}>{whitespace}<li>A{body}</li>{whitespace}<li>B{body}</li></{tag}>'
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == (2 if long_list else 1)
    assert sum(chunk.count("<li>") for chunk in chunks) == 2
    assert sum(chunk.count("A") for chunk in chunks) == sum(chunk.count("B") for chunk in chunks) == 1
    assert 'A' in telegram_rich_html_plain_text(source)
    with pytest.raises(TelegramRichHtmlError):
        validate_telegram_rich_html(f'<{tag}>&#65;<li>A</li></{tag}>')


@pytest.mark.parametrize("explicit_value", [False, True])
def test_reversed_list_without_start_preserves_first_and_later_labels(explicit_value) -> None:
    """
    倒序列表跨段时首段固定原列表长度，后段继承显式 value 后的真实编号。
    """
    source = '<ol reversed>'
    for index in range(6):
        value = ' value="12"' if explicit_value and index == 2 else ''
        source += f'<li{value}>' + str(index) + 'x' * 6999 + '</li>'
    source += '</ol>'
    chunks = split_telegram_rich_html(source)
    assert len(chunks) == 2
    assert chunks[0].startswith('<ol reversed start="6">')
    assert chunks[1].startswith(f'<ol reversed start="{10 if explicit_value else 2}">')
    assert sum(chunk.count('<li') for chunk in chunks) == 6
    assert all(validate_telegram_rich_html(chunk, block_limit=500, media_limit=50) == chunk for chunk in chunks)

@pytest.mark.parametrize("suffix", ["\n", "<b></b>", " \n<b>\t</b>", "<br>"])
def test_splitter_discards_unsendable_tail_after_full_text_chunk(suffix: str) -> None:
    """
    满段后的空白和空标记不生成平台拒绝的尾段，完整正文仍可投递。
    """
    body = "x" * TELEGRAM_RICH_HTML_BYTE_LIMIT
    assert split_telegram_rich_html(body + suffix) == [body]


def test_splitter_discards_empty_block_chunk_before_actual_content() -> None:
    """
    空段落耗尽区块预算时不单独投递，后续真实正文保持原样。
    """
    assert split_telegram_rich_html("<p></p>" * 500 + "<p>正文</p>") == ["<p>正文</p>"]


def test_splitter_recounts_implicit_paragraph_after_byte_boundary() -> None:
    """
    行内元素换到新段时计入新建的隐式段落，后续五百段落继续安全拆分。
    """
    body = "x" * (TELEGRAM_RICH_HTML_BYTE_LIMIT - 2)
    chunks = split_telegram_rich_html(body + "<b>a</b>" + "<p>a</p>" * 500)
    assert chunks == [body, "<b>a</b>" + "<p>a</p>" * 499, "<p>a</p>"]
    assert all(validate_telegram_rich_html(chunk, block_limit=500) == chunk for chunk in chunks)


@pytest.mark.parametrize("source", ['<p>a</p>' * 1500, '<b>' + '界' * 20000 + '</b>'])
def test_splitter_scans_source_a_bounded_number_of_times(monkeypatch, source) -> None:
    """
    大量小块和长文本只接受线性总扫描量，避免用脆弱墙钟阈值掩盖平方退化。
    """
    from app.domain import html

    scanned = []
    original = html._TelegramHtmlParser.feed

    def record_feed(parser, data):
        """
        记录实际交给共同领域解析器的字节量，保留完整生产校验。
        """
        scanned.append(len(data.encode('utf-8')))
        return original(parser, data)

    monkeypatch.setattr(html._TelegramHtmlParser, 'feed', record_feed)
    chunks = split_telegram_rich_html(source)
    assert len(chunks) > 1
    assert sum(scanned) <= 8 * len(source.encode('utf-8'))
    assert len(scanned) <= 3 * len(chunks) + 4
