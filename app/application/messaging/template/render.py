"""
选择文字模板来源并一次生成通知内容，不处理存储和平台投递。
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from html.parser import HTMLParser
from typing import Any, Literal, Optional, Union

from jinja2 import TemplateError, TemplateSyntaxError, nodes

from app.application.messaging.template.context import TemplateSnapshot
from app.application.messaging.template.defaults import DEFAULT_TEMPLATES
from app.application.messaging.template.sandbox import (
    CompiledTemplateField,
    compile_field,
    iter_safe_literals,
    lex_source,
    render_field,
)
from app.domain.html import TelegramRichHtmlError, TelegramRichHtmlIncompleteError, validate_telegram_rich_html
from app.schemas.message import Message
from app.schemas.notification import (
    PLUGIN_TEMPLATE_KEY_PREFIX,
    NotificationTemplate,
    TemplateDiagnostic,
    parse_notification_template_key,
)
from app.schemas.types import ContentType, NotificationChannel

type _TemplateField = Literal["title", "text", "rich_message"]
type _HtmlVariant = tuple[str, frozenset[int]]

_FIELDS: tuple[_TemplateField, ...] = ("title", "text", "rich_message")
_HTML_BRANCH_VARIANTS_LIMIT = 128
# 插件覆盖按插件累积，限制总键数以约束保存校验和设置页的规模。
MAX_TEMPLATE_KEYS = 128


class TemplateRenderError(ValueError):
    """
    可定位到文字字段的内容生成失败。

    :ivar diagnostic: 不携带业务秘密的结构化字段错误
    """

    def __init__(self, diagnostic: TemplateDiagnostic) -> None:
        """
        保存可供预览及日志消费的诊断。

        :param diagnostic: 字段与可展示的失败原因
        """
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)


class _StaticHtmlParser(HTMLParser):
    """
    仅在真实起始标签的属性值内替换动态标记，保留源码和无效静态片段。
    """

    def __init__(self, source: str, marker: str) -> None:
        """
        保存源码位置及本次唯一的表达式标记。
        """
        super().__init__(convert_charrefs=False)
        self.source = source
        self.marker = marker
        self._line_starts = [0, *(match.end() for match in re.finditer("\n", source))]
        self.replacements: list[tuple[int, int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        在解析器确定的当前标签内识别带值属性，不跨属性或正文查找。
        """
        raw = self.get_starttag_text() or ""

        def replace_attribute(match: re.Match[str]) -> str:
            """
            保留属性定界，仅为完整 URL、URL 片段或编号选择安全占位值。
            """
            name, gap, value = match.group(1, 2, 3)
            if self.marker not in value:
                return match.group(0)
            quoted = value[0] in {"'", '"'}
            inner = value[1:-1] if quoted else value
            placeholder = "x"
            if name.lower() in {"href", "src"}:
                if inner.startswith(self.marker):
                    suffix = inner[len(self.marker):]
                    placeholder = "https" if suffix.startswith("://") else "https://example.invalid"
            elif name.lower() in {"colspan", "rowspan", "start", "value"}:
                placeholder = "1"
            elif name.lower() == "class" and tag == "code" and inner.startswith(self.marker):
                placeholder = "language-text"
            elif name.lower() == "type":
                placeholder = "checkbox" if tag == "input" else "1"
            replaced = inner.replace(self.marker, placeholder, 1).replace(self.marker, "x")
            if quoted:
                replaced = value[0] + replaced + value[-1]
            return name + gap + replaced

        replaced = re.sub(r'''([^\s=/>]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)''', replace_attribute, raw)
        if replaced != raw:
            line, column = self.getpos()
            offset = self._line_starts[line - 1] + column
            self.replacements.append((offset, offset + len(raw), replaced))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """
        自闭合图片和任务项复用相同属性上下文识别。
        """
        self.handle_starttag(tag, attrs)


def _html_static_parts(source: str, marker: str) -> list[tuple[str, tuple[str, ...]]]:
    """
    从 Jinja 词法结果保留正文、表达式位置及控制边界。

    :param source: 已通过语法校验的 HTML 模板
    :param marker: 与真实正文区分的输出表达式标记
    :return: 静态正文和分支控制标记序列，条件只记录不调用函数或过滤器的表达式
    """
    parts = []
    block: Optional[list[str]] = None
    for _line, kind, value in lex_source(source):
        if kind == "block_begin":
            block = []
        elif kind == "block_end":
            assert block is not None
            command, *expression = block
            if command not in {"if", "elif", "else", "endif", "for", "endfor"}:
                command = "scope"
            if command not in {"if", "elif"} or {"(", "|", "is"}.intersection(expression):
                expression = []
            parts.append((command, tuple(expression)))
            block = None
        elif block is not None and kind != "whitespace":
            block.append(value)
        elif kind == "data":
            parts.append(("text", (value,)))
        elif kind == "variable_end":
            parts.append(("text", (marker,)))
    return parts


class _HtmlPathLimit(Exception):
    """
    某段模板需要的组合超过静态分析预算，改为逐片段检查并保留最终结构校验。
    """


@dataclass(slots=True)
class _HtmlBranch:
    """
    保存一个条件组或循环的已生成前缀及互斥分支。

    :param prefixes: 进入当前组前的 HTML 与已选条件
    :param condition: 当前子句的条件编号；不确定时为空
    :param alternatives: 已收集的子句草稿
    :param remaining: 当前子句之前均未命中的条件编号
    :param has_else: 是否已经进入最后的兜底子句
    """

    prefixes: list[_HtmlVariant]
    condition: Optional[int]
    alternatives: list[_HtmlVariant] = dataclass_field(default_factory=list)
    remaining: frozenset[int] = frozenset()
    has_else: bool = False

    def record(self, variants: list[_HtmlVariant], *, include_unmatched: bool = False) -> None:
        """
        记录当前分支的成立条件，并为下一个分支保留未命中的条件。

        :param variants: 当前子句生成的草稿
        :param include_unmatched: 没有兜底子句时记录全部条件均未命中的空草稿
        :raises _HtmlPathLimit: 剩余结构需在渲染后确定
        """
        choices = self.remaining if self.condition is None else self.remaining | {self.condition}
        candidates = [(body, facts | choices) for body, facts in variants]
        if self.condition is not None:
            self.remaining |= {-self.condition}
        if include_unmatched:
            candidates.append(("", self.remaining))
        for prefix, before in self.prefixes:
            for body, after in candidates:
                facts = before | after
                if any(-fact in facts for fact in facts):
                    continue
                if len(self.alternatives) >= _HTML_BRANCH_VARIANTS_LIMIT:
                    raise _HtmlPathLimit
                self.alternatives.append((prefix + body, facts))


def _html_validation_variants(parts_list: list[tuple[str, tuple[str, ...]]]) -> list[str]:
    """
    为可达分支生成静态 HTML 草稿，在相同变量作用域内复用重复条件。

    :param parts_list: 同一段内可能共享标签或属性的词法片段
    :return: 有界的静态 HTML 草稿，仍须用真实值验证运行结果
    """
    variants: list[_HtmlVariant] = [("", frozenset())]
    stack: list[_HtmlBranch] = []
    tests: dict[tuple[int, tuple[str, ...]], int] = {}
    scope = 0
    for tag, parts in parts_list:
        if tag == "text":
            variants = [(body + parts[0], facts) for body, facts in variants]
            continue
        if tag in {"scope", "for", "endfor"}:
            scope += 1
        if tag == "scope":
            continue
        condition = tests.setdefault((scope, parts), len(tests) + 1) if parts else None
        if tag in {"if", "for"}:
            stack.append(_HtmlBranch(variants, condition))
            variants = [("", frozenset())]
        elif tag in {"elif", "else"}:
            branch = stack[-1]
            branch.record(variants)
            branch.condition = condition
            branch.has_else = tag == "else"
            variants = [("", frozenset())]
        else:
            branch = stack.pop()
            branch.record(variants, include_unmatched=not branch.has_else)
            variants = branch.alternatives
    return [body for body, _facts in variants]


def _html_validation_source(source: str, marker: str, *, separate: bool = False) -> str:
    """
    为模板表达式生成属性专属占位符，最终渲染仍以真实值完整复验。

    通过解析器限定真实属性边界，正文文字或前一个属性不会影响当前表达式。
    """
    parser = _StaticHtmlParser(source, marker)
    parser.feed(source)
    if separate and parser.rawdata:
        # HTMLParser.close 会把半个起始标签当成正文，必须先将它与条件属性重新合并。
        raise TelegramRichHtmlIncompleteError("HTML 标记跨越模板条件")
    parser.close()
    for start, end, replacement in reversed(parser.replacements):
        source = source[:start] + replacement + source[end:]
    return source.replace(marker, "x")


def _html_sections(parts: list[tuple[str, tuple[str, ...]]]) -> Iterator[list[tuple[str, tuple[str, ...]]]]:
    """
    只在最外层控制组边界尝试切分，内嵌的条件、循环和属性分支保持完整。
    """
    start = depth = 0
    for index, (tag, _) in enumerate(parts):
        if tag in {"if", "for"}:
            if not depth and start < index:
                yield parts[start:index]
                start = index
            depth += 1
        elif tag in {"endif", "endfor"}:
            depth -= 1
            if not depth:
                yield parts[start:index + 1]
                start = index + 1
    if start < len(parts):
        yield parts[start:]


def _validate_html_fragments(parts: list[tuple[str, tuple[str, ...]]], marker: str) -> None:
    """
    组合预算耗尽时检查各分支连续的正文和表达式，跨控制语句拼成的标签由实际输出复验。
    """
    chunks: list[str] = []
    for tag, values in parts:
        if tag == "text":
            chunks.append(values[0])
        elif chunks:
            _validate_html_fragment("".join(chunks), marker)
            chunks.clear()
    if chunks:
        _validate_html_fragment("".join(chunks), marker)


def _validate_html_fragment(source: str, marker: str) -> None:
    """
    独立检查完整静态标记。标签内部的属性或文本可能随其他条件拼接，不能推断其父级。
    """
    if source.strip() and "<" in source:
        validate_telegram_rich_html(_html_validation_source(source, marker), check_structure=False, allow_empty=True)


def _validate_html_sections(source: str, marker: str, check_structure: bool) -> None:
    """
    独立闭合的顶层片段分别校验，不做笛卡尔积。遇到跨分支结构时保留共同前缀与条件约束。

    :param source: 已通过 Jinja 语法校验的富文本
    :param marker: 输出表达式占位符
    :param check_structure: 是否能在渲染前判断片段的父子关系
    """
    parts = _html_static_parts(source, marker)
    start = 0
    for section in _html_sections(parts):
        try:
            variants = _html_validation_variants(section)
            for variant in variants:
                if variant.strip():
                    # 即使模板含宏，也只在确定回到 HTML 根节点后才切断组合。
                    candidate = _html_validation_source(variant, marker, separate=True)
                    validate_telegram_rich_html(candidate, allow_empty=True)
        except (TelegramRichHtmlIncompleteError, _HtmlPathLimit):
            break
        except TelegramRichHtmlError:
            # 已确定的错误不能因后续无关条件耗尽路径预算而丢失。生成片段仍需按插入位置判断。
            if check_structure:
                raise
            break
        start += len(section)
    if start == len(parts):
        return
    remaining = parts[start:]
    try:
        variants = _html_validation_variants(remaining)
    except _HtmlPathLimit:
        _validate_html_fragments(remaining, marker)
        return
    for variant in variants:
        if variant.strip():
            candidate = _html_validation_source(variant, marker)
            validate_telegram_rich_html(candidate, check_structure=check_structure, allow_empty=True)


def _has_generated_markup(tree: nodes.Template) -> bool:
    """
    找出实际用于渲染的宏、捕获块或显式 HTML 片段，其父子关系取决于插入位置。

    :param tree: 已通过语法校验的模板树
    :return: 模板是否可能用 Jinja 生成结构标记
    """
    fragments = {macro.name for macro in tree.find_all(nodes.Macro)}
    fragments.update(block.target.name for block in tree.find_all(nodes.AssignBlock)
                     if isinstance(block.target, nodes.Name))
    if tree.find(nodes.CallBlock) is not None:
        return True

    def uses_fragment(node: nodes.Node) -> bool:
        """
        识别直接标记的片段和对已有片段的读取，排除赋值目标自身。
        """
        return any(item.name == "safe" for item in node.find_all(nodes.Filter)) or any(
            name.ctx == "load" and name.name in fragments for name in node.find_all(nodes.Name)
        )

    for assignment in tree.find_all(nodes.Assign):
        if isinstance(assignment.target, nodes.Name) and uses_fragment(assignment):
            fragments.add(assignment.target.name)
    return any(uses_fragment(output) for output in tree.find_all(nodes.Output))


def _validate_html_source(source: str, tree: nodes.Template) -> None:
    """
    检查各静态分支的白名单及可确定结构，生成片段的插入关系由实际渲染校验。

    :param source: HTML 模板源码
    :param tree: 与源码对应的已检查语法树
    :raises TelegramRichHtmlError: 静态 HTML 违反标签、属性或结构合同
    """
    if not any(delimiter in source for delimiter in ("{{", "{%", "{#")):
        # 直接解析原文，保留 Jinja 词法处理可能归一化的换行和末尾空白。
        validate_telegram_rich_html(source, allow_empty=True)
        return
    # 取源码中未使用的私用区字符，避免转写 raw 正文或拼接出的普通文字。
    used = set(source)
    marker = next(chr(point) for point in range(0xF0000, 0xFFFFE) if chr(point) not in used)
    check_structure = not _has_generated_markup(tree)
    try:
        # 字面量片段不在词法正文中，保存时仍检查其标签和属性，插入后的结构由最终正文校验。
        for literal in iter_safe_literals(tree, marker):
            if literal.strip():
                candidate = _html_validation_source(literal, marker) if marker in literal else literal
                validate_telegram_rich_html(candidate, check_structure=False, allow_empty=True)
        _validate_html_sections(source, marker, check_structure)
    except TelegramRichHtmlError as error:
        # 分支展开和占位符替换后的坐标不属于编辑器中的原文。
        raise TelegramRichHtmlError(str(error)) from error


def _check_text_source(scene: str, explicit: Mapping[str, str], label: Optional[str] = None) -> None:
    """
    确认标题或普通正文至少有一个非空来源，省略字段按场景默认计算。

    :param scene: 选择默认来源的通知场景
    :param explicit: 显式配置的字段
    :param label: 诊断中展示的模板键，缺省使用场景名
    :raises TemplateRenderError: 标题和普通正文来源都为空
    """
    defaults = DEFAULT_TEMPLATES.get(scene, {})
    if not any(explicit.get(field, defaults.get(field, "")).strip() for field in ("title", "text")):
        raise TemplateRenderError(TemplateDiagnostic(
            field="text", message=f"通知模板 {label or scene} 需要可发送的标题或普通正文来源",
        ))


def _compile_custom_fields(
    scene: str, explicit: dict[str, str], label: Optional[str] = None,
) -> dict[_TemplateField, CompiledTemplateField]:
    """
    检查普通文字来源和各显式模板字段，保留同次预览可用的编译结果。

    :param scene: 当前通知场景
    :param explicit: 用户提供的字段，省略项继承场景默认
    :param label: 诊断中展示的模板键，插件覆盖使用完整键，缺省使用场景名
    :return: 按文字字段索引的 Jinja 编译结果
    :raises TemplateRenderError: 普通文字来源缺失、字段语法非法或超出限制
    """
    _check_text_source(scene, explicit, label)
    label = label or scene
    fields = {}
    for field in _FIELDS:
        if field not in explicit:
            continue
        source = explicit[field]
        try:
            compiled = compile_field(source, autoescape=field == "rich_message")
            if field == "rich_message" and source.strip():
                _validate_html_source(source, compiled.tree)
            fields[field] = compiled
        except TemplateSyntaxError as error:
            raise TemplateRenderError(TemplateDiagnostic(
                field=field, message=f"通知模板 {label}.{field} 第 {error.lineno} 行语法错误", line=error.lineno,
            )) from error
        except TelegramRichHtmlError as error:
            location = f" 第 {error.line} 行" if error.line is not None else ""
            raise TemplateRenderError(TemplateDiagnostic(
                field=field, message=f"通知模板 {label}.{field}{location}：{error}",
                line=error.line, column=error.column,
            )) from error
        except (TemplateError, ValueError, ArithmeticError, RecursionError) as error:
            raise TemplateRenderError(TemplateDiagnostic(
                field=field, message=f"通知模板 {label}.{field} 超过安全限制",
            )) from error
    return fields


def validate_templates(value: object) -> dict[str, dict[str, str]]:
    """
    校验配置键、字段类型及全部 Jinja2 语法，并剔除未设置任何字段的插件覆盖。

    插件覆盖不要求对应插件已安装，与通用插件模板逐字段合并后仍须有标题或普通正文来源。

    :param value: 外部提交或持久化读取的完整定制映射
    :return: 仅含显式配置字段的规范对象
    :raises ValueError: 键、字段、语法或键数量无效
    """
    if not isinstance(value, dict):
        raise ValueError("通知模板必须是对象映射")
    result: dict[str, dict[str, str]] = {}
    for key, fields in value.items():
        if not isinstance(key, str):
            raise ValueError("通知模板键必须是字符串")
        scene, plugin_id = parse_notification_template_key(key)
        explicit = NotificationTemplate.model_validate(fields).model_dump(exclude_unset=True)
        if plugin_id is not None and not explicit:
            continue
        # 超限在编译前拒绝，避免为注定失败的请求逐项编译模板。
        if len(result) >= MAX_TEMPLATE_KEYS:
            raise ValueError(f"通知模板最多保存 {MAX_TEMPLATE_KEYS} 项")
        _compile_custom_fields(scene.value, explicit, key)
        result[key] = explicit
    common = result.get(ContentType.PluginMessage.value, {})
    for key, explicit in result.items():
        if key.startswith(PLUGIN_TEMPLATE_KEY_PREFIX):
            _check_text_source(ContentType.PluginMessage.value, {**common, **explicit}, key)
    return result


def select_template(
    templates: Mapping[str, object], scene: ContentType, plugin_id: Optional[str] = None,
) -> NotificationTemplate:
    """
    从已保存配置中选出场景的显式定制，插件通知按通用模板和插件覆盖逐字段合并。

    :param templates: 已保存的完整定制映射
    :param scene: 通知场景
    :param plugin_id: 插件通知的源插件 ID；为空时只读取通用插件模板
    :return: 只含显式字段的定制；未配置时没有显式字段
    :raises ValueError: 配置内容不符合模板模型
    """
    explicit = NotificationTemplate.model_validate(templates.get(scene.value, {})).model_dump(exclude_unset=True)
    if scene == ContentType.PluginMessage and plugin_id:
        override = templates.get(f"{PLUGIN_TEMPLATE_KEY_PREFIX}{plugin_id}", {})
        explicit.update(NotificationTemplate.model_validate(override).model_dump(exclude_unset=True))
    return NotificationTemplate.model_validate(explicit)


def _render_field(
    field: _TemplateField,
    source: Union[str, CompiledTemplateField],
    context: Union[dict[str, Any], TemplateSnapshot],
    rich_message_format: str,
) -> str:
    """
    使用独立展示投影和字段预算生成文字，并归一化失败诊断。

    :param field: 用于定位诊断的通知文字字段
    :param source: 字段的 Jinja 源码或本次草稿已校验的编译结果
    :param context: 业务构建的原始上下文
    :param rich_message_format: 已选定来源的格式；HTML 富文本启用自动转义
    :return: 完整的字段文字，不返回失败前的部分输出
    :raises TemplateRenderError: 语法、数据、计算或输出限制检查失败
    """
    try:
        return render_field(
            source,
            context,
            autoescape=field == "rich_message" and rich_message_format == "html",
        )
    except (TemplateError, ValueError, TypeError, AttributeError, ArithmeticError, LookupError, AssertionError, RuntimeError) as error:
        # 迭代中增删字典键和递归超限都由 Python 抛出运行时错误，统一生成字段诊断。
        diagnostic = TemplateDiagnostic(
            field=field,
            message="模板语法错误" if isinstance(error, TemplateSyntaxError) else "模板渲染失败或输出超过限制",
            line=error.lineno if isinstance(error, TemplateSyntaxError) else None,
        )
        raise TemplateRenderError(diagnostic) from error


def render_content(
    message: Message, template: NotificationTemplate, context: Union[dict[str, Any], TemplateSnapshot],
    *, validate_draft: bool = False,
) -> Message:
    """
    先选择字段来源，再统一生成文字；失败不改变输入消息。

    :param message: 业务消息与宿主投递绑定
    :param template: 三字段定制，不包含投递属性
    :param context: 同一业务事件的模板上下文
    :param validate_draft: 保存前的草稿须先按完整配置规则检查静态来源
    :return: 保留私有身份、回执和系统属性的消息副本
    :raises TemplateRenderError: 任一字段渲染失败或最终内容为空
    """
    scene = message.ctype.value if message.ctype else ""
    defaults = DEFAULT_TEMPLATES.get(scene, {})
    custom = template.model_dump(exclude_unset=True)
    compiled = _compile_custom_fields(scene, custom) if validate_draft else {}
    # 格式只属于模板显式提供的 rich_message；不改变业务消息继承的旧富文本格式。
    rich_message_format = (
        "html"
        if "rich_message" in custom
        else message.rich_message_format if message.rich_message is not None else "markdown"
    )
    content: dict[str, Any] = {"rich_message_format": rich_message_format}
    for field in _FIELDS:
        if field in custom:
            source = compiled[field] if field in compiled else custom[field]
            content[field] = _render_field(field, source, context, rich_message_format)
        elif field == "rich_message" and "text" in custom:
            content[field] = None
        elif getattr(message, field) is not None:
            # 业务已有文字是常量来源，不能将其中的花括号重新当模板执行。
            content[field] = getattr(message, field)
        elif field in defaults:
            content[field] = _render_field(field, defaults[field], context, rich_message_format)
        else:
            content[field] = None
    if content["rich_message"] and content["rich_message"].strip() and rich_message_format == "html":
        try:
            content["rich_message"] = validate_telegram_rich_html(content["rich_message"], allow_empty=True) or None
        except TelegramRichHtmlError as error:
            raise TemplateRenderError(TemplateDiagnostic(
                field="rich_message", message=str(error),
            )) from error
    if "text" in custom or "rich_message" in custom:
        content["rich_content"] = None
    elif "title" in custom and message.rich_content is not None:
        # 结构化内容的标题是 Telegram 富文本显示的标题，自定义标题同步替换后各渠道看到同一标题。
        content["rich_content"] = replace(message.rich_content, title=content["title"] or None)
    if not any(str(content[field] or "").strip() for field in _FIELDS):
        raise TemplateRenderError(TemplateDiagnostic(field="text", message="模板没有可发送的文字内容"))
    if message.channel != NotificationChannel.Telegram and not any(
        str(content[field] or "").strip() for field in ("title", "text")
    ):
        raise TemplateRenderError(TemplateDiagnostic(field="text", message="普通渠道需要可发送的标题或正文"))
    # 浅拷贝保留授权绑定和同一次发送共享的回执列表，不经 JSON 重建消息。
    content["content_generated"] = True
    return message.model_copy(update=content)
