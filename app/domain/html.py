"""
通知富 HTML 的纯规则校验与纯文本投影。

本模块不执行模板、不导入渠道客户端、不发起网络请求；应用模板渲染和渠道适配器
共用同一份受限标签、属性、链接和结构规则。
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal, NoReturn, Optional
from urllib.parse import urlsplit

TELEGRAM_RICH_HTML_TAGS = frozenset({
    "p", "b", "strong", "i", "em", "u", "s", "del", "code", "br", "hr", "a",
    "table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td",
    "ins", "strike", "mark", "sub", "sup", "h1", "h2", "h3", "h4", "h5", "h6", "footer",
    "pre", "ul", "ol", "li", "input", "blockquote", "aside", "cite", "img", "tg-spoiler", "details", "summary",
})
TELEGRAM_RICH_HTML_BOOLEAN_ATTRIBUTES = frozenset({"bordered", "striped", "compact"})
TELEGRAM_RICH_HTML_SPAN_LIMIT = 100
TELEGRAM_RICH_HTML_BYTE_LIMIT = 32768
TELEGRAM_RICH_HTML_MAX_SOURCE_BYTES = 131072
TELEGRAM_RICH_HTML_BLOCK_LIMIT = 500
TELEGRAM_RICH_HTML_MAX_DEPTH = 64
TELEGRAM_RICH_HTML_MAX_NODES = 5000
# 官方单条协议预算；源解析深度另由 MAX_DEPTH 限制。
TELEGRAM_RICH_HTML_PROTOCOL_DEPTH = 16
TELEGRAM_RICH_HTML_MEDIA_LIMIT = 50
TELEGRAM_RICH_HTML_COLUMN_LIMIT = 20
# 编号与语言长度是宿主安全限制，并非 Telegram 声明的数值范围。
TELEGRAM_RICH_HTML_INTEGER_MIN = -(2 ** 31)
TELEGRAM_RICH_HTML_INTEGER_MAX = 2 ** 31 - 1
_INLINE_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "s", "del", "ins", "strike", "mark", "sub", "sup", "tg-spoiler", "code", "a", "br",
})
_VOID_TAGS = frozenset({"br", "hr", "img", "input"})
_TABLE_SECTIONS = frozenset({"thead", "tbody", "tfoot"})
_TEXT_BLOCKS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "footer", "aside", "summary", "cite"})
_BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "footer", "pre", "ul", "ol", "li", "blockquote", "aside",
    "details", "table", "tr", "hr", "img",
})
_ATOMIC_TAGS = frozenset({"pre", "blockquote", "aside", "details", "li", "tr", "caption"})
_NAMED_ENTITIES = frozenset({
    "lt", "gt", "amp", "quot", "apos", "nbsp", "hellip", "mdash", "ndash", "lsquo", "rsquo", "ldquo", "rdquo",
})
_ENTITY_PATTERN = r"&(?!#(?:[0-9]+|[xX][0-9a-fA-F]+);|(?:" + "|".join(sorted(_NAMED_ENTITIES)) + r");)"


@dataclass(frozen=True, slots=True)
class TelegramRichHtmlToken:
    """
    含区块和媒体成本的规范 HTML 事件，供分段复用领域解析结果。

    :param kind: 区分起止标签、空元素、正文、实体和分段时合并的语义容器
    :param text: 已规范化的事件源码
    :param blocks: 此事件新增的区块数
    :param media: 此事件新增的媒体数
    :param tag: 标签名，文本和实体为空字符串
    :param attributes: 保留顺序的规范起始标签属性，布尔属性的值为空
    """

    kind: Literal["open", "close", "void", "text", "entity", "atomic"]
    text: str
    blocks: int
    media: int
    tag: str = ""
    attributes: tuple[tuple[str, Optional[str]], ...] = ()


def telegram_rich_html_start_tag(tag: str, attributes: dict[str, Optional[str]]) -> str:
    """
    序列化已通过白名单校验的标签属性，分段补写的列表编号使用相同规则。

    :param tag: 标签名称
    :param attributes: 有序、未转义的规范属性，布尔属性的值为空
    :return: 规范 HTML 起始标签
    """
    values = [f" {name}" if value is None else f' {name}="{html_lib.escape(value, quote=True)}"'
              for name, value in attributes.items()]
    return f"<{tag}{''.join(values)}>"


class TelegramRichHtmlError(ValueError):
    """
    Telegram Rich HTML 不符合模板合同或协议预算时抛出的字段错误。

    :ivar line: 能从 HTML 解析器确定的源码行号
    :ivar column: 能从 HTML 解析器确定的源码列号
    """

    def __init__(self, message: str, line: int | None = None, column: int | None = None) -> None:
        """
        保存不包含用户模板正文的错误信息。

        :param message: 可展示的安全错误说明
        :param line: 可选的 1-based HTML 行号
        :param column: 可选的 1-based HTML 列号
        """
        self.line = line
        self.column = column
        super().__init__(message)


class TelegramRichHtmlIncompleteError(TelegramRichHtmlError):
    """
    已读部分合法，但输入结束时仍有未闭合的标签。模板片段可与后续内容合并再校验。
    """


class _TelegramHtmlParser(HTMLParser):
    """
    按固定白名单解析并重新序列化 Telegram Rich HTML。
    """

    def __init__(
        self, *, block_limit: Optional[int] = None, media_limit: Optional[int] = None,
        check_structure: bool = True, collect_tokens: bool = False,
    ) -> None:
        """
        初始化保留实体边界的解析状态。

        :param block_limit: 含嵌套块和隐式段落的单条区块限制；整体源文不限制
        :param media_limit: 单条媒体数量；整体源文由分段器规划
        :param check_structure: 是否校验完整结构；模板静态扫描仅检查词法白名单
        :param collect_tokens: 是否保存可用于分段的事件与预算增量
        """
        super().__init__(convert_charrefs=False)
        self._block_limit = block_limit
        self._media_limit = media_limit
        self._check_structure = check_structure
        self.parts: list[str] = []
        self.has_content = False
        self.stack: list[str] = []
        self._blocks = 0
        self._nodes = 0
        self._bytes = 0
        self._media = 0
        self._frames: list[dict[str, int]] = []
        self._list_continuations: dict[int, list[tuple[int, int]]] = {}
        self._flow = [False]
        self._table_columns: list[list[int]] = []
        self.tokens: Optional[list[TelegramRichHtmlToken]] = [] if collect_tokens else None
        self._reported_cost = (0, 0)

    def _append(
        self, value: str, kind: Literal["open", "close", "void", "text", "entity"],
        tag: str = "", attributes: Optional[dict[str, Optional[str]]] = None,
    ) -> None:
        """
        保存规范源码并累计 UTF-8 体积，供不可拆容器检查。

        :param value: 已规范化的事件源码
        :param kind: 此事件的类型
        :param tag: 标签事件的名称
        :param attributes: 可选的规范标签属性
        """
        self.parts.append(value)
        self._bytes += len(value.encode("utf-8"))
        if self.tokens is not None:
            self.tokens.append(TelegramRichHtmlToken(
                kind, value, self._blocks - self._reported_cost[0], self._media - self._reported_cost[1],
                tag, tuple(attributes.items()) if attributes else (),
            ))
            self._reported_cost = self._blocks, self._media

    @property
    def budget(self) -> tuple[int, int]:
        """
        返回当前累计区块和媒体成本，供纯计量入口读取。
        """
        return self._blocks, self._media

    def _fail(self, message: str) -> NoReturn:
        """
        抛出带解析位置的协议错误。

        :param message: 不包含用户模板值的错误原因
        :raises TelegramRichHtmlError: 当前输入违反白名单合同
        """
        raise TelegramRichHtmlError(message, self.getpos()[0], self.getpos()[1] + 1)

    def _visit(self) -> None:
        """
        在每个解析事件上执行节点数和深度预算。

        :raises TelegramRichHtmlError: 节点或嵌套超过上限
        """
        self._nodes += 1
        if self._nodes > TELEGRAM_RICH_HTML_MAX_NODES:
            self._fail("HTML 节点数超过限制")
        if len(self.stack) > TELEGRAM_RICH_HTML_MAX_DEPTH:
            self._fail("HTML 嵌套深度超过限制")

    def _block(self) -> None:
        """
        计量区块、列表项、表格行及隐式段落。

        :raises TelegramRichHtmlError: 单条区块超过上限
        """
        self._blocks += 1
        if self._block_limit is not None and self._blocks > self._block_limit:
            self._fail("HTML 区块超过限制（包含嵌套块和列表项）")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        校验并规范化起始标签。

        :param tag: HTML 标签名
        :param attrs: 解析器提取的属性
        """
        self._visit()
        tag = tag.lower()
        if tag not in TELEGRAM_RICH_HTML_TAGS:
            self._fail(f"HTML 标签不受支持：{tag}")
        self._check_parent(tag)
        values = self._attributes(tag, attrs)
        opening = telegram_rich_html_start_tag(tag, values)
        self.has_content = self.has_content or tag in {"img", "hr", "input"}
        frame = {"bytes": self._bytes, "blocks": self._blocks, "media": self._media,
                 "content": 0, "summary": 0, "cite": 0, "input": 0, "columns": 0, "code": 0}
        if tag == "ol":
            start_value = values.get("start")
            frame["step"] = -1 if "reversed" in values else 1
            frame["number"] = int(start_value or 1)
            frame["start_width"] = len(start_value) if start_value is not None else 0
            frame["items"] = frame["required_bytes"] = 0
            frame["default_reversed"] = int("reversed" in values and "start" not in values)
            frame["implicit_number"] = frame["default_reversed"]
        if tag == "li" and self.stack and self.stack[-1] == "ol":
            listing = self._frames[-1]
            frame["continuation"] = listing["number"]
            frame["implicit_continuation"] = listing["implicit_number"]
            if "value" in values:
                listing["implicit_number"] = 0
            number = int(values.get("value") or listing["number"])
            if not TELEGRAM_RICH_HTML_INTEGER_MIN <= number <= TELEGRAM_RICH_HTML_INTEGER_MAX:
                self._fail("HTML 列表编号超过宿主有符号 32 位整数限制")
            listing["number"] = number + listing["step"]
            listing["items"] += 1
            frame["label"] = number
        if tag == "code" and self.stack and self.stack[-1] == "pre":
            self._frames[-1]["code"] += 1
        frame["opening"] = len(opening.encode("utf-8"))
        if self._frames and tag not in {"summary", "cite"}:
            self._frames[-1]["content"] += 1
        if tag in {"summary", "cite", "input"} and self._frames:
            self._frames[-1][tag] += 1
        if tag in _BLOCK_TAGS:
            self._block()
            self._flow[-1] = False
        elif (not self.stack or self.stack[-1] in {"li", "blockquote", "details"}) and tag in _INLINE_TAGS and not self._flow[-1]:
            self._block()
            self._flow[-1] = True
        if tag == "img":
            self._media += 1
            if self._media_limit is not None and self._media > self._media_limit:
                self._fail("HTML 媒体附件超过 50 个限制")
        self._check_columns(tag, values)
        self._append(opening, "void" if tag in _VOID_TAGS else "open", tag, values)
        if tag in _VOID_TAGS:
            return
        self.stack.append(tag)
        self._frames.append(frame)
        self._flow.append(False)
        depth_limit = TELEGRAM_RICH_HTML_PROTOCOL_DEPTH if self._check_structure else TELEGRAM_RICH_HTML_MAX_DEPTH
        if len(self.stack) > depth_limit:
            self._fail(f"HTML 嵌套深度超过 {depth_limit} 层限制")

    def _check_columns(self, tag: str, values: dict[str, Optional[str]]) -> None:
        """
        计算 rowspan 占用后的实际列宽，禁止跨行累积绕过二十列预算。
        """
        if not self._check_structure:
            return
        if tag == "table":
            self._table_columns.append([0] * TELEGRAM_RICH_HTML_COLUMN_LIMIT)
        elif tag == "tr":
            self._table_columns[-1] = [max(0, item - 1) for item in self._table_columns[-1]]
        elif tag in {"th", "td"}:
            rowspan = int(values.get("rowspan") or 1)
            if rowspan > 1:
                self._frames[self.stack.index("table")]["rowspan"] = 1
            columns = self._table_columns[-1]
            start = self._frames[-1]["columns"]
            while start < len(columns) and columns[start]:
                start += 1
            end = start + int(values.get("colspan") or 1)
            if end > len(columns) or any(columns[start:end]):
                self._fail("HTML 表格超过 20 列限制或跨行单元格重叠")
            columns[start:end] = [rowspan] * (end - start)
            self._frames[-1]["columns"] = end

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        处理允许的 void 元素，复用普通起始标签的全部校验。

        :param tag: HTML 标签名
        :param attrs: 解析器提取的属性
        """
        if tag.lower() not in _VOID_TAGS:
            self._fail("仅 br、hr、img 和 input 可自闭合")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        """
        校验闭合标签与栈顶一致。

        :param tag: HTML 标签名
        """
        self._visit()
        tag = tag.lower()
        if not self._check_structure:
            if tag not in TELEGRAM_RICH_HTML_TAGS:
                self._fail(f"HTML 标签不受支持：{tag}")
            self._append(f"</{tag}>", "close", tag)
            if self.stack:
                self.stack.pop()
                self._frames.pop()
                self._flow.pop()
            return
        if not self.stack or self.stack[-1] != tag:
            self._fail(f"HTML 标签嵌套不完整：{tag}")
        self._append(f"</{tag}>", "close", tag)
        frame = self._frames.pop()
        self.stack.pop()
        self._flow.pop()
        if tag == "table":
            self._table_columns.pop()
        self._check_list_continuation(tag, frame)
        if tag == "details" and frame["summary"] != 1:
            self._fail("HTML details 必须包含一个首位 summary")
        if tag in _ATOMIC_TAGS or tag == "table" and frame.get("rowspan"):
            self._check_atomic(tag, frame)

    def _check_list_continuation(self, tag: str, frame: dict[str, int]) -> None:
        """
        在共同校验阶段计入列表后段 start，避免渲染成功后编码才发现单项超限。

        缺省倒序列表先记录尚未被 value 重置的编号偏移，闭合时按总项数还原真实续段编号。
        """
        if tag == "li" and self.stack and self.stack[-1] == "ol":
            listing = self._frames[-1]
            required = self._bytes - frame["bytes"] + listing["opening"] + len("</ol>")
            if frame["implicit_continuation"]:
                self._list_continuations.setdefault(listing["bytes"], []).append(
                    (required + len(' start=""'), frame["continuation"]),
                )
            elif listing["items"] > 1:
                width = len(str(frame["continuation"]))
                extra = width - listing["start_width"] if listing["start_width"] else width + len(' start=""')
                listing["required_bytes"] = max(listing["required_bytes"], required + extra)
        if tag == "ol" and frame["default_reversed"]:
            for required, offset in self._list_continuations.pop(frame["bytes"], []):
                required += len(str(offset + frame["items"] - 1))
                frame["required_bytes"] = max(frame["required_bytes"], required)
        if (tag == "ol" and self._bytes - frame["bytes"] > TELEGRAM_RICH_HTML_BYTE_LIMIT
                and frame["required_bytes"] > TELEGRAM_RICH_HTML_BYTE_LIMIT):
            self._fail("HTML 列表项连同后段编号超过限制，无法安全分段")

    def _check_atomic(self, tag: str, frame: dict[str, int]) -> None:
        """
        拒绝无法保持编号、代码、引用或折叠语义的超限容器。
        """
        context_bytes = 0
        for context_tag, context_frame in zip(self.stack, self._frames):
            opening = context_frame["opening"]
            if tag == "li" and context_tag == "ol" and context_frame is self._frames[-1]:
                listing_items = context_frame["items"]
                continuation = frame.get("continuation")
                if continuation is not None and listing_items > 1 and not frame["implicit_continuation"]:
                    width = len(str(continuation))
                    if context_frame["start_width"]:
                        opening += width - context_frame["start_width"]
                    else:
                        opening += len(' start=""') + width
            context_bytes += opening + len(f"</{context_tag}>")
        context_blocks = sum(tag in _BLOCK_TAGS for tag in self.stack)
        if (self._bytes - frame["bytes"] + context_bytes > TELEGRAM_RICH_HTML_BYTE_LIMIT
                or self._blocks - frame["blocks"] + context_blocks > TELEGRAM_RICH_HTML_BLOCK_LIMIT
                or self._media - frame["media"] > TELEGRAM_RICH_HTML_MEDIA_LIMIT):
            self._fail("HTML 语义容器超过单条预算，无法安全分段")

    def handle_data(self, data: str) -> None:
        """
        转义纯文本并拒绝表格结构节点中的非空白游离文本。

        :param data: 当前普通文本
        """
        self._visit()
        if re.search(_ENTITY_PATTERN, data):
            self._fail("HTML 文本包含无效实体或未转义的与号")
        self._check_structure_text(data)
        self._append(html_lib.escape(data, quote=False), "text")

    def _check_structure_text(self, data: str) -> None:
        """
        表格结构内仅接受空白，包括实体解码后的文本。

        :param data: 已解码的文本值
        :raises TelegramRichHtmlError: 非单元格节点出现非空白文字
        """
        if data.strip():
            self.has_content = True
        if not self._check_structure:
            return
        if data.strip():
            parent = self.stack[-1] if self.stack else None
            if parent in {"ul", "ol"}:
                self._fail("HTML 列表只能直接包含 li 和空白")
            if self._frames:
                frame = self._frames[-1]
                if parent == "pre" and frame["code"]:
                    self._fail("HTML pre 的 code 之后不得再包含正文")
                if frame["cite"]:
                    self._fail("HTML cite 必须位于引用末尾")
                if parent == "details" and not frame["summary"]:
                    self._fail("HTML details 必须以 summary 开始")
                frame["content"] += 1
            if parent in {None, "li", "blockquote", "details"} and not self._flow[-1]:
                self._block()
                self._flow[-1] = True
        in_table_structure = any(tag in self.stack for tag in {"table", "thead", "tbody", "tfoot", "tr"})
        in_cell_content = any(tag in self.stack for tag in {"caption", "th", "td"})
        if data.strip() and in_table_structure and not in_cell_content:
            self._fail("HTML 表格结构节点不允许直接包含文本")

    def handle_entityref(self, name: str) -> None:
        """
        保留 Telegram 支持的命名实体。

        :param name: 实体名称，不含分号
        """
        self._visit()
        if name not in _NAMED_ENTITIES:
            self._fail(f"HTML 实体不受支持：&{name};")
        self._check_structure_text(html_lib.unescape(f"&{name};"))
        self._append(f"&{name};", "entity")

    def handle_charref(self, name: str) -> None:
        """
        校验并保留合法 Unicode 数字实体。

        :param name: 十进制或十六进制实体值
        """
        self._visit()
        try:
            value = int(name[1:], 16) if name.lower().startswith("x") else int(name, 10)
        except ValueError:
            self._fail("HTML 数字实体无效")
        if value < 0 or value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            self._fail("HTML 数字实体超出范围")
        self._check_structure_text(chr(value))
        self._append(f"&#{name};", "entity")

    def handle_comment(self, data: str) -> None:
        """
        拒绝注释以免携带隐藏内容。
        """
        self._visit()
        self._fail("HTML 不允许注释")

    def handle_pi(self, data: str) -> None:
        """
        拒绝解析指令，避免解析器静默丢弃输入。

        :param data: 解析指令内容
        """
        self._fail("HTML 不允许解析指令")

    def handle_decl(self, decl: str) -> None:
        """
        拒绝 HTML 文档声明。
        """
        self._visit()
        self._fail("HTML 不允许文档声明")

    def unknown_decl(self, data: str) -> None:
        """
        拒绝未知 HTML 声明。
        """
        self._visit()
        self._fail("HTML 声明不受支持")

    def _attributes(self, tag: str, attrs: list[tuple[str, str | None]]) -> dict[str, Optional[str]]:
        """
        只输出当前标签明示支持的属性。

        :param tag: 当前标签名
        :param attrs: 解析器提取的属性
        :return: 规范属性序列
        :raises TelegramRichHtmlError: 出现未允许、重复或无效属性
        """
        values: dict[str, str | None] = {}
        for name, value in attrs:
            name = name.lower()
            if name in values:
                self._fail(f"HTML 属性重复：{name}")
            values[name] = value
        allowed = {
            "a": {"href"},
            "table": TELEGRAM_RICH_HTML_BOOLEAN_ATTRIBUTES,
            "th": {"colspan", "rowspan"},
            "td": {"colspan", "rowspan"},
            "code": {"class"} if not self._check_structure or self.stack[-1:] == ["pre"] else set(),
            "ol": {"start", "type", "reversed"},
            "li": {"value", "type"} if not self._check_structure or self.stack[-1:] == ["ol"] else set(),
            "input": {"type", "checked"},
            "blockquote": {"expandable"},
            "details": {"open"},
            "img": {"src"},
        }.get(tag, set())
        unknown = set(values) - set(allowed)
        if unknown:
            self._fail(f"HTML 属性不受支持：{sorted(unknown)[0]}")
        if tag in {"a", "img"}:
            name = "href" if tag == "a" else "src"
            url = values.get(name)
            if url is None or not _safe_http_url(url):
                self._fail(f"HTML {name} 仅允许有效 http 或 https URL")
            return {name: url}
        if tag in {"ol", "li"} and "type" in values and values["type"] not in {"1", "a", "A", "i", "I"}:
            self._fail("HTML 列表 type 仅支持 1、a、A、i、I")
        if tag == "input" and values.get("type") != "checkbox":
            self._fail("HTML input 仅支持 type=checkbox")
        if tag == "code" and "class" in values:
            language = values["class"] or ""
            if not re.fullmatch(r"language-[A-Za-z0-9_+-]{1,64}", language):
                self._fail("HTML code 仅支持 language-语言标识")
        if tag in {"table", "code", "ol", "li", "input", "blockquote", "details"}:
            return self._special_attributes(values)
        return {name: str(self._span(name, values[name])) for name in ("colspan", "rowspan") if name in values}

    def _span(self, name: str, value: Optional[str]) -> int:
        """
        逐位读取有界跨度，保留前导零与十进制数字，不构造大整数。

        :param name: 用于字段诊断的 colspan 或 rowspan 属性
        :param value: HTML 解析器提供的属性值
        :return: 一至一百之间的单元格跨度
        :raises TelegramRichHtmlError: 数字格式或范围无效
        """
        if value is None or not value.isdecimal():
            self._fail(f"HTML {name} 必须在 1 到 {TELEGRAM_RICH_HTML_SPAN_LIMIT} 之间")
        number = 0
        for digit in value:
            number = number * 10 + int(digit)
            if number > TELEGRAM_RICH_HTML_SPAN_LIMIT:
                self._fail(f"HTML {name} 必须在 1 到 {TELEGRAM_RICH_HTML_SPAN_LIMIT} 之间")
        if number < 1:
            self._fail(f"HTML {name} 必须在 1 到 {TELEGRAM_RICH_HTML_SPAN_LIMIT} 之间")
        return number

    def _special_attributes(self, values: dict[str, Optional[str]]) -> dict[str, Optional[str]]:
        """
        规范布尔标记、语言和列表编号，不开放任意样式或表单属性。

        :param values: 标签白名单内的原始属性值
        :return: 同顺序的规范属性和布尔标记
        """
        result: dict[str, Optional[str]] = {}
        for name, value in values.items():
            if name in TELEGRAM_RICH_HTML_BOOLEAN_ATTRIBUTES | {"checked", "expandable", "open", "reversed"}:
                if value not in {None, "", name}:
                    self._fail(f"HTML 属性必须为布尔标记：{name}")
                result[name] = None
                continue
            if name in {"start", "value"}:
                if (value is None or not re.fullmatch(r"[+-]?[0-9]{1,10}", value)
                        or not TELEGRAM_RICH_HTML_INTEGER_MIN <= int(value) <= TELEGRAM_RICH_HTML_INTEGER_MAX):
                    self._fail(f"HTML {name} 必须在宿主有符号 32 位整数范围内")
                value = str(int(value))
            result[name] = value
        return result

    def _check_parent(self, tag: str) -> None:
        """
        校验表格的直接父子结构及允许的内联嵌套。

        :param tag: 即将打开的标签名
        :raises TelegramRichHtmlError: 标签位置或嵌套非法
        """
        if not self._check_structure:
            return
        parent = self.stack[-1] if self.stack else None
        self._check_table_parent(tag, parent)
        self._check_inline_parent(tag, parent)
        self._check_semantic_parent(tag, parent)

    def _check_semantic_parent(self, tag: str, parent: Optional[str]) -> None:
        """
        校验列表、引用、代码和折叠的必要父子关系及唯一顺序。
        """
        frame = self._frames[-1] if self._frames else {}
        if parent in {"ul", "ol"} and tag != "li":
            self._fail("HTML 列表只能直接包含 li")
        if tag == "li" and parent not in {"ul", "ol"}:
            self._fail("HTML li 必须直接位于 ul 或 ol 中")
        if tag == "input" and (parent != "li" or frame.get("content") or frame.get("input")):
            self._fail("HTML checkbox 必须是 li 首个有效子项且至多一个")
        if tag == "summary" and (parent != "details" or frame.get("content") or frame.get("summary")):
            self._fail("HTML summary 必须是 details 唯一的首位子项")
        if parent == "details" and tag != "summary" and not frame.get("summary"):
            self._fail("HTML details 必须以 summary 开始")
        if tag == "cite" and (parent not in {"blockquote", "aside"} or frame.get("cite")):
            self._fail("HTML cite 必须直接位于引用末尾且至多一个")
        if frame.get("cite"):
            self._fail("HTML cite 必须位于引用末尾")
        if parent == "pre" and (tag != "code" or frame.get("content")):
            self._fail("HTML pre 仅支持纯文本或单个直接子 code")
        if tag == "img" and parent not in {None, "li", "blockquote", "details"}:
            self._fail("HTML img 必须是根部或 li、blockquote、details 正文中的独立媒体块")

    def _check_table_parent(self, tag: str, parent: str | None) -> None:
        """
        校验表格容器、区段、行和单元格的父子关系。

        :param tag: 即将打开的标签名
        :param parent: 当前栈顶标签
        :raises TelegramRichHtmlError: 表格结构非法
        """
        if tag == "table" and parent not in {None, "li", "blockquote", "details"}:
            self._fail("HTML 表格必须是独立块，不能嵌套在当前标签中")
        if parent == "table" and tag not in ({"tr"} | _TABLE_SECTIONS | {"caption"}):
            self._fail("HTML table 只能包含行、表格区段或 caption")
        if tag in _TABLE_SECTIONS and parent != "table":
            self._fail("HTML 表格区段必须直接位于 table 中")
        if parent in _TABLE_SECTIONS and tag != "tr":
            self._fail("HTML 表格区段只能包含 tr")
        if tag == "tr" and parent not in ({"table"} | _TABLE_SECTIONS):
            self._fail("HTML 行必须位于 table 或表格区段中")
        if parent == "tr" and tag not in {"th", "td"}:
            self._fail("HTML tr 只能包含 th 或 td")
        if tag in {"th", "td"} and parent != "tr":
            self._fail("HTML 单元格必须位于 tr 中")
        if tag == "caption" and parent != "table":
            self._fail("HTML caption 必须位于 table 中")

    def _check_inline_parent(self, tag: str, parent: str | None) -> None:
        """
        校验段落、单元格和内联标签的嵌套关系。

        :param tag: 即将打开的标签名
        :param parent: 当前栈顶标签
        :raises TelegramRichHtmlError: 内联结构非法
        """
        if parent in _TEXT_BLOCKS | {"caption", "th", "td"} and tag not in _INLINE_TAGS | {"cite"}:
            self._fail(f"HTML 标签 {parent} 只允许内联内容")
        if parent in {"br", "hr", "code"}:
            self._fail(f"HTML 标签不能嵌套在 {parent} 中")
        if parent in _INLINE_TAGS and tag not in _INLINE_TAGS:
            self._fail(f"HTML 块标签不能嵌套在 {parent} 中")
        if tag == "a" and "a" in self.stack:
            self._fail("HTML 链接不能嵌套")


def _safe_http_url(value: str) -> bool:
    """
    判断链接是否为明确且有效的 http 或 https URL。

    :param value: HTML href 属性值
    :return: scheme、hostname 和 port 均符合要求时返回 True
    """
    if (not value or value != value.strip() or "\\" in value or any(character.isspace() for character in value)
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
            or not value.lower().startswith(("http://", "https://"))):
        return False
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in {"http", "https"} and bool(hostname)
        and parsed.username is None and parsed.password is None
        and (port is None or 1 <= port <= 65535)
    )


def validate_telegram_rich_html(
    value: str, *, block_limit: Optional[int] = None, media_limit: Optional[int] = None, check_structure: bool = True,
    allow_empty: bool = False,
) -> str:
    """
    在解析前限制源文，再规范化最终 HTML；整体输入可被安全分成多条。

    单条平台分段上限由 ``TELEGRAM_RICH_HTML_BYTE_LIMIT`` 限制；Jinja 输出总量
    仍受 131072 字节上限、5000 节点和 64 层嵌套约束。

    :param value: 已完成模板渲染的 HTML 正文
    :param block_limit: 含嵌套块和隐式段落的单条区块限制；整体源文不限制
    :param media_limit: 单条媒体数量；整体源文由分段器规划
    :param check_structure: 模板静态分支扫描时可关闭结构校验；发送及预览必须完整校验
    :param allow_empty: 模板渲染允许合法的空标记继承普通图文，返回空串
    :return: 仅含白名单标签、属性和实体的规范 HTML
    :raises TelegramRichHtmlError: 内容为空、过大、结构非法或超出解析预算
    """
    normalized, _parser = _parse_telegram_rich_html(
        value, block_limit=block_limit, media_limit=media_limit, check_structure=check_structure, allow_empty=allow_empty,
    )
    return normalized


def _parse_telegram_rich_html(
    value: str, *, block_limit: Optional[int] = None, media_limit: Optional[int] = None,
    check_structure: bool = True, collect_tokens: bool = False, allow_empty: bool = False,
) -> tuple[str, _TelegramHtmlParser]:
    """
    一次扫描校验边界、生成规范源码并保留当前解析结果。

    :param value: 待校验的 HTML 正文
    :param block_limit: 可选的单条区块预算
    :param media_limit: 可选的单条媒体预算
    :param check_structure: 是否校验完整文档结构
    :param collect_tokens: 是否收集用于分段的事件
    :param allow_empty: 校验模板候选内容时允许返回空串，由调用方采用普通图文
    :return: 规范源码和刚完成的领域解析状态
    :raises TelegramRichHtmlError: 输入不满足白名单或预算
    """
    if not isinstance(value, str) or not value.strip():
        raise TelegramRichHtmlError("HTML 富文本不能为空")
    try:
        source_size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise TelegramRichHtmlError("HTML 含无效 Unicode 字符") from error
    if source_size > TELEGRAM_RICH_HTML_MAX_SOURCE_BYTES:
        raise TelegramRichHtmlError("HTML 源文超过安全输入限制")
    invalid_entity = re.search(_ENTITY_PATTERN, value)
    if invalid_entity:
        prefix = value[:invalid_entity.start()]
        raise TelegramRichHtmlError("HTML 包含无效实体", prefix.count("\n") + 1, len(prefix.rsplit("\n", 1)[-1]) + 1)
    parser = _TelegramHtmlParser(
        block_limit=block_limit, media_limit=media_limit, check_structure=check_structure, collect_tokens=collect_tokens,
    )
    parser.feed(value)
    parser.close()
    if check_structure and parser.stack:
        line, column = parser.getpos()
        raise TelegramRichHtmlIncompleteError(f"HTML 标签未闭合：{parser.stack[-1]}", line, column + 1)
    result = "".join(parser.parts)
    if not parser.has_content:
        if allow_empty:
            return "", parser
        raise TelegramRichHtmlError("HTML 富文本没有可发送内容")
    if len(result.encode("utf-8")) > TELEGRAM_RICH_HTML_MAX_SOURCE_BYTES:
        raise TelegramRichHtmlError("HTML 编码结果超过安全输入限制")
    return result, parser


def telegram_rich_html_budget(value: str) -> tuple[int, int]:
    """
    统计规范 HTML 的全部区块和媒体，供平台适配器统一规划分段。

    :param value: 已经完整校验的 HTML
    :return: 含嵌套及隐式段落的区块数、媒体附件数
    """
    parser = _TelegramHtmlParser()
    parser.feed(value)
    parser.close()
    return parser.budget


def tokenize_telegram_rich_html(value: str) -> list[TelegramRichHtmlToken]:
    """
    在完整校验时直接产出规范事件及成本，供渠道分段使用。

    :param value: 完整 HTML 源码
    :return: 从同一次扫描取得的标签、正文与预算增量
    :raises TelegramRichHtmlError: 输入不满足白名单或预算
    """
    _normalized, parser = _parse_telegram_rich_html(value, collect_tokens=True)
    assert parser.tokens is not None
    return parser.tokens


class _PlainTextParser(HTMLParser):
    """
    从已验证 HTML 提取不含标签源码的可读纯文本。
    """

    def __init__(self) -> None:
        """
        建立文本投影解析器，列表计数只在当前解析内保存。
        """
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.lists: list[tuple[str, dict[str, Optional[str]], list[tuple[int, dict[str, Optional[str]]]]]] = []
        self.anchors: list[tuple[int, str]] = []
        self.quote_depth = 0

    def handle_data(self, data: str) -> None:
        """
        追加正文文字。

        :param data: 当前文本节点
        """
        for line in data.splitlines(keepends=True):
            if self.quote_depth and line.strip() and (not self.parts or self.parts[-1].endswith("\n")):
                self.parts.append("> " * self.quote_depth)
            self.parts.append(line)

    def handle_entityref(self, name: str) -> None:
        """
        将安全命名实体还原为可读文字。

        :param name: 实体名称
        """
        self.handle_data(html_lib.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        """
        将数字实体还原为可读文字。

        :param name: 十进制或十六进制实体内容
        """
        self.handle_data(html_lib.unescape(f"&#{name};"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        为块节点和单元格创建易读分隔符。

        :param tag: HTML 标签
        :param attrs: HTML 属性
        """
        values = dict(attrs)
        if tag in {"ul", "ol"}:
            self._newline()
            self.lists.append((tag, values, []))
        elif tag == "li":
            self._newline()
            self.lists[-1][2].append((len(self.parts), values))
            self.parts.append("")
        elif tag == "input":
            self.parts.append("[x] " if "checked" in values else "[ ] ")
        elif tag == "img":
            self._newline()
            self.parts.append(f"图片：{values['src']}")
            self._newline()
        elif tag == "a":
            self.anchors.append((len(self.parts), values["href"] or ""))
        elif tag in {"blockquote", "aside"}:
            self._newline()
            self.quote_depth += 1
        elif tag == "cite":
            self._newline()
            self.parts.append("—— ")
        elif tag in _TEXT_BLOCKS | {"pre", "details", "caption", "tr", "hr"}:
            self._newline()
        elif tag in {"th", "td"} and self.parts and not self.parts[-1].endswith(("\n", "\t")):
            self.parts.append("\t")
        elif tag == "br":
            self._newline()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        处理自闭合换行和水平线。

        :param tag: HTML 标签
        :param attrs: HTML 属性
        """
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        """
        在块节点结束处补充换行。

        :param tag: HTML 标签
        """
        if tag == "a":
            start, href = self.anchors.pop()
            label = "".join(self.parts[start:]).strip()
            if label != href:
                self.parts.append(f" ({href})")
        elif tag in {"ul", "ol"}:
            list_tag, attrs, items = self.lists.pop()
            step = -1 if "reversed" in attrs else 1
            number = int(attrs.get("start") or (len(items) if step < 0 else 1))
            for index, values in items:
                number = int(values.get("value") or number)
                label = _list_label(number, values.get("type") or attrs.get("type") or "1")
                self.parts[index] = "  " * len(self.lists) + (f"{label}. " if list_tag == "ol" else "• ")
                number += step
            self._newline()
        elif tag in {"blockquote", "aside"}:
            self.quote_depth -= 1
            self._newline()
        elif tag in _TEXT_BLOCKS | {"pre", "details", "li", "caption", "tr", "hr", "table"}:
            self._newline()

    def _newline(self) -> None:
        """
        避免连续生成无意义的空行。
        """
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")


def _list_label(number: int, style: str) -> str:
    """
    为纯文本保留列表数字、字母和常用罗马编号，非正数保持十进制可读值。
    """
    if style in {"a", "A"} and number > 0:
        result = ""
        while number:
            number, digit = divmod(number - 1, 26)
            result = chr(ord("a") + digit) + result
        return result.upper() if style == "A" else result
    if style in {"i", "I"} and 0 < number < 4000:
        result = ""
        for value, symbol in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"),
                              (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
            count, number = divmod(number, value)
            result += symbol * count
        return result.upper() if style == "I" else result
    return str(number)


def telegram_rich_html_plain_text(value: str) -> str:
    """
    把受限 Telegram Rich HTML 转为可读的纯文本回退。

    :param value: 已验证或待验证的 HTML 正文
    :return: 不包含标签源码的有限长度纯文本
    :raises TelegramRichHtmlError: HTML 校验失败
    """
    _normalized, text = telegram_rich_html_with_plain_text(value)
    return text


def telegram_rich_html_with_plain_text(value: str) -> tuple[str, str]:
    """
    校验一次并返回规范富文和同一正文的纯文本回退。

    :param value: 待校验的 HTML 正文
    :return: 规范 HTML 和不含标签源码的可读文字
    :raises TelegramRichHtmlError: HTML 校验失败
    """
    normalized = validate_telegram_rich_html(value)
    parser = _PlainTextParser()
    parser.feed(normalized)
    parser.close()
    return normalized, "".join(parser.parts).strip("\n")
