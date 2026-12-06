"""
插件图标到通知来源图标引用的转换规则。
"""

import pytest

from app.domain.plugin import plugin_notification_icon_reference


@pytest.mark.parametrize(("plugin_icon", "expected"), [
    ("signin.png", "plugin:signin.png"),
    ("  signin.png  ", "plugin:signin.png"),
    ("./plugin_icon/signin.png", "plugin:signin.png"),
    ("https://icons.test/custom.png", "https://icons.test/custom.png"),
    ("HTTP://icons.test/custom.png", "HTTP://icons.test/custom.png"),
    ("", None),
    (None, None),
])
def test_plugin_icon_becomes_client_resolvable_reference(plugin_icon, expected) -> None:
    """
    文件名只保留末段并加 plugin: 前缀，HTTP(S) 地址原样保留，未声明图标时没有引用。
    """
    assert plugin_notification_icon_reference(plugin_icon) == expected
