"""
无业务状态的文本识别、清理、转换和分段能力。
"""

import html
import random
import re
from collections.abc import Mapping
from typing import Any, Dict, Generator, List, Optional, TypedDict, Union, overload

import moviepilot_rust

from app.foundation.url import is_safe_http_url


def _escape_notification_text(value: str, text_format: str) -> str:
    """
    把外部文本转为指定语法的数据，避免注入格式、链接或群体提醒。

    :param value: 外部原始文本
    :param text_format: 目标文本格式：markdown、card_markdown、mrkdwn 或其他兼容格式
    :return: 已按目标格式转义的文本
    """
    value = value.replace("@", "@\u200b")
    if text_format == "markdown":
        value = value.replace("<", "＜").replace(">", "＞")
        return re.sub(r"[\\`*_{}\[\]()#+.!|~-]", lambda match: "\\" + match[0], value)
    if text_format == "card_markdown":
        return _escape_card_markdown_text(value)
    value = html.escape(value, quote=False)
    if text_format == "mrkdwn":
        return value.translate({ord("*"): "＊", ord("_"): "＿", ord("~"): "～", ord("`"): "ˋ"})
    return re.sub(r"[\\`*_{}\[\]()#+.!|~-]", lambda match: f"&#{ord(match[0])};", value)


# Telegram 折叠引用是不可拆分的原子块，单段超过该字节数时降级为可分段的普通段落。
_COLLAPSED_BLOCK_BYTES = 16384
_LINK_ROW_LABEL = "链接"
# 飞书卡片 Markdown 单个组件最多四个表格，每个表格最多五行数据。
_CARD_FIELD_TABLE_ROWS = 5
_CARD_FIELD_TABLE_LIMIT = 4
# 用全角近形字符阻断格式、HTML、链接和表格注入，普通标点保持原样展示。
_CARD_MARKDOWN_TRANSLATION = str.maketrans({
    "\\": "＼",
    "<": "＜",
    ">": "＞",
    "`": "｀",
    "*": "＊",
    "_": "＿",
    "~": "～",
    "[": "［",
    "]": "］",
    "|": "｜",
    "#": "＃",
})


def render_notification(
    title: Optional[str],
    blocks: List[Dict[str, Any]],
    text_format: str,
    fields: Optional[List[Dict[str, Any]]] = None,
    links: Optional[List[Dict[str, Any]]] = None,
    footer: Optional[str] = None,
) -> str:
    """
    把通用标题、字段、链接、段落和页脚转换为指定格式，不读取渠道配置或识别业务含义。

    版式固定为标题、字段、链接、段落、页脚。只有 rich_html 输出总标题，其他格式的标题由渠道单独显示。

    :param title: 通知总标题，仅在 rich_html 格式中输出
    :param blocks: 含 title、text 和可选 collapsed 的文本段落，原文会按格式转义
    :param text_format: 目标文本格式：markdown、card_markdown、mrkdwn、rich_html 或 plain
    :param fields: 含 label、value 和可选 full_width 的字段行；默认没有字段
    :param links: 含 label 和 url 的链接；不是安全 http(s) 地址的链接会被忽略
    :param footer: 通知页脚文本，例如来源说明；空白内容忽略
    :return: 可交给对应渠道渲染的文本
    """
    safe_fields = [field for field in fields or [] if field.get("label") or field.get("value")]
    safe_links = [link for link in links or [] if is_safe_http_url(str(link.get("url") or ""))]
    safe_footer = str(footer).strip() if footer is not None else ""
    if text_format == "rich_html":
        return _render_notification_html(title, blocks, safe_fields, safe_links, safe_footer)
    if text_format == "plain":
        return _render_notification_plain(blocks, safe_fields, safe_links, safe_footer)
    return _render_notification_markdown(blocks, text_format, safe_fields, safe_links, safe_footer)


def _escape_card_markdown_text(value: str) -> str:
    """
    转义飞书卡片 Markdown 的控制字符，避免普通标点变成 HTML 数字实体。

    卡片会把 ``&#45;`` 等实体原样展示，因此用全角近形字符阻断格式、链接、表格和
    HTML 标签，日期连字符、小数点等普通文本保持原样。

    :param value: 外部原始文本
    :return: 保留普通标点并阻断卡片 Markdown 结构的文本
    """
    escaped = value.translate(_CARD_MARKDOWN_TRANSLATION)
    return "\n".join(_protect_card_markdown_line(line) for line in escaped.split("\n"))


def _protect_card_markdown_line(line: str) -> str:
    """
    改写行首列表和分隔线标记，避免普通多行正文被解析为块级结构。

    :param line: 已按字符表转义的单行文本
    :return: 不会被解析为无序列表、有序列表或分隔线的单行文本
    """
    unordered = re.match(r"^(\s*)([+-])(?=\s)", line)
    if unordered:
        marker = "－" if unordered.group(2) == "-" else "＋"
        line = f"{unordered.group(1)}{marker}{line[unordered.end():]}"
    ordered = re.match(r"^(\s*)(\d+)([.)])(?=\s)", line)
    if ordered:
        marker = "．" if ordered.group(3) == "." else "）"
        line = f"{ordered.group(1)}{ordered.group(2)}{marker}{line[ordered.end():]}"
    if re.fullmatch(r"\s*-{3,}\s*", line):
        line = line.replace("-", "－", 1)
    return line


def _card_inline_text(value: Any) -> str:
    """
    转义表格单元格和标题中的单行文本，压平换行避免破坏卡片结构。

    :param value: 原始字段或标题内容
    :return: 不含换行的安全文本
    """
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return _escape_notification_text(text, "card_markdown").strip()


def _render_card_fields(fields: List[Dict[str, Any]]) -> List[str]:
    """
    将字段按两两并排的行分块渲染为飞书卡片 Markdown 表格。

    单个 Markdown 组件最多四个表格，每个表格除表头外最多五行数据；超出表格
    限制的字段退回为带标签的文本行，保证内容不丢失。

    :param fields: 已过滤空字段的通知字段列表
    :return: 字段表格段落及超出表格限制时的字段文本段落
    """
    rows: List[List[Dict[str, Any]]] = []
    for field in fields:
        if (not field.get("full_width") and rows and len(rows[-1]) == 1
                and not rows[-1][0].get("full_width")):
            rows[-1].append(field)
        else:
            rows.append([field])
    paired = any(len(row) == 2 for row in rows)
    row_limit = _CARD_FIELD_TABLE_ROWS * _CARD_FIELD_TABLE_LIMIT
    table_rows = rows[:row_limit]
    paragraphs: List[str] = []
    for start in range(0, len(table_rows), _CARD_FIELD_TABLE_ROWS):
        chunk = table_rows[start:start + _CARD_FIELD_TABLE_ROWS]
        header = "| 字段 | 值 | 字段 | 值 |" if paired else "| 字段 | 值 |"
        separator = "| --- | --- | --- | --- |" if paired else "| --- | --- |"
        lines = [header, separator]
        for row in chunk:
            cells: List[str] = []
            for item in row:
                cells.append(_card_inline_text(item.get("label") or ""))
                cells.append(_card_inline_text(item.get("value") or ""))
            if paired:
                cells.extend([""] * (4 - len(cells)))
            lines.append("| " + " | ".join(cells) + " |")
        paragraphs.append("\n".join(lines))
    overflow_lines: List[str] = []
    for row in rows[row_limit:]:
        for item in row:
            label = _card_inline_text(item.get("label") or "")
            value = _card_inline_text(item.get("value") or "")
            if label and value:
                overflow_lines.append(f"- **{label}**：{value}")
            elif label or value:
                overflow_lines.append(f"- {label or value}")
    if overflow_lines:
        paragraphs.append("\n".join(overflow_lines))
    return paragraphs


def _render_notification_card_markdown(
    blocks: List[Dict[str, Any]], fields: List[Dict[str, Any]], links: List[Dict[str, Any]],
    footer: str = "",
) -> str:
    """
    生成飞书卡片 Markdown：字段为表格，链接独立成段，段落标题分组并保留层级。

    :param blocks: 含标题和正文的通知段落，按原顺序输出
    :param fields: 通知字段列表，按整行标记两两并排并拆分为容量受限的表格
    :param links: 已校验的安全链接，以 Markdown 链接连接为一段
    :param footer: 通知页脚，不附加额外标记
    :return: 可直接交给卡片 Markdown 组件渲染的正文
    """
    paragraphs = _render_card_fields(fields)
    if links:
        paragraphs.append(" · ".join(_format_markdown_link(link, "card_markdown") for link in links))
    items: List[str] = []
    in_section = False
    for block in blocks:
        block_title, block_text = block.get("title"), block.get("text")
        if not block_title and not block_text:
            continue
        if block_title and not block_text:
            if items:
                paragraphs.append("\n".join(items))
                items = []
            paragraphs.append(f"### {_card_inline_text(block_title)}")
            in_section = True
            continue
        if block_title and in_section:
            title = _card_inline_text(block_title)
            body = _escape_notification_text(str(block_text or ""), "card_markdown")
            body = body.replace("\n", "\n  ")
            items.append(f"- **{title}**\n  {body}")
            continue
        if items:
            paragraphs.append("\n".join(items))
            items = []
        lines = []
        if block_title:
            lines.append(f"### {_card_inline_text(block_title)}")
        if block_text:
            lines.append(_escape_notification_text(str(block_text), "card_markdown"))
        if lines:
            paragraphs.append("\n".join(lines))
    if items:
        paragraphs.append("\n".join(items))
    if footer:
        paragraphs.append(_escape_notification_text(footer, "card_markdown"))
    return "\n\n".join(paragraphs)


def _render_notification_markdown(
    blocks: List[Dict[str, Any]], text_format: str, fields: List[Dict[str, Any]], links: List[Dict[str, Any]],
    footer: str = "",
) -> str:
    """
    生成 markdown、card_markdown 或 mrkdwn 正文；飞书卡片使用字段表格和分组标题，
    其余格式字段逐行输出，折叠段落按普通段落处理。
    """
    if text_format == "card_markdown":
        return _render_notification_card_markdown(blocks, fields, links, footer)
    bold = "*" if text_format == "mrkdwn" else "**"
    paragraphs = []
    if fields:
        paragraphs.append("\n".join(
            f"{bold}{_escape_notification_text(str(field.get('label') or ''), text_format)}{bold}："
            f"{_escape_notification_text(str(field.get('value') or ''), text_format)}"
            for field in fields
        ))
    if links:
        paragraphs.append(" · ".join(_format_markdown_link(link, text_format) for link in links))
    for block in blocks:
        lines = []
        block_title, block_text = block.get("title"), block.get("text")
        if block_title:
            lines.append(f"{bold}{_escape_notification_text(block_title, text_format)}{bold}")
        if block_text:
            lines.append(_escape_notification_text(block_text, text_format))
        if lines:
            paragraphs.append("\n".join(lines))
    if footer:
        paragraphs.append(_escape_notification_text(footer, text_format))
    return "\n\n".join(paragraphs)


def _format_markdown_link(link: Dict[str, Any], text_format: str) -> str:
    """
    按格式生成单个链接；地址中会截断链接语法的字符改为百分号编码。
    """
    label = _escape_notification_text(str(link.get("label") or link["url"]), text_format)
    url = str(link["url"]).replace("<", "%3C").replace(">", "%3E")
    if text_format == "mrkdwn":
        return f"<{url.replace('|', '%7C')}|{label}>"
    return f"[{label}]({url.replace('(', '%28').replace(')', '%29')})"


def _render_notification_plain(
    blocks: List[Dict[str, Any]], fields: List[Dict[str, Any]], links: List[Dict[str, Any]],
    footer: str = "",
) -> str:
    """
    生成不含任何标记和转义的纯文本，用作历史记录与不支持富文本渠道的回退。
    """
    paragraphs = []
    if fields:
        paragraphs.append("\n".join(f"{field.get('label') or ''}：{field.get('value') or ''}" for field in fields))
    if links:
        paragraphs.append("\n".join(f"{link.get('label') or link['url']}：{link['url']}" for link in links))
    for block in blocks:
        lines = [str(value) for value in (block.get("title"), block.get("text")) if value]
        if lines:
            paragraphs.append("\n".join(lines))
    if footer:
        paragraphs.append(footer)
    return "\n\n".join(paragraphs)


def _escape_html_text(value: Any) -> str:
    """
    把外部文本转为 HTML 文本节点，阻断群体提醒并保留换行。
    """
    return html.escape(str(value).replace("@", "@\u200b"), quote=False).replace("\n", "<br>")


def _render_notification_html(
    title: Optional[str], blocks: List[Dict[str, Any]], fields: List[Dict[str, Any]], links: List[Dict[str, Any]],
    footer: str = "",
) -> str:
    """
    生成 Telegram 受限 HTML：字段为表格，分节内条目为列表，折叠段落为可展开引用，页脚为 footer。

    不含分节标题的卡片通知使用 ``<h3>`` 总标题；
    含分节标题的长报告保留 ``<h2>`` 总标题与 ``<h3>`` 分节标题层级。
    """
    parts = []
    has_sections = any(block.get("title") and not block.get("text") for block in blocks)
    if title:
        heading_tag = "h2" if has_sections else "h3"
        parts.append(f"<{heading_tag}>{_escape_html_text(title)}</{heading_tag}>")
    links_html = " · ".join(
        f'<a href="{html.escape(str(link["url"]), quote=True)}">{_escape_html_text(link.get("label") or link["url"])}</a>'
        for link in links
    )
    if fields:
        parts.append(_render_fields_html(fields, links_html))
    elif links_html:
        parts.append(f"<p>{links_html}</p>")
    items: List[str] = []
    in_section = False
    for block in blocks:
        block_title, block_text = block.get("title"), block.get("text")
        if block.get("collapsed") and block_text and _collapsible(block_title, block_text):
            parts.extend(_flush_items(items))
            heading = f"<b>{_escape_html_text(block_title)}</b><br>" if block_title else ""
            parts.append(f"<blockquote expandable>{heading}{_escape_html_text(block_text)}</blockquote>")
            continue
        if block_title and not block_text:
            parts.extend(_flush_items(items))
            parts.append(f"<h3>{_escape_html_text(block_title)}</h3>")
            in_section = True
            continue
        if block_title and in_section:
            items.append(f"<li><p><b>{_escape_html_text(block_title)}</b><br>{_escape_html_text(block_text)}</p></li>")
            continue
        parts.extend(_flush_items(items))
        lines = [f"<b>{_escape_html_text(block_title)}</b>"] if block_title else []
        if block_text:
            lines.append(_escape_html_text(block_text))
        if lines:
            parts.append(f"<p>{'<br>'.join(lines)}</p>")
    parts.extend(_flush_items(items))
    if footer:
        parts.append(f"<footer>{_escape_html_text(footer)}</footer>")
    return "".join(parts)


def _collapsible(title: Optional[str], text: str) -> bool:
    """
    按转义后的体积判断折叠段落是否能作为单个原子块发送，换行和实体会使体积成倍增长。
    """
    return len(f"{_escape_html_text(title or '')}{_escape_html_text(text)}".encode("utf-8")) <= _COLLAPSED_BLOCK_BYTES


def _flush_items(items: List[str]) -> List[str]:
    """
    把连续的分节条目合并为一个列表并清空缓存。
    """
    if not items:
        return []
    merged = f"<ul>{''.join(items)}</ul>"
    items.clear()
    return [merged]


def _render_fields_html(fields: List[Dict[str, Any]], links_html: str) -> str:
    """
    把字段渲染为表格：相邻的非整行字段两两并排，链接作为表格最后一行。
    """
    rows: List[List[Dict[str, Any]]] = []
    for field in fields:
        if (not field.get("full_width") and rows and len(rows[-1]) == 1
                and not rows[-1][0].get("full_width")):
            rows[-1].append(field)
        else:
            rows.append([field])
    span = ' colspan="3"' if any(len(row) == 2 for row in rows) else ""
    html_rows = []
    for row in rows:
        if len(row) == 2:
            html_rows.append("<tr>" + "".join(
                f"<td>{_escape_html_text(item.get('label') or '')}</td>"
                f"<td><b>{_escape_html_text(item.get('value') or '')}</b></td>" for item in row
            ) + "</tr>")
        else:
            html_rows.append(f"<tr><td>{_escape_html_text(row[0].get('label') or '')}</td>"
                             f"<td{span}>{_escape_html_text(row[0].get('value') or '')}</td></tr>")
    if links_html:
        html_rows.append(f"<tr><td>{_LINK_ROW_LABEL}</td><td{span}>{links_html}</td></tr>")
    return f"<table bordered striped compact><tbody>{''.join(html_rows)}</tbody></table>"


def cut(text: str, HMM: bool = True, cut_all: bool = False) -> list[str]:
    """
    通过统一原生入口执行中文分词。

    :param text: 待分词的中文文本
    :param HMM: 是否启用隐马尔可夫模型识别未登录词
    :param cut_all: 是否采用全模式分词
    :return: 原生分词器产生的词语列表
    """
    words: list[str] = moviepilot_rust.jieba_cut(text, hmm=HMM, cut_all=cut_all)
    return words


def convert(text: str, target: str) -> str:
    """
    通过统一入口执行 MediaWiki 中文简繁转换。

    :param text: 待转换的中文文本
    :param target: MediaWiki 转换目标代码，例如 zh-cn 或 zh-tw
    :return: 转换后的文本
    """
    converted: str = moviepilot_rust.zhconv_fast(text, target)
    return converted


def contains_chinese(value: Union[str, list[str]]) -> bool:
    """
    判断文本或文本列表中是否包含中文字符。
    """
    if not value:
        return False
    if isinstance(value, list):
        value = " ".join(value)
    return re.search(r"[\u4e00-\u9fff]", value) is not None


def contains_japanese(value: str) -> bool:
    """
    判断文本中是否包含平假名或片假名。
    """
    return re.search(r"[\u3040-\u309F\u30A0-\u30FF]", value) is not None


def contains_korean(value: str) -> bool:
    """
    判断文本中是否包含韩文字符。
    """
    return re.search(r"[\uAC00-\uD7FF]", value) is not None


def is_all_chinese(value: str) -> bool:
    """
    判断除空格外的全部字符是否都是中文。
    """
    return all(character == " " or "\u4e00" <= character <= "\u9fff" for character in value)


def is_english_word(value: str) -> bool:
    """
    判断文本是否为不含空格的英文字母单词。
    """
    return value.encode().isalpha()


def parse_int(value: str) -> int:
    """
    解析可能带千位分隔符的整数，无法解析时返回零。
    """
    if value:
        value = value.strip()
    if not value:
        return 0
    try:
        return int(value.replace(",", ""))
    except ValueError:
        return 0


def parse_float(value: str) -> float:
    """
    解析可能带千位分隔符的浮点数，无法解析时返回零。
    """
    if value:
        value = value.strip()
    if not value:
        return 0.0
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return 0.0


@overload
def remove_punctuation(value: str, replacement: str = "", allow_space: bool = False) -> str:
    """
    保留单段文本清理后的字符串返回类型。
    """
    ...


@overload
def remove_punctuation(value: list[str], replacement: str = "", allow_space: bool = False) -> list[str]:
    """
    保留文本列表清理后的列表返回类型。
    """
    ...


def remove_punctuation(
    value: Union[list[str], str],
    replacement: str = "",
    allow_space: bool = False,
) -> Union[list[str], str]:
    """
    移除历史匹配规则使用的标点和零宽字符。

    :param value: 待清理文本或文本列表，空值保持原样
    :param replacement: 单段文本中标点的替换内容
    :param allow_space: 单段文本是否保留合并后的空格
    :return: 清理后的同类结构；列表元素沿用默认替换与空格规则
    """
    punctuation = r"[、.。,，·:：;；!！?？'’\"“”()（）\[\]【】「」\-—―\+\|\\_/&#～~]"
    if not value:
        return value
    if isinstance(value, list):
        return [remove_punctuation(item) for item in value]
    normalized = re.sub(
        r"[\u200B-\u200D\uFEFF]",
        "",
        re.sub(punctuation, replacement, value, flags=re.IGNORECASE),
        flags=re.IGNORECASE,
    )
    if not allow_space:
        return re.sub(r"\s+", "", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def normalize_upper(value: Optional[str]) -> str:
    """
    移除历史匹配标点、空白并转换为大写。
    """
    if not value:
        return ""
    return remove_punctuation(value).upper().strip()


def sanitize_filename(value: str) -> Optional[str]:
    """
    移除文件名中不允许使用的字符并替换英文冒号。
    """
    if not value:
        return None
    return re.sub(r"[*?\\/\"<>~|]", "", value, flags=re.IGNORECASE).replace(":", "：")


def random_string(length: int = 16) -> str:
    """
    生成兼容历史字符集的指定长度随机字符串。
    """
    alphabet = "ABCDEFGHIGKLMNOPQRSTUVWXYZabcdefghigklmnopqrstuvwxyz0123456789"
    last_index = len(alphabet) - 1
    return "".join(alphabet[random.randint(0, last_index)] for _index in range(length))


def parse_bool(value: object, default: bool = False) -> bool:
    """
    按历史配置规则把字符串或数值转换为布尔值。

    :param value: 待解析值，数值大于 0 才视为真
    :param default: 仅在输入为空字符串时使用的默认值
    :return: 布尔值，字符串忽略大小写，仅 y、true、1、yes、on 视为真
    """
    if isinstance(value, str) and not value:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    return isinstance(value, str) and value.lower() in {"y", "true", "1", "yes", "on"}


def cookiejar_to_string(cookiejar: Mapping[str, str]) -> str:
    """
    把键值形式的 CookieJar 序列化为 Cookie 请求头文本。
    """
    return "; ".join("=".join(item) for item in cookiejar.items())


class NamedIdEntry(TypedDict, total=False):
    """
    命名条目的原始字段；缺失名称不会匹配，ID 保留原始值。

    :ivar name: 用于匹配的名称；缺失或为 None 时不匹配
    :ivar id: 命中后返回的原始标识，保留输入类型
    """

    name: str | None
    id: object


def extract_named_ids(content: str, entries: List[NamedIdEntry]) -> tuple[list[object], str] | list[object]:
    """
    从空格分隔文本中提取命名条目 ID，并返回剩余内容。

    :param content: 按空白分隔的待匹配文本
    :param entries: 名称与原始标识条目，缺失名称时跳过
    :return: 非空输入返回去重标识列表与剩余文本；空输入直接返回空列表
    """
    if not content:
        return []
    identifiers: list[object] = []
    content_parts = content.split()
    for entry in entries:
        name = entry.get("name")
        if name is not None and name in content_parts and entry.get("id") not in identifiers:
            identifiers.append(entry.get("id"))
            content = content.replace(name, "")
    return identifiers, re.sub(r"\s+", " ", content).strip()


def format_amount(amount: object, currency: str = "$") -> str:
    """
    使用千位分隔符和货币前缀格式化金额。

    :param amount: 支持数字格式化的金额；零值或其他假值直接显示为 0
    :param currency: 非零金额前的货币符号
    :return: 带千位分隔符的金额文本
    """
    if not amount:
        return "0"
    return currency + format(amount, ",")


def count_words(value: str) -> int:
    """
    统计中英文混合文本中的汉字数和英文单词数。
    """
    if not value:
        return 0
    chinese_words = [
        word for word in re.findall(r"[\u4e00-\u9fa5]", value) if word.isalpha()
    ]
    english_words = [word for word in re.findall(r"[a-zA-Z]+", value) if word.isalpha()]
    return len(chinese_words) + len(english_words)


def split_by_bytes(value: str, max_length: int) -> Generator[str, None, None]:
    """
    按 UTF-8 字节上限分段，优先保持换行和英文单词完整。

    :param value: 待分段文本；空输入产生一个空字符串
    :param max_length: 分段目标上限，单位为 UTF-8 字节；单个完整词语可能超过上限
    :yields: 按原顺序输出的文本段，首尾空白会被去除
    """
    if not value:
        yield ""
    lines = re.split("\n", value)
    buffer = ""
    for line in lines:
        if len(line.encode("utf-8")) > max_length:
            separator = ""
            if re.match(r"^[A-Za-z0-9.\s]+", line):
                parts = line.split()
                separator = " "
            else:
                parts = line
            part = ""
            for item in parts:
                if len((part + item).encode("utf-8")) > max_length:
                    yield (buffer + part).strip()
                    buffer = ""
                    part = f"{separator}{item}"
                else:
                    part = f"{part}{separator}{item}"
            if part:
                buffer += part
        elif len((buffer + "\n" + line).encode("utf-8")) > max_length:
            yield buffer.strip()
            buffer = line
        elif buffer:
            buffer = f"{buffer}\n{line}"
        else:
            buffer = line
    if buffer:
        yield buffer.strip()


@overload
def title_case(value: str) -> str:
    """
    字符串输入保留字符串返回类型。
    """
    ...


@overload
def title_case(value: None) -> None:
    """
    空值沿用历史返回，不转换为空字符串。
    """
    ...


def title_case(value: Optional[str]) -> Optional[str]:
    """
    转换为标题大小写，并兼容空值。
    """
    return value.title() if value else value


def escape_markdown(value: str) -> str:
    """
    转义 Markdown 保留字符，并保持历史二次转义语义。
    """
    escaped = re.sub(r"([_*\[\]()~`>#+\-=|.!{}])", r"\\\1", value)
    return re.sub(r"\\\\([_*\[\]()~`>#+\-=|.!{}])", r"\1", escaped)


def is_number(value: str) -> bool:
    """
    判断文本能否转换为整数或浮点数。
    """
    if not value:
        return False
    try:
        float(value)
        return True
    except ValueError:
        return False


def common_prefix(first: str, second: str) -> str:
    """
    返回两个字符串从首字符开始的公共前缀。
    """
    if not first or not second:
        return ""
    prefix = []
    for first_character, second_character in zip(first, second):
        if first_character != second_character:
            break
        prefix.append(first_character)
    return "".join(prefix)


def strip_optional(value: Optional[str]) -> Optional[str]:
    """
    去除可空值两端空白，并保持 None。
    """
    return value.strip() if value is not None else None


def natural_sort_key(value: str) -> List[Union[int, str]]:
    """
    把文本拆成数字和小写文本片段，供自然排序使用。
    """
    if value is None:
        return []
    if not isinstance(value, str):
        value = str(value)
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", value)
    ]
