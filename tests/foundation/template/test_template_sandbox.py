"""
验证基础层受限 Jinja2 模板沙箱的安全拦截与正常语法兼容。
"""

from typing import Any

import pytest
from jinja2 import Template
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment, unsafe

from app.foundation.template import compile_sandboxed_template, render_sandboxed_template

UNSAFE_TEMPLATES = [
    "{{ ''.__class__ }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ ().__class__.__bases__[0].__subclasses__() }}",
    "{{ lipsum.__globals__ }}",
    "{{ lipsum.__globals__['__builtins__'] }}",
    "{{ cycler.__init__.__globals__ }}",
    "{{ ''|attr('__class__') }}",
    "{{ '{0.__class__}'.format('') }}",
    "{{ ''['__class__'] }}",
    "{{ __meta__.__class__ }}",
    "{{ __meta__.__dict__ }}",
    "{{ __meta__._secret }}",
    "{{ ['']|map(attribute='__class__')|list }}",
]


class _SampleObject:
    """
    用于验证公开属性可读、私有属性与不安全方法受限的示例对象。
    """

    def __init__(self, title: str, secret: str) -> None:
        """
        保存公开与私有测试字段。

        :param title: 允许模板读取的公开标题
        :param secret: 不允许模板读取的私有字段
        """
        self.title = title
        self._secret = secret
        self.executed = False

    @unsafe
    def dangerous_action(self) -> str:
        """
        标记为不安全的示例方法，用于验证沙箱阻止其执行。

        :return: 若意外执行则返回标记文本
        """
        self.executed = True
        return "executed"


@pytest.mark.parametrize("template_source", UNSAFE_TEMPLATES)
def test_sandbox_rejects_internal_and_private_attribute_access(template_source: str) -> None:
    """
    验证沙箱对内部对象属性与私有属性访问均抛出 SecurityError。

    :param template_source: 包含不安全属性访问的 Jinja2 模板文本
    """
    sample = _SampleObject(title="示例", secret="hidden")
    with pytest.raises(SecurityError):
        render_sandboxed_template(template_source, {"__meta__": sample})


def test_sandbox_blocks_unsafe_callable_without_executing() -> None:
    """
    验证标记为不安全的可调用对象会被沙箱拦截且不会执行副作用。
    """
    sample = _SampleObject(title="示例", secret="hidden")
    with pytest.raises(SecurityError):
        render_sandboxed_template("{{ __meta__.dangerous_action() }}", {"__meta__": sample})
    assert not sample.executed


def test_sandbox_blocks_globals_probe_without_executing_side_effect() -> None:
    """
    验证通过函数 __globals__ 访问外部状态会被拒绝，且不会触发目标回调。
    """
    triggered = []

    def probe() -> str:
        """
        记录是否被模板意外调用的探针函数。

        :return: 探针返回值
        """
        triggered.append(True)
        return "ran"

    with pytest.raises(SecurityError):
        render_sandboxed_template("{{ probe.__globals__['triggered'].append(1) }}", {"probe": probe})
    assert not triggered


@pytest.mark.parametrize(
    ("template_source", "context"),
    [
        (
            "{{ title|replace(' ', '.') }}.{{ year }}",
            {"title": "The Matrix", "year": "1999"},
        ),
        (
            "{% for tag in tags %}[{{ tag|upper }}]{% if not loop.last %}-{% endif %}{% endfor %}",
            {"tags": ["hdr", "atmos"]},
        ),
        (
            "{{ __meta__.title }}{% if missing_var %}-{{ missing_var }}{% endif %}",
            {"__meta__": _SampleObject(title="公开标题", secret="hidden")},
        ),
        (
            "{{ missing_var|default('兜底') }}",
            {},
        ),
    ],
)
def test_sandbox_preserves_normal_template_rendering_parity(
    template_source: str,
    context: dict[str, Any],
) -> None:
    """
    验证过滤器、循环、条件及通过双下划线顶层变量读取公开属性与原生模板结果一致。

    :param template_source: 正常业务 Jinja2 模板文本
    :param context: 模板上下文变量字典
    """
    expected = Template(template_source).render(context)
    assert render_sandboxed_template(template_source, context) == expected


def test_compile_sandboxed_template_reuses_shared_environment() -> None:
    """
    验证重复编译模板复用同一个模块级 SandboxedEnvironment 实例。
    """
    first = compile_sandboxed_template("{{ a }}")
    second = compile_sandboxed_template("{{ b }}")

    assert isinstance(first.environment, SandboxedEnvironment)
    assert first.environment is second.environment
    assert first.render(a="x") == "x"
    assert second.render(b="y") == "y"
    assert render_sandboxed_template("{{ a }}-{{ b }}", a="x", b="y") == "x-y"
