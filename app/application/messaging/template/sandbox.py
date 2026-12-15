"""
在同一 Jinja 沙箱中校验和渲染通知字段，执行协作式资源预算。
"""

from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, Optional, Union, cast

from jinja2 import Template, TemplateSyntaxError, Undefined, meta, nodes, pass_context
from jinja2.exceptions import SecurityError
from jinja2.runtime import Context, LoopContext, Macro
from jinja2.sandbox import ImmutableSandboxedEnvironment
from jinja2.visitor import NodeTransformer
from markupsafe import Markup

from app.application.messaging.template.context import (
    MAX_CONTEXT_DEPTH,
    MAX_CONTEXT_ITEMS,
    MAX_INTEGER_BITS,
    MAX_TEXT_LENGTH,
    TemplateSnapshot,
    project_context,
)

# 预算按单字段计算，所有嵌套循环、过滤器和宏共享，空输出也会消耗预算。
_MAX_SOURCE_LENGTH = 32768
_MAX_AST_NODES = 4096
_MAX_AST_DEPTH = 64
_MAX_STEPS = 50000
# 长字符串的遍历以每 1024 个字符折算一步，避免大值反复比较只计一次。
_TEXT_STEP_LENGTH = 1024
_MAX_CALL_DEPTH = 32
# 格式字符串可在生成结果前分配巨量空间；模板使用普通拼接和受限过滤器。
_BLOCKED_FILTERS = frozenset({"format", "attr", "safe"})
_READ_METHODS = frozenset({"get", "items", "keys", "values"})


class _Budget:
    """
    保存一次字段渲染的剩余计算量和累计中间输出。

    :ivar steps: 剩余协作检查次数
    :ivar output: 已生成的文字字符数，包括宏与捕获块的中间输出
    :ivar depth: 当前模板可调用对象的嵌套层数
    """

    def __init__(self) -> None:
        """
        为一次字段调用创建独立预算。
        """
        self.steps = _MAX_STEPS
        self.output = 0
        self.depth = 0

    def spend(self, amount: int = 1) -> None:
        """
        在执行下一步前扣减预算。

        :param amount: 即将执行的工作量
        :raises ValueError: 工作量超过限制
        """
        self.steps -= amount
        if self.steps < 0:
            raise ValueError("模板计算预算已耗尽")


_BUDGET: ContextVar[Optional[_Budget]] = ContextVar("notification_template_budget", default=None)


def _budget() -> _Budget:
    """
    读取当前字段的独立预算，禁止绕过渲染入口执行受限操作。

    :return: 当前调用上下文的计算预算
    :raises ValueError: 字段渲染尚未初始化
    """
    value = _BUDGET.get()
    if value is None:
        raise ValueError("模板渲染预算未初始化")
    return value


def _measure(value: Any, depth: int = 0) -> int:
    """
    在字符串化或运算前核对值的结构，限制共享引用造成的展开成本。
    """
    _budget().spend()
    if depth > MAX_CONTEXT_DEPTH:
        raise ValueError("模板中间值超过深度限制")
    if value is None or isinstance(value, Undefined) or type(value) in (bool, float):
        return 8
    if type(value) is int:
        if value.bit_length() > MAX_INTEGER_BITS:
            raise ValueError("模板整数超过限制")
        return 40
    if isinstance(value, str):
        if len(value) > MAX_TEXT_LENGTH:
            raise ValueError("模板中间字符串超过限制")
        _budget().spend(len(value) // _TEXT_STEP_LENGTH)
        return len(value) + 2
    if type(value) is range:
        size = len(value)
        if size > MAX_CONTEXT_ITEMS:
            raise ValueError("模板 range 超过限制")
        _budget().spend(size)
        return size
    if type(value) in (dict, list, tuple):
        if len(value) > MAX_CONTEXT_ITEMS:
            raise ValueError("模板中间容器超过限制")
        total = 2
        items = value.items() if type(value) is dict else enumerate(value)
        for key, item in items:
            total += _measure(item, depth + 1) + 2
            if type(value) is dict:
                total += _measure(key, depth + 1) + 2
            if total > MAX_TEXT_LENGTH:
                raise ValueError("模板中间容器文本超过限制")
        return total
    raise SecurityError("模板中间值类型不受支持")


def _bounded_range(*args: int) -> range:
    """
    在任何 range 消费前限制长度，避免内建沙箱抛出不可归一化的溢出错误。
    """
    if any(type(arg) is not int or arg.bit_length() > MAX_INTEGER_BITS for arg in args):
        raise ValueError("模板 range 参数无效")
    result = range(*args)
    if len(result) > MAX_CONTEXT_ITEMS:
        raise ValueError("模板 range 超过限制")
    return result


def _json_size(value: Any, indent: int, depth: int = 0) -> int:
    """
    在 JSON 序列化前计算包含缩进和 HTML 安全转义的保守输出上界。

    :param value: 已通过中间值检查的 JSON 展示数据
    :param indent: 每层缩进字符数；未指定或负数按零计
    :param depth: 当前容器嵌套层级
    :return: 不低于最终 JSON 字符数的估计值
    :raises ValueError: 输出上界超过字段限制
    """
    _budget().spend()
    if isinstance(value, str):
        # 非 BMP 字符在 ensure_ascii 模式下最多展开为两个 Unicode 转义。
        size = len(value) * 12 + 2
    elif type(value) in (dict, list, tuple):
        size = 2 + len(value) * (2 + (depth + 1) * indent) + depth * indent + 2
        items = value.items() if type(value) is dict else enumerate(value)
        for key, item in items:
            size += _json_size(item, indent, depth + 1)
            if type(value) is dict:
                size += _json_size(str(key), indent, depth + 1) + 2
            if size > MAX_TEXT_LENGTH:
                raise ValueError("模板 JSON 放大超过限制")
    else:
        size = 40
    if size > MAX_TEXT_LENGTH:
        raise ValueError("模板 JSON 放大超过限制")
    return size


class _BoundedNodes(NodeTransformer):
    """
    在表达式、循环入口和输出处插入预算检查，覆盖静默计算及缓冲块。
    """

    @staticmethod
    def _call(name: str, args: list[nodes.Node], lineno: int) -> nodes.Call:
        """
        构造保留源码行号的预算检查调用。

        :param name: 环境提供的检查方法名称
        :param args: 被检查的表达式节点
        :param lineno: 原表达式所在行
        :return: 插入语法树的调用节点
        """
        call = nodes.Call(nodes.EnvironmentAttribute(name), args, [], None, None)
        call.set_lineno(lineno)
        return call

    def visit_For(self, node: nodes.For, *args: Any, **kwargs: Any) -> nodes.For:
        """
        包装循环输入，使筛选条件和递归循环也逐项扣减预算。
        """
        self.generic_visit(node, *args, **kwargs)
        node.iter = self._call("bounded_iter", [node.iter], node.lineno)
        return node

    def visit_Compare(self, node: nodes.Compare, *args: Any, **kwargs: Any) -> nodes.Compare:
        """
        比较前计量嵌套值，避免共享引用造成指数级比较成本。
        """
        self.generic_visit(node, *args, **kwargs)
        node.expr = self._call("bounded_value", [node.expr], node.lineno)
        for operand in node.ops:
            operand.expr = self._call("bounded_value", [operand.expr], operand.lineno)
        return node

    def visit_Getitem(self, node: nodes.Getitem, *args: Any, **kwargs: Any) -> nodes.Call:
        """
        索引或切片得到的展示值也计量，限制无输出的重复复制成本。
        """
        self.generic_visit(node, *args, **kwargs)
        return self._call("bounded_value", [node], node.lineno)

    def visit_List(self, node: nodes.List, *args: Any, **kwargs: Any) -> nodes.Call:
        """
        赋值时也检查列表构造，禁止静默构造指数展开的共享引用。
        """
        self.generic_visit(node, *args, **kwargs)
        return self._call("bounded_value", [node], node.lineno)

    def visit_Dict(self, node: nodes.Dict, *args: Any, **kwargs: Any) -> nodes.Call:
        """
        检查模板新建字典，避免深层嵌套绕过上下文投影限制。
        """
        self.generic_visit(node, *args, **kwargs)
        return self._call("bounded_value", [node], node.lineno)

    def visit_Tuple(self, node: nodes.Tuple, *args: Any, **kwargs: Any) -> nodes.Node:
        """
        只检查元组取值，保留循环和赋值的解包目标。
        """
        self.generic_visit(node, *args, **kwargs)
        if node.ctx == "load":
            return self._call("bounded_value", [node], node.lineno)
        return node

    def visit_Output(self, node: nodes.Output, *args: Any, **kwargs: Any) -> nodes.Output:
        """
        在 Jinja 写入宏或捕获块缓冲区前核对累计输出。
        """
        self.generic_visit(node, *args, **kwargs)
        node.nodes = [
            self._call(
                "bounded_template_data" if isinstance(child, nodes.TemplateData) else "bounded_output",
                [nodes.Const(child.data) if isinstance(child, nodes.TemplateData) else child],
                child.lineno,
            )
            for child in node.nodes
        ]
        return node

    def visit_Concat(self, node: nodes.Concat, *args: Any, **kwargs: Any) -> nodes.Call:
        """
        拼接前核对各中间值，避免输出限制晚于字符串分配。
        """
        self.generic_visit(node, *args, **kwargs)
        return self._call("bounded_concat", [nodes.List(node.nodes)], node.lineno)


class _BoundedEnvironment(ImmutableSandboxedEnvironment):
    """
    仅开放展示数据及受限 Jinja 能力，不执行业务对象方法。
    """

    intercepted_binops = frozenset({"+", "-", "*", "/", "//", "**", "%"})

    def __init__(self, *, autoescape: bool = False) -> None:
        """
        建立共享环境；预算通过 ContextVar 隔离，不保存在共享实例中。

        :param autoescape: HTML 模板是否自动转义变量文本和属性值
        """
        super().__init__(optimized=False, autoescape=autoescape)
        self.globals.clear()
        self.globals["range"] = _bounded_range
        for name, function in list(self.filters.items()):
            if name in _BLOCKED_FILTERS:
                del self.filters[name]
            else:
                self.filters[name] = self._wrap_function(name, function)
        for name, function in list(self.tests.items()):
            self.tests[name] = self._wrap_function(name, function)

    def _parse(self, source: str, name: Optional[str], filename: Optional[str]) -> nodes.Template:
        """
        限制语法树规模后插入运行期检查，保存与渲染使用同一路径。
        """
        if len(source) > _MAX_SOURCE_LENGTH:
            raise ValueError("模板源码超过限制")
        tree = super()._parse(source, name, filename)
        pending: list[tuple[nodes.Node, int]] = [(tree, 0)]
        count = 0
        while pending:
            node, depth = pending.pop()
            count += 1
            if count > _MAX_AST_NODES or depth > _MAX_AST_DEPTH:
                raise ValueError("模板语法树超过限制")
            if isinstance(node, nodes.Filter) and node.name not in self.filters:
                raise TemplateSyntaxError("模板过滤器不受支持", node.lineno)
            if isinstance(node, nodes.ScopedEvalContextModifier):
                raise SecurityError("模板不允许修改自动转义上下文")
            pending.extend((child, depth + 1) for child in node.iter_child_nodes())
        return cast(nodes.Template, _BoundedNodes().visit(tree))

    def bounded_iter(self, value: Any) -> Iterator[Any]:
        """
        每次取得元素前消费预算，覆盖没有输出的工作负载。
        """
        for item in value:
            _budget().spend()
            yield item

    def bounded_value(self, value: Any) -> Any:
        """
        将容器构造和比较所需成本计入字段预算，再返回原展示值。
        """
        _measure(value)
        return value

    def bounded_template_data(self, value: str) -> Markup:
        """
        保留 HTML 模板静态标记，同时计入有界输出预算。

        :param value: 用户模板中的静态标签与固定文字
        :return: HTML 环境中的安全静态标记
        """
        _measure(value)
        text = Markup(value) if self.autoescape else value
        budget = _budget()
        budget.output += len(text)
        if budget.output > MAX_TEXT_LENGTH:
            raise ValueError("模板输出超过允许长度")
        return text

    def bounded_output(self, value: Any) -> str:
        """
        在缓冲与最终输出前限制累计文本大小，并保留 Jinja 已转义的 Markup。
        """
        _measure(value)
        text = str(value)
        budget = _budget()
        budget.output += len(text)
        if budget.output > MAX_TEXT_LENGTH:
            raise ValueError("模板输出超过允许长度")
        return Markup(text) if isinstance(value, Markup) else text

    def bounded_concat(self, values: list[Any]) -> Any:
        """
        对 Jinja 的波浪线拼接先估算，再保留 HTML 自动转义的 Markup 语义。
        """
        _measure(values)
        result = Markup("").join(values) if self.autoescape else "".join(str(value) for value in values)
        _measure(result)
        return result

    def getattr(self, obj: Any, attribute: str) -> Any:
        """
        逐次计量属性读取，并对隐藏属性报错，避免生成残缺文字。
        """
        _budget().spend()
        if attribute.startswith("_"):
            raise SecurityError("模板属性不属于公开展示上下文")
        return super().getattr(obj, attribute)

    def getitem(self, obj: Any, argument: Any) -> Any:
        """
        索引、过滤器属性路径及映射访问逐次扣减预算，并使用同一公开字段规则。
        """
        _budget().spend()
        if isinstance(argument, str) and argument.startswith("_"):
            raise SecurityError("模板索引不属于公开展示上下文")
        return super().getitem(obj, argument)

    def is_safe_callable(self, obj: Any) -> bool:
        """
        只允许受控 range、模板宏、递归循环和字典只读查询。
        """
        if obj is _bounded_range or isinstance(obj, (Macro, LoopContext)):
            return True
        owner = getattr(obj, "__self__", None)
        name = getattr(obj, "__name__", "")
        if isinstance(owner, LoopContext) and name in {"cycle", "changed"}:
            return True
        return (owner is self and name in {
            "bounded_iter", "bounded_value", "bounded_output", "bounded_template_data", "bounded_concat",
        }) or (type(owner) is dict and name in _READ_METHODS)

    def call(self, context: Context, obj: Any, *args: Any, **kwargs: Any) -> Any:
        """
        在执行模板可调用对象前检查递归深度，不向业务方法开放调用。
        """
        budget = _budget()
        budget.spend()
        if isinstance(getattr(obj, "__self__", None), LoopContext) and getattr(obj, "__name__", "") == "changed":
            _measure(args)
            _measure(kwargs)
        if budget.depth >= _MAX_CALL_DEPTH:
            raise ValueError("模板调用嵌套超过限制")
        budget.depth += 1
        try:
            return super().call(context, obj, *args, **kwargs)
        finally:
            budget.depth -= 1

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        """
        在乘法、幂与字符串运算产生巨大中间值前拒绝执行。
        """
        left_size = _measure(left)
        right_size = _measure(right)
        if operator == "**":
            if not isinstance(right, (int, float)) or abs(right) > MAX_INTEGER_BITS:
                raise ValueError("模板幂运算超过限制")
            if type(left) is int and right > 0 and left.bit_length() * right > MAX_INTEGER_BITS:
                raise ValueError("模板幂运算超过限制")
        if operator == "*":
            for value, count, size in ((left, right, left_size), (right, left, right_size)):
                if isinstance(value, (str, list, tuple)) and type(count) is int:
                    if max(count, 0) * size > MAX_TEXT_LENGTH:
                        raise ValueError("模板重复运算超过限制")
        if operator == "%" and isinstance(left, str):
            raise SecurityError("模板不允许格式字符串运算")
        if operator == "+" and isinstance(left, (str, list, tuple)) and left_size + right_size > MAX_TEXT_LENGTH:
            raise ValueError("模板拼接超过限制")
        result = super().call_binop(context, operator, left, right)
        _measure(result)
        return result

    def _wrap_function(self, name: str, function: Any) -> Any:
        """
        为原有过滤器及测试保留上下文约定，并限制参数、迭代与放大结果。
        """
        @pass_context
        @wraps(function)
        def bounded(context: Context, value: Any, *args: Any, **kwargs: Any) -> Any:
            """
            保留 Jinja 注入参数的约定，在原生调用前后计量全部展示值。
            """
            if isinstance(value, Macro):
                if name not in {"callable", "defined", "undefined"}:
                    raise SecurityError("模板宏只能用于安全的状态测试")
                _budget().spend()
            else:
                value = self._materialize(value)
                _measure(value)
            _measure(args)
            _measure(kwargs)
            self._check_expansion(name, value, args, kwargs)
            pass_arg = getattr(function, "jinja_pass_arg", None)
            prefix = {"context": context, "eval_context": context.eval_ctx, "environment": self}
            positional = [prefix[pass_arg.name]] if pass_arg is not None else []
            result = function(*positional, value, *args, **kwargs)
            if name == "groupby":
                result = [{"grouper": group.grouper, "list": group.list} for group in result]
            result = self._materialize(result)
            _measure(result)
            return result

        return bounded

    def _materialize(self, value: Any) -> Any:
        """
        在过滤器内部消费生成器时逐项检查，避免绕过循环预算。
        """
        if isinstance(value, Iterator) or type(value).__name__ in {"dict_items", "dict_keys", "dict_values"}:
            result: list[Any] = []
            for item in self.bounded_iter(value):
                if len(result) >= MAX_CONTEXT_ITEMS:
                    raise ValueError("模板过滤器容器超过限制")
                result.append(item)
            return result
        return value

    @staticmethod
    def _indent_size(text: str, width: Union[int, str], first: bool, blank: bool) -> int:
        """
        按原生 splitlines、首行及空行规则计算缩进结果的保守上界。

        :param text: 已计量的普通正文
        :param width: 每行缩进宽度或缩进字符串
        :param first: 是否缩进首行
        :param blank: 是否缩进空行
        :return: 包含原始正文及缩进的总长度，兼顾原生缩进字符串本身的分配
        """
        indentation = len(width) if isinstance(width, str) else abs(width)
        lines = (text + "\n").splitlines()
        indented = sum(bool(line) or blank for line in lines[1:]) + bool(first)
        return max(len(text) + indented * indentation, indentation)

    @staticmethod
    def _check_sort(value: Any, attribute: Any) -> None:
        """
        在原生排序前计量多属性键的组合读取成本。

        :param value: 排序输入的展示容器
        :param attribute: 单一属性或逗号分隔的组合属性名称
        :raises ValueError: 属性组合规模或读取成本超过字段预算
        """
        if isinstance(attribute, str):
            attribute_count = attribute.count(",") + 1
            if attribute_count > 64:
                raise ValueError("模板排序属性组合超过限制")
            item_count = len(value) if isinstance(value, (str, list, tuple)) else MAX_CONTEXT_ITEMS
            if item_count * attribute_count > _budget().steps:
                raise ValueError("模板排序属性组合超过预算")
            _budget().spend(item_count * attribute_count)

    def _check_expansion(self, name: str, value: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """
        在原生过滤器分配替换、缩进和连接结果前检查最坏大小。
        """
        def argument(index: int, key: str, default: Any) -> Any:
            """
            按过滤器的实际位置或命名参数读取放大选项。
            """
            return args[index] if len(args) > index else kwargs.get(key, default)

        size = 0
        if name == "replace":
            old = str(argument(0, "old", ""))
            new = str(argument(1, "new", ""))
            text = str(value)
            requested = argument(2, "count", -1)
            matches = text.count(old)
            replacements = matches if requested < 0 else min(matches, requested)
            size = len(text) + replacements * (len(new) - len(old))
        elif name == "join":
            size = len(value) * len(str(argument(0, "d", "")))
        elif name == "indent":
            size = self._indent_size(
                str(value), argument(0, "width", 4), argument(1, "first", False), argument(2, "blank", False),
            )
        elif name == "center":
            size = max(len(str(value)), argument(0, "width", 80))
        elif name == "batch":
            if argument(1, "fill_with", None) is not None and argument(0, "linecount", 0) > MAX_CONTEXT_ITEMS:
                raise ValueError("模板分批填充超过容器限制")
        elif name == "wordwrap":
            wrapstring = argument(2, "wrapstring", None)
            separator = self.newline_sequence if wrapstring is None else str(wrapstring)
            size = len(str(value)) * (len(separator) + 1)
        elif name == "tojson":
            indent = argument(0, "indent", self.policies["json.dumps_kwargs"].get("indent"))
            width = len(indent) if isinstance(indent, str) else max(indent or 0, 0)
            size = _json_size(value, width)
        elif name == "urlize":
            target = argument(2, "target", None) or self.policies["urlize.target"] or ""
            rel = argument(3, "rel", None) or ""
            schemes = argument(4, "extra_schemes", None) or self.policies["urlize.extra_schemes"] or ()
            words = len(str(value).split())
            _budget().spend(words * (len(schemes) + 1))
            attributes = len(str(target)) + len(str(rel)) + len(self.policies["urlize.rel"] or "")
            # 每个词最多成为一个链接；文本同时出现在 href 和展示区，并计算属性转义。
            size = len(str(value)) * 12 + words * (attributes * 6 + 128)
        elif name == "sort":
            self._check_sort(value, argument(2, "attribute", None))
        if size > MAX_TEXT_LENGTH:
            raise ValueError("模板过滤器放大超过限制")


_ENVIRONMENT = _BoundedEnvironment()
_HTML_ENVIRONMENT = _BoundedEnvironment(autoescape=True)


def is_template_variable(name: str) -> bool:
    """
    判断名称能否在模板中直接作为顶层展示变量读取。

    :param name: 调用方或预览表单提供的原始键名
    :return: 合法标识符且不与内置函数、模板引用、字面量或前缀运算符冲突时为真
    """
    return name.isidentifier() and name not in _ENVIRONMENT.globals and name not in {
        "self", "not", "true", "True", "false", "False", "none", "None",
    }


def _environment_for(autoescape: bool) -> _BoundedEnvironment:
    """
    选择普通或 HTML 自动转义环境。

    :param autoescape: 是否启用 HTML 自动转义
    :return: 共享的有界模板环境
    """
    return _HTML_ENVIRONMENT if autoescape else _ENVIRONMENT


def lex_source(source: str) -> Iterator[tuple[int, str, str]]:
    """
    使用正式 HTML 模板环境提取词法 token，不执行任何表达式。

    :param source: 已通过源码和语法规模检查的模板
    :return: 源码行号、token 类型和原文组成的只读迭代器
    """
    return _HTML_ENVIRONMENT.lex(source)


@dataclass(frozen=True, slots=True)
class CompiledTemplateField:
    """
    单个字段在一次校验或渲染中共用的语法树和编译结果。

    :param tree: 已检查规模并注入预算调用的语法树
    :param template: 使用相同语法树编译的有界 Jinja 模板
    """

    tree: nodes.Template
    template: Template


def compile_field(source: str, *, autoescape: bool = False) -> CompiledTemplateField:
    """
    使用正式环境完成源码、过滤器和语法树校验，并保留已编译字段。

    :param source: 单个通知文字字段的 Jinja 模板
    :param autoescape: HTML 字段是否启用自动转义
    :return: 保存校验及同次草稿渲染可共用的编译结果
    :raises Exception: 语法、安全或源码限制错误，交由上层归一化字段诊断
    """
    environment = _environment_for(autoescape)
    tree = environment.parse(source)
    return CompiledTemplateField(tree=tree, template=environment.from_string(tree))


def render_field(
    source: Union[str, CompiledTemplateField], context: Union[dict[str, Any], TemplateSnapshot], *, autoescape: bool = False,
) -> str:
    """
    投影展示快照并在独立预算内生成一个完整文字字段。

    不创建进程、线程或不可取消的超时任务。失败时不返回部分文字。

    :param source: 单字段 Jinja 源码或在同次校验中编译的字段
    :param context: 原始业务上下文或已有展示快照
    :param autoescape: HTML 字段是否启用自动转义
    :return: 规模限制内的最终文字
    :raises Exception: 语法、安全或预算错误，交由通知内容层生成字段诊断
    """
    token = _BUDGET.set(_Budget())
    try:
        field = compile_field(source, autoescape=autoescape) if isinstance(source, str) else source
        if type(context) is TemplateSnapshot:
            safe_context = (
                context.values if context.complete else context.for_render(meta.find_undeclared_variables(field.tree))
            )
            # 正式投递的依赖分析排除了全局函数，复用目录时也不能用同名展示值覆盖它们。
            global_names = field.template.environment.globals
            if not safe_context.keys().isdisjoint(global_names):
                safe_context = {name: value for name, value in safe_context.items() if name not in global_names}
        elif type(context) is dict:
            required = meta.find_undeclared_variables(field.tree)
            safe_context = project_context({name: value for name, value in context.items() if name in required})
        else:
            raise ValueError("模板上下文必须是对象")
        output = []
        length = 0
        for chunk in field.template.generate(safe_context):
            length += len(chunk)
            if length > MAX_TEXT_LENGTH:
                raise ValueError("模板输出超过允许长度")
            output.append(chunk)
        return "".join(output)
    finally:
        _BUDGET.reset(token)
