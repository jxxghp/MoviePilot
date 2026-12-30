"""
Telegram 正式通知与管理预览共用的无发送正文转换。

业务 Markdown 使用 ``telegramify_markdown`` 编码；结构化内容与自定义 HTML 按 Telegram
白名单校验后直接分段。正文、格式和纯文本回退由同一次选择确定。
"""

import html as html_lib
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import quote

from telegramify_markdown import richify, split_rich

from app.adapters.external.html import split_telegram_rich_html
from app.domain.html import (
    TelegramRichHtmlError,
    telegram_rich_html_plain_text,
    telegram_rich_html_with_plain_text,
    validate_telegram_rich_html,
)
from app.foundation.url import is_safe_http_url
from app.runtime.log import logger
from app.schemas.message import Message, NotificationContent
from app.schemas.types import NotificationChannel

# Telegram Bot API parse_mode="HTML" 原生支持的行内标签与命名实体
_BOT_API_INLINE_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "tg-spoiler",
})
_BOT_API_NAMED_ENTITIES = frozenset({"lt", "gt", "amp", "quot"})
_BOT_API_BOLD_BLOCKS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "caption", "summary"})
_BOT_API_ITALIC_BLOCKS = frozenset({"footer", "cite"})
_BOT_API_VOID_TAGS = frozenset({"br", "hr", "img", "input"})
_BOT_API_BLOCK_CONTAINERS = frozenset({"p", "aside", "details", "table"})
_BOT_API_OPEN_BLOCK_MARKERS = frozenset({"<blockquote>", "<blockquote expandable>", "<pre>"})


def _append_detail_link(source: str, link: Optional[str]) -> str:
    """
    在 HTML 正文末尾附加系统详情入口，只接受安全 http(s) 地址，站内路由和其他协议不附加。
    """
    if link:
        quoted = quote(link, safe=":/?#&=%")
        if is_safe_http_url(quoted):
            return f'{source}\n\n<a href="{html_lib.escape(quoted, quote=True)}">查看详情</a>'
    return source


def _structured_rich_source(message: Message, body: str) -> tuple[Optional[str], str]:
    """
    为宿主生成的结构化 HTML 加上封面和详情入口，超出协议限制时放弃富文本，由普通标题和正文发送。
    """
    if message.image and not message.native_image and is_safe_http_url(message.image):
        body = f'<img src="{html_lib.escape(message.image, quote=True)}">{body}'
    body = _append_detail_link(body, message.link)
    try:
        split_telegram_rich_html(body)
    except TelegramRichHtmlError as error:
        logger.warning(f"Telegram 结构化通知超出富文本限制，改用普通正文发送：{error}")
        return None, "markdown"
    return body, "html"


def telegram_notification_rich_source(message: Message) -> tuple[Optional[str], str]:
    """
    选择 Telegram 富文本正文和协议格式，供分段及可选纯文本回退使用。

    结构化内容由宿主生成受限 HTML，显式富文本采用消息声明的格式。富文本模式不再单独发送
    图片，结构化内容的安全 http(s) 封面放在正文开头，由平台服务器按原地址拉取；系统详情入口
    随结构化内容或 HTML 附加，业务已提供的 Markdown 保持原文。

    :param message: 已完成内容处理的消息，不修改身份、正文或投递绑定
    :return: 可选富文本源文及 ``markdown``／``html`` 格式
    """
    structured = message.channel_text(NotificationChannel.Telegram)
    if structured:
        return _structured_rich_source(message, structured)
    source = message.rich_message
    if not source or not source.strip():
        return None, message.rich_message_format
    if message.rich_message_format == "html":
        source = _append_detail_link(source, message.link)
    return source, message.rich_message_format


def telegram_notification_rich_payload(message: Message) -> tuple[Optional[str], str, Optional[str]]:
    """
    为预览返回同次选择的规范富文和可读回退。

    :param message: 已完成文字渲染的通知
    :return: 可选富文本源文、其格式和回退文字
    :raises ValueError: 正文不符合渠道格式合同
    """
    source, rich_message_format = telegram_notification_rich_source(message)
    if source and rich_message_format == "html":
        source, fallback = telegram_rich_html_with_plain_text(source)
        return source, rich_message_format, fallback
    return source, rich_message_format, telegram_rich_message_fallback_text(source, rich_message_format) if source else None


def telegram_rich_message_fallback_text(source: str, rich_message_format: str = "markdown") -> str:
    """
    将富文本源文转换为平台明确拒绝时使用的纯文本。

    :param source: 已选定的 Markdown 或受限 HTML 源文
    :param rich_message_format: 源文格式；缺省沿用业务 Markdown
    :return: HTML 的可读正文或原有 Markdown 回退，不包含 HTML 标签源码
    :raises ValueError: 源文或格式不符合渠道合同
    """
    if rich_message_format == "html":
        return telegram_rich_html_plain_text(source)
    if rich_message_format != "markdown":
        raise ValueError("富文本格式不受支持")
    return source


def telegram_rich_message_chunks(source: str, rich_message_format: str = "markdown") -> list[dict[str, Any]]:
    """
    按源文格式生成 Telegram Rich Message 协议分段。

    :param source: 已选定的完整富文本源文
    :param rich_message_format: 源文格式；缺省沿用业务 Markdown
    :return: Telegram InputRichMessage 分段，不执行平台请求
    :raises ValueError: 源文或格式不符合渠道合同
    """
    if rich_message_format == "html":
        return [{"html": chunk} for chunk in split_telegram_rich_html(source)]
    if rich_message_format != "markdown":
        raise ValueError("富文本格式不受支持")
    return [
        {key: value for key, value in chunk.to_dict().items()
         if key in {"html", "markdown", "is_rtl", "skip_entity_detection"} and value is not None}
        for chunk in split_rich(richify(source, mode="html"))
    ]


def _escape_caption_html(value: Any) -> str:
    """
    把文本转为 Telegram Bot API HTML 文本节点，阻断群体提醒并保留换行。

    :param value: 待转义的原始文本值
    :return: 转义后的 HTML 文本片段
    """
    return html_lib.escape(str(value).replace("@", "@\u200b"), quote=False)


def _render_caption_fields(content: NotificationContent) -> Optional[str]:
    """
    把结构化字段渲染为 Telegram HTML 图注段落。

    :param content: 渠道无关的结构化通知内容
    :return: 逐行拼接的字段段落；无有效字段时返回 None
    """
    lines: list[str] = []
    for field in content.fields:
        if field.label and field.value:
            lines.append(f"<b>{_escape_caption_html(field.label)}</b>：{_escape_caption_html(field.value)}")
        elif field.label:
            lines.append(f"<b>{_escape_caption_html(field.label)}</b>")
        elif field.value:
            lines.append(_escape_caption_html(field.value))
    return "\n".join(lines) if lines else None


def _render_caption_blocks(content: NotificationContent) -> list[str]:
    """
    把结构化段落渲染为 Telegram Bot API 支持的 HTML 段落列表。

    :param content: 渠道无关的结构化通知内容
    :return: 仅含 Bot API 标准 HTML 标签的段落列表
    """
    paragraphs: list[str] = []
    section_items: list[str] = []
    in_section = False

    def flush_items() -> None:
        """
        结算当前分节累积的条目列表。
        """
        if section_items:
            paragraphs.append("\n".join(section_items))
            section_items.clear()

    for block in content.blocks:
        block_title, block_text = block.title, block.text
        if not block_title and not block_text:
            continue
        if block.collapsed and block_text:
            flush_items()
            heading = f"<b>{_escape_caption_html(block_title)}</b>\n" if block_title else ""
            paragraphs.append(f"<blockquote expandable>{heading}{_escape_caption_html(block_text)}</blockquote>")
            continue
        if block_title and not block_text:
            flush_items()
            paragraphs.append(f"<b>{_escape_caption_html(block_title)}</b>")
            in_section = True
            continue
        if block_title and in_section:
            section_items.append(f"• <b>{_escape_caption_html(block_title)}</b>\n{_escape_caption_html(block_text)}")
            continue
        flush_items()
        lines = [f"<b>{_escape_caption_html(block_title)}</b>"] if block_title else []
        if block_text:
            lines.append(_escape_caption_html(block_text))
        paragraphs.append("\n".join(lines))
    flush_items()
    return paragraphs


def _render_structured_caption_html(content: NotificationContent, fallback_title: Optional[str]) -> Optional[str]:
    """
    把结构化通知渲染为 Telegram sendPhoto 支持的 Bot API 标准 HTML 图注。

    :param content: 结构化通知内容
    :param fallback_title: 结构化内容未提供标题时沿用的消息标题
    :return: 仅使用 Bot API 标准 HTML 标签的完整图注；全部字段为空时返回 None
    """
    paragraphs: list[str] = []
    title = content.title or fallback_title
    if title:
        paragraphs.append(f"<b>{_escape_caption_html(title)}</b>")
    if fields_html := _render_caption_fields(content):
        paragraphs.append(fields_html)
    links_html = " · ".join(
        f'<a href="{html_lib.escape(link.url, quote=True)}">{_escape_caption_html(link.label or link.url)}</a>'
        for link in content.links
        if is_safe_http_url(link.url)
    )
    if links_html:
        paragraphs.append(links_html)
    paragraphs.extend(_render_caption_blocks(content))
    safe_footer = str(content.footer).strip() if content.footer is not None else ""
    if safe_footer:
        paragraphs.append(f"<i>{_escape_caption_html(safe_footer)}</i>")
    return "\n\n".join(paragraphs) or None


class _BotApiHtmlConverter(HTMLParser):
    """
    把已校验的 Telegram Rich HTML 转为 Bot API ``parse_mode="HTML"`` 支持的子集。

    仅输出 Bot API 原生接受的标签与四个命名实体，避免 ``sendPhoto`` 因 ``<h3>``、
    ``<p>``、``<table>`` 或嵌套 ``<blockquote>`` 等富文本扩展标签返回 400。
    """

    def __init__(self) -> None:
        """
        初始化转换缓冲区、标签平衡栈及列表和表格状态。
        """
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._emitted: list[Optional[str]] = []
        self._lists: list[list[Any]] = []
        self._row_cells: list[int] = []
        self._quote_depth = 0

    def _ensure_newlines(self, count: int) -> None:
        """
        在块级边界补充最少换行，避免在空缓冲区或引用块开头插入多余空行。
        """
        if not self._parts or self._parts[-1] in _BOT_API_OPEN_BLOCK_MARKERS:
            return
        trailing = 0
        for part in reversed(self._parts):
            if not part:
                continue
            stripped = part.rstrip("\n")
            trailing += len(part) - len(stripped)
            if stripped:
                break
        if trailing < count:
            self._parts.append("\n" * (count - trailing))

    def _trim_trailing_newlines(self) -> None:
        """
        在闭合块级标签前清除末尾多余换行。
        """
        while self._parts and not self._parts[-1].strip("\n"):
            self._parts.pop()
        if self._parts and self._parts[-1].endswith("\n"):
            self._parts[-1] = self._parts[-1].rstrip("\n")

    def _block_gap(self) -> int:
        """
        计算当前块边界需要的换行数量，引用或列表内部采用单换行。
        """
        return 1 if (self._quote_depth or self._lists) else 2

    def _handle_void_tag(self, tag: str, values: dict[str, Optional[str]]) -> None:
        """
        转换空元素；原生图片已通过 sendPhoto 上传，因此忽略内嵌 img。
        """
        if tag == "br":
            self._parts.append("\n")
        elif tag == "hr":
            self._ensure_newlines(1)
            self._parts.append("———\n")
        elif tag == "input":
            self._parts.append("[x] " if "checked" in values else "[ ] ")

    def _open_direct_tag(self, tag: str, values: dict[str, Optional[str]]) -> Optional[str]:
        """
        处理 Bot API 直接支持的标签并返回实际输出的闭合标签名。
        """
        if tag in _BOT_API_INLINE_TAGS:
            self._parts.append(f"<{tag}>")
            return tag
        if tag == "code":
            language = values.get("class")
            self._parts.append(f'<code class="{html_lib.escape(language, quote=True)}">' if language else "<code>")
            return "code"
        if tag == "a":
            href = values.get("href") or ""
            if is_safe_http_url(href):
                self._parts.append(f'<a href="{html_lib.escape(href, quote=True)}">')
                return "a"
            return None
        if tag == "pre":
            self._ensure_newlines(self._block_gap())
            self._parts.append("<pre>")
            return "pre"
        if tag == "blockquote":
            self._ensure_newlines(self._block_gap())
            emitted = "blockquote" if self._quote_depth == 0 else None
            self._quote_depth += 1
            if emitted:
                self._parts.append("<blockquote expandable>" if "expandable" in values else "<blockquote>")
            return emitted
        return ""

    def _open_mapped_tag(self, tag: str, values: dict[str, Optional[str]]) -> Optional[str]:
        """
        处理需要映射为标准标签或文本结构的富文本标签。
        """
        if tag in _BOT_API_BOLD_BLOCKS:
            self._ensure_newlines(self._block_gap())
            self._parts.append("<b>")
            return "b"
        if tag == "mark":
            self._parts.append("<b>")
            return "b"
        if tag in _BOT_API_ITALIC_BLOCKS:
            self._ensure_newlines(self._block_gap())
            self._parts.append("<i>—— " if tag == "cite" else "<i>")
            return "i"
        if tag in {"ul", "ol"}:
            self._ensure_newlines(1 if self._lists else self._block_gap())
            list_kind = "ul" if (tag == "ol" and "reversed" in values and "start" not in values) else tag
            step = -1 if "reversed" in values else 1
            start = int(values.get("start") or 1)
            self._lists.append([list_kind, start, step])
            return None
        if tag == "li":
            self._ensure_newlines(1)
            prefix = "• "
            if self._lists:
                listing = self._lists[-1]
                indent = "  " * (len(self._lists) - 1)
                if listing[0] == "ol":
                    number = int(values.get("value") or listing[1])
                    listing[1] = number + listing[2]
                    prefix = f"{indent}{number}. "
                else:
                    prefix = f"{indent}• "
            self._parts.append(prefix)
            return None
        if tag == "tr":
            self._ensure_newlines(1)
            self._row_cells.append(0)
            return None
        if tag in {"th", "td"}:
            if self._row_cells:
                if self._row_cells[-1] > 0:
                    self._parts.append(" | ")
                self._row_cells[-1] += 1
            return None
        if tag in _BOT_API_BLOCK_CONTAINERS:
            self._ensure_newlines(self._block_gap())
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        """
        处理起始标签并维护与闭合标签一一对应的输出栈。
        """
        tag = tag.lower()
        values = {name.lower(): value for name, value in attrs}
        if tag in _BOT_API_VOID_TAGS:
            self._handle_void_tag(tag, values)
            return
        emitted = self._open_direct_tag(tag, values)
        if emitted == "":
            emitted = self._open_mapped_tag(tag, values)
        self._emitted.append(emitted)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        """
        复用空元素处理逻辑，避免自闭合标签压入输出栈。
        """
        self._handle_void_tag(tag.lower(), {name.lower(): value for name, value in attrs})

    def handle_endtag(self, tag: str) -> None:
        """
        按压栈记录对称闭合标签，并在块级元素结束后补充换行。
        """
        tag = tag.lower()
        if tag in _BOT_API_VOID_TAGS:
            return
        emitted = self._emitted.pop() if self._emitted else None
        if tag == "blockquote":
            self._quote_depth = max(0, self._quote_depth - 1)
            if emitted:
                self._trim_trailing_newlines()
                self._parts.append(f"</{emitted}>")
            self._ensure_newlines(self._block_gap())
            return
        if emitted:
            self._parts.append(f"</{emitted}>")
        if tag in {"ul", "ol"} and self._lists:
            self._lists.pop()
            self._ensure_newlines(self._block_gap())
        elif tag == "tr" and self._row_cells:
            self._row_cells.pop()
            self._ensure_newlines(1)
        elif tag in _BOT_API_BOLD_BLOCKS | _BOT_API_ITALIC_BLOCKS | _BOT_API_BLOCK_CONTAINERS | {"pre"}:
            self._ensure_newlines(self._block_gap())
        elif tag == "li":
            self._ensure_newlines(1)

    def handle_data(self, data: str) -> None:
        """
        转义文本节点内容，避免原始尖括号或与号破坏 Bot API 解析。
        """
        self._parts.append(html_lib.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        """
        保留 Bot API 支持的四个命名实体，其余实体解码后重新转义为普通字符。
        """
        if name in _BOT_API_NAMED_ENTITIES:
            self._parts.append(f"&{name};")
        else:
            self._parts.append(html_lib.escape(html_lib.unescape(f"&{name};"), quote=False))

    def handle_charref(self, name: str) -> None:
        """
        把数字实体解码为可读字符并按 HTML 规则重新转义。
        """
        self._parts.append(html_lib.escape(html_lib.unescape(f"&#{name};"), quote=False))

    def finish(self) -> Optional[str]:
        """
        结束解析并返回清除首尾多余换行后的 Bot API HTML。

        :return: 可直接用于 ``parse_mode="HTML"`` 的正文；无有效内容时返回 None
        """
        self.close()
        result = "".join(self._parts).strip("\n")
        return result if result.strip() else None


class _BotApiPlainTextParser(HTMLParser):
    """
    从 Bot API HTML 分片提取纯文本回退，不因标签预算抛错。
    """

    def __init__(self) -> None:
        """
        初始化纯文本片段与链接跟踪状态。
        """
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._anchors: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        """
        记录链接起始位置以便回退时保留目标地址。
        """
        if tag.lower() == "a":
            href = dict(attrs).get("href") or ""
            self._anchors.append((len(self._parts), href))

    def handle_endtag(self, tag: str) -> None:
        """
        在链接文字与地址不同时补充括号地址。
        """
        if tag.lower() == "a" and self._anchors:
            start, href = self._anchors.pop()
            label = "".join(self._parts[start:]).strip()
            if href and label != href:
                self._parts.append(f" ({href})")

    def handle_data(self, data: str) -> None:
        """
        追加解码后的纯文本。
        """
        self._parts.append(data)

    def finish(self) -> str:
        """
        结束解析并返回去除首尾换行的纯文本。
        """
        self.close()
        return "".join(self._parts).strip("\n")


def _rich_html_to_bot_api_html(source: str) -> Optional[str]:
    """
    校验 Rich HTML 并降级转换为 Bot API ``parse_mode="HTML"`` 安全子集。

    :param source: 完整或受限的 Telegram Rich HTML 源文
    :return: 仅含 Bot API 标准标签的 HTML；校验失败或无内容时返回 None
    """
    try:
        normalized = validate_telegram_rich_html(source, allow_empty=True)
    except TelegramRichHtmlError as error:
        logger.warning(f"Telegram 原图富文本图注校验失败，改用普通图注发送：{error}")
        return None
    if not normalized:
        return None
    converter = _BotApiHtmlConverter()
    converter.feed(normalized)
    return converter.finish()


def telegram_bot_api_html_plain_text(value: str) -> str:
    """
    把 Telegram Bot API HTML 转为纯文本，供平台拒绝图片或格式时降级使用。

    :param value: Telegram Bot API HTML 正文或图注分片
    :return: 不包含 HTML 标签源码的纯文本
    """
    parser = _BotApiPlainTextParser()
    parser.feed(value)
    return parser.finish()


def telegram_native_image_caption_html(message: Message) -> Optional[str]:
    """
    为 Telegram 原图发送生成 Bot API ``parse_mode="HTML"`` 图注。

    仅在消息携带 ``rich_content`` 或 ``rich_message`` 时生效；无富文本时返回 None，
    让原图继续走既有普通图注路径。原图语义忽略默认详情链接 ``message.link``。

    :param message: 已完成内容处理的通知消息，不修改原对象
    :return: 仅含 Bot API 标准标签的 HTML 图注；无富文本或无法安全转换时返回 None
    """
    if message.rich_content is not None:
        return _render_structured_caption_html(message.rich_content, message.title)
    source = message.rich_message
    if not source or not source.strip():
        return None
    if message.rich_message_format == "html":
        return _rich_html_to_bot_api_html(source)
    if message.rich_message_format == "markdown":
        try:
            rich = richify(source, mode="html")
            html_body = rich.to_dict().get("html") if hasattr(rich, "to_dict") else None
        except Exception as error:
            logger.warning(f"Telegram 原图 Markdown 富文本转换失败，改用普通图注发送：{error}")
            return None
        if isinstance(html_body, str) and html_body.strip():
            return _rich_html_to_bot_api_html(html_body)
    return None


def prepare_telegram_notification(message: Message) -> Message:
    """
    为已生成但富文本编码为空的场景通知提供普通文字回退。

    不重新渲染冻结的业务内容；普通消息、附件和可发送富文本保持原样。

    :param message: 已绑定宿主投递身份的通知
    :return: 原消息或保留身份与共享回执的场景提示副本
    """
    if (not message.content_generated or not message.ctype
            or any(str(value or "").strip() for value in (message.title, message.text))
            or message.file_path or message.voice_path or message.native_image):
        return message
    source, rich_message_format = telegram_notification_rich_source(message)
    try:
        if source and telegram_rich_message_chunks(source, rich_message_format):
            return message
    except ValueError as error:
        logger.warning(f"Telegram 场景通知富文本无法编码，改用场景提示：{error}")
    return message.model_copy(update={
        "title": f"{message.ctype.value} 通知", "text": "业务操作已完成",
        "rich_message": None, "rich_message_format": "markdown", "rich_content": None,
    })


class TelegramTemplateFormat:
    """
    为应用层注入正式 Telegram 正文选择和编码，不持有客户端或凭据。
    """

    def rich_payload(self, message: Message) -> tuple[str | None, str, str | None]:
        """
        返回正式发送与预览共用的正文、格式和纯文本回退。

        :param message: 已完成内容处理的消息，身份和投递绑定只读
        :return: 富文本源文、格式和可读回退；无富文本时源文及回退为空
        :raises ValueError: 源文或格式不符合渠道合同
        """
        return telegram_notification_rich_payload(message)

    def encode(self, source: str, rich_message_format: str) -> list[dict[str, Any]]:
        """
        转换并分段为 Telegram 请求所需结构。

        :param source: 已选择的完整富文本源文
        :param rich_message_format: 源文格式，允许 ``markdown`` 或 ``html``
        :return: 有界协议分段，不执行网络请求
        :raises ValueError: 源文或格式不符合渠道合同
        """
        return telegram_rich_message_chunks(source, rich_message_format)
