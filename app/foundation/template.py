"""
无业务状态的受限 Jinja2 模板编译与渲染能力。

使用共享的 ``SandboxedEnvironment`` 拦截对 Python 内部属性、私有属性及不安全可调用对象
的访问，同时保留正常模板表达式、过滤器、控制流以及通过顶层变量读取公开属性的兼容语义。
"""

from collections.abc import Mapping
from typing import Any, NoReturn, Optional

from jinja2 import Template
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment


class _StrictSandboxedEnvironment(SandboxedEnvironment):
    """
    在命中不安全属性时立即拒绝的 Jinja2 沙箱环境。

    默认的 ``SandboxedEnvironment.unsafe_undefined`` 返回 ``Undefined``，单步表达式
    （例如 ``{{ ''.__class__ }}`` 或 ``{{ lipsum.__globals__ }}``）会被隐式转换为空串。
    本类在 ``unsafe_undefined`` 中直接抛出 ``SecurityError``，使任何不安全属性读取都会
    立即失败，同时不影响普通缺失变量的默认空值语义。
    """

    def unsafe_undefined(self, obj: Any, attribute: str) -> NoReturn:
        """
        拒绝不安全属性访问并立即抛出安全异常。

        :param obj: 正在读取属性的目标对象
        :param attribute: 被沙箱判定为不安全的属性名称
        :raises SecurityError: 始终抛出以阻止内部或私有属性访问
        """
        raise SecurityError(
            f"access to attribute {attribute!r} of {type(obj).__name__!r} object is unsafe."
        )


# 共享的无状态沙箱环境实例，避免每次编译或渲染重复构造环境。
_SANDBOXED_ENV = _StrictSandboxedEnvironment()


def compile_sandboxed_template(source: str) -> Template:
    """
    使用共享沙箱环境编译 Jinja2 模板字符串。

    适用于需要预编译并在多次渲染间复用模板对象的调用方。

    :param source: 待编译的 Jinja2 模板文本
    :return: 绑定到共享沙箱环境的已编译模板对象
    """
    return _SANDBOXED_ENV.from_string(source)


def render_sandboxed_template(
    source: str,
    context: Optional[Mapping[str, Any]] = None,
    **kwargs: Any,
) -> str:
    """
    使用共享沙箱环境编译并渲染 Jinja2 模板字符串。

    支持传入映射上下文与关键字参数，允许顶层变量名以双下划线开头（例如 ``__meta__``、
    ``__mediainfo__``）并读取其公开属性，拒绝内部或私有属性访问以及不安全调用。

    :param source: Jinja2 模板文本
    :param context: 可选的模板变量映射；为 None 时仅使用关键字参数
    :param kwargs: 额外传入模板的关键字变量
    :return: 渲染生成的字符串结果
    :raises SecurityError: 模板访问了不安全属性或触发了不安全调用
    """
    template = compile_sandboxed_template(source)
    if context is None:
        return template.render(**kwargs)
    return template.render(context, **kwargs)
