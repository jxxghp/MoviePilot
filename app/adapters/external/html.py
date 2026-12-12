"""
Telegram Rich HTML 的安全分段器。

HTML 白名单及最终模板校验由 ``app.domain.html`` 统一负责；本模块
仅根据 Telegram 的单分段字节和区块限制拆分，且逐段复验结果。
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from app.domain.html import (
    TELEGRAM_RICH_HTML_BLOCK_LIMIT,
    TELEGRAM_RICH_HTML_BYTE_LIMIT,
    TELEGRAM_RICH_HTML_MEDIA_LIMIT,
    TelegramRichHtmlError,
    TelegramRichHtmlToken,
    telegram_rich_html_budget,
    telegram_rich_html_start_tag,
    tokenize_telegram_rich_html,
    validate_telegram_rich_html,
)


def _split_text(text: str) -> Iterator[str]:
    """
    按 Unicode 字符拆分正文，保留规范化普通文本时产生的实体。

    :param text: 普通文本 token
    :return: 可逐字节预算的字符片段
    """
    if "&" not in text:
        return iter(text)
    return (match[0] for match in re.finditer(r"&(?:lt|gt|amp);|.", text, re.DOTALL))


class _HtmlChunkBuilder:
    """
    使用领域规则预计算的增量成本构造分段，仅在段末重新验证完整源码。
    """

    def __init__(self) -> None:
        """
        初始化只属于本次规划的源码、预算和可重开内联上下文。
        """
        self.chunks: list[str] = []
        self.parts: list[str] = []
        self.stack: list[tuple[str, str]] = []
        self.size = 0
        self.body_tokens = 0
        self.blocks = 0
        self.media = 0

    @staticmethod
    def _closure_bytes(current: list[tuple[str, str]]) -> int:
        """
        计算至多十六层上下文闭合标签的字节数。
        """
        return sum(len(f"</{tag}>".encode("utf-8")) for tag, _raw in current)

    def _flush(self) -> None:
        """
        结束分段，只重开不承载媒体或引用折叠语义的上下文。
        """
        if self.body_tokens == 0:
            return
        closing = "".join(f"</{tag}>" for tag, _raw in reversed(self.stack))
        chunk = "".join(self.parts) + closing
        if len(chunk.encode("utf-8")) > TELEGRAM_RICH_HTML_BYTE_LIMIT:
            raise TelegramRichHtmlError("HTML 分段超过 Telegram 字节限制")
        if chunk.strip() and validate_telegram_rich_html(
            chunk, block_limit=TELEGRAM_RICH_HTML_BLOCK_LIMIT, media_limit=TELEGRAM_RICH_HTML_MEDIA_LIMIT,
            allow_empty=True,
        ):
            self.chunks.append(chunk)
        self.parts = [raw for _tag, raw in self.stack]
        self.size = sum(len(raw.encode("utf-8")) for raw in self.parts)
        self.body_tokens = 0
        self.blocks, self.media = telegram_rich_html_budget("".join(self.parts) + closing)

    def _ensure_room(self, size: int, next_stack: list[tuple[str, str]], blocks: int, media: int, text: str) -> None:
        """
        以预计算成本判断容量，避免每次扫描已加入的前文。

        :param size: 下个片段的 UTF-8 字节数
        :param next_stack: 添加后的可重开上下文
        :param blocks: 此片段新增的全部区块
        :param media: 此片段新增的媒体
        :param text: 即将追加的规范源码，仅在换段后按新上下文重新计量
        :raises TelegramRichHtmlError: 片段连同上下文不能放入单条
        """
        def fits() -> bool:
            """
            按常量时间的计数和有界上下文判断剩余容量。
            """
            return (self.size + size + self._closure_bytes(next_stack) <= TELEGRAM_RICH_HTML_BYTE_LIMIT
                    and self.blocks + blocks <= TELEGRAM_RICH_HTML_BLOCK_LIMIT
                    and self.media + media <= TELEGRAM_RICH_HTML_MEDIA_LIMIT)

        if not fits():
            self._flush()
            # 原事件成本属于完整源文；换段后的首个行内元素可能新建隐式段落。
            closing = "".join(f"</{tag}>" for tag, _raw in reversed(next_stack))
            next_blocks, next_media = telegram_rich_html_budget("".join(self.parts) + text + closing)
            blocks, media = next_blocks - self.blocks, next_media - self.media
        if not fits():
            raise TelegramRichHtmlError("HTML 单个元素或上下文超过 Telegram 分段限制，无法安全分段")
        self.blocks += blocks
        self.media += media

    def _add_text(self, token: str, blocks: int, entity: bool = False) -> None:
        """
        仅在 Unicode 字符或完整实体边界拆分文本，继续计量跨段隐式段落。
        """
        fragments = [token] if entity else _split_text(token)
        for index, fragment in enumerate(fragments):
            size = len(fragment.encode("utf-8"))
            self._ensure_room(size, self.stack, blocks if index == 0 else 0, 0, fragment)
            if not self.stack and fragment.strip() and self.blocks == 0:
                self.blocks = 1
            self.parts.append(fragment)
            self.size += size
            self.body_tokens += 1

    def add(self, token: TelegramRichHtmlToken) -> None:
        """
        添加一个预计算事件；语义容器和媒体始终只进入一个分段。

        :param token: 已规范化并计量的标签、文本、实体或完整语义容器
        """
        if token.kind in {"text", "entity"}:
            self._add_text(token.text, token.blocks, entity=token.kind == "entity")
            return
        next_stack = list(self.stack)
        if token.kind == "open":
            next_stack.append((token.tag, token.text))
        elif token.kind == "close":
            next_stack.pop()
        size = len(token.text.encode("utf-8"))
        self._ensure_room(size, next_stack, token.blocks, token.media, token.text)
        self.parts.append(token.text)
        self.stack = next_stack
        self.size += size
        self.body_tokens += 1

    def finish(self) -> list[str]:
        """
        结束末段并返回已经共同校验、含可发送内容的完整分段。
        """
        self._flush()
        return self.chunks


def _take_element(tokens: list[TelegramRichHtmlToken], start: int) -> int:
    """
    找到完整非 void 元素的末尾，不切断嵌套结构。

    :param tokens: 已校验结构的规范事件
    :param start: 容器起始标签的位置
    :return: 容器闭合标签之后的位置
    """
    depth = 0
    for index in range(start, len(tokens)):
        kind = tokens[index].kind
        depth += (kind == "open") - (kind == "close")
        if depth == 0:
            return index + 1
    raise TelegramRichHtmlError("HTML 分段缺少完整元素")


def _atomic_token(tokens: list[TelegramRichHtmlToken]) -> TelegramRichHtmlToken:
    """
    用首次校验记录的事件合并一个不可拆容器及其预算。

    :param tokens: 属于同一完整容器的规范事件
    :return: 分段时原样追加的不可拆事件
    """
    return TelegramRichHtmlToken(
        "atomic", "".join(token.text for token in tokens),
        sum(token.blocks for token in tokens), sum(token.media for token in tokens),
    )


def _list_chunks(tokens: list[TelegramRichHtmlToken]) -> Iterator[TelegramRichHtmlToken]:
    """
    仅在完整列表项之间分段，计算有序列表后段的真实起始编号。

    :param tokens: 含完整起止标签与成本的列表事件
    :return: 各项仅出现一次且编号连续的列表分段迭代器
    :raises TelegramRichHtmlError: 单项连同列表上下文无法放入单条
    """
    listing = _atomic_token(tokens)
    if (len(listing.text.encode("utf-8")) <= TELEGRAM_RICH_HTML_BYTE_LIMIT
            and listing.blocks <= TELEGRAM_RICH_HTML_BLOCK_LIMIT and listing.media <= TELEGRAM_RICH_HTML_MEDIA_LIMIT):
        yield listing
        return
    tag = tokens[0].tag
    attrs = dict(tokens[0].attributes)
    items: list[list[TelegramRichHtmlToken]] = []
    index = 1
    while index < len(tokens) - 1:
        if tokens[index].kind in {"text", "entity"}:
            index += 1
            continue
        end = _take_element(tokens, index)
        items.append(tokens[index:end])
        index = end
    step = -1 if "reversed" in attrs else 1
    number = int(attrs.get("start") or (len(items) if step < 0 else 1))
    body = ""
    body_size = 0
    body_blocks = 0
    body_media = 0
    if tag == "ol" and "reversed" in attrs and "start" not in attrs:
        attrs["start"] = str(number)
    opening = telegram_rich_html_start_tag(tag, attrs)
    closing = tokens[-1].text
    for item in items:
        part = _atomic_token(item)
        item_number = int(dict(item[0].attributes).get("value") or number)
        item_size = len(part.text.encode("utf-8"))

        def fits() -> bool:
            """
            用每项预计算成本判断容量，不重复扫描列表前文。
            """
            return (len(opening.encode("utf-8")) + body_size + item_size + len(closing)
                    <= TELEGRAM_RICH_HTML_BYTE_LIMIT
                    and 1 + body_blocks + part.blocks <= TELEGRAM_RICH_HTML_BLOCK_LIMIT
                    and body_media + part.media <= TELEGRAM_RICH_HTML_MEDIA_LIMIT)

        if body and not fits():
            yield TelegramRichHtmlToken("atomic", f"{opening}{body}{closing}", 1 + body_blocks, body_media)
            if tag == "ol":
                attrs["start"] = str(number)
            opening = telegram_rich_html_start_tag(tag, attrs)
            body = ""
            body_size = body_blocks = body_media = 0
        if not fits():
            raise TelegramRichHtmlError("HTML 列表项连同编号上下文超过限制，无法安全分段")
        body += part.text
        body_size += item_size
        body_blocks += part.blocks
        body_media += part.media
        number = item_number + step
    yield TelegramRichHtmlToken("atomic", f"{opening}{body}{closing}", 1 + body_blocks, body_media)


def _semantic_tokens(tokens: list[TelegramRichHtmlToken]) -> Iterator[TelegramRichHtmlToken]:
    """
    保持语义容器完整，列表只在完整项之间、无跨行单元格的表格只在完整行之间分段。

    :param tokens: 同一次领域校验产生的全部规范事件
    :return: 可分段事件迭代器，语义容器作为整体追加
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        tag = token.tag
        if token.kind == "open" and tag in {"tr", "caption"}:
            end = _take_element(tokens, index)
            yield _atomic_token(tokens[index:end])
            index = end
            continue
        if token.kind == "open" and tag in {"pre", "blockquote", "aside", "details", "ul", "ol", "table"}:
            end = _take_element(tokens, index)
            element = tokens[index:end]
            if tag == "table" and not any(
                int(value or 1) > 1 for part in element for name, value in part.attributes if name == "rowspan"
            ):
                yield token
            else:
                if tag in {"ul", "ol"}:
                    yield from _list_chunks(element)
                else:
                    yield _atomic_token(element)
                index = end
                continue
        else:
            yield token
        index += 1


def split_telegram_rich_html(value: str) -> list[str]:
    """
    按 Telegram 单段字节和区块限制安全拆分 Rich HTML。

    输入总量受 131072 字节、5000 节点及 64 层嵌套限制；每个输出分段重新打开、
    关闭跨段标签，且单段都重新通过共同白名单、结构、字节及区块校验。

    :param value: HTML 富文本源文
    :return: 可分别发送的 ``html`` 正文分段
    :raises TelegramRichHtmlError: 内容无效、单个上下文超限或无法安全分段
    """
    result = _HtmlChunkBuilder()
    for token in _semantic_tokens(tokenize_telegram_rich_html(value)):
        result.add(token)
    return result.finish()
