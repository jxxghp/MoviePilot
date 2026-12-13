"""
插件 SDK get_data_path 路径安全回归测试（#7861）。
"""

from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from app.runtime.extensions.plugin import datadir
from app.sdk.plugin.base import _PluginBase


class _DummyPlugin(_PluginBase):
    """
    用于验证 get_data_path 行为的最小插件桩类。
    """

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        return None

    def get_state(self) -> bool:
        return False

    def get_api(self) -> list:
        return []

    def get_form(self) -> tuple:
        return [], {}

    def get_page(self) -> list:
        return []

    def stop_service(self) -> None:
        return None


def test_get_data_path_creates_directory_under_plugin_data_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    合法 plugin_id 与默认类名均在插件数据根目录下创建并返回单层子目录。
    """
    data_root = tmp_path / "plugins"
    monkeypatch.setattr(datadir, "plugin_data_root", lambda: data_root)
    plugin = _DummyPlugin()

    default_dir = plugin.get_data_path()
    explicit_dir = plugin.get_data_path("DemoPlugin")

    assert default_dir == data_root / "_DummyPlugin"
    assert explicit_dir == data_root / "DemoPlugin"
    assert default_dir.is_dir()
    assert explicit_dir.is_dir()


@pytest.mark.parametrize(
    "bad_plugin_id",
    [".", "..", "../outside", "a/b", "a\\b", "/tmp/outside", "C:\\outside"],
)
def test_get_data_path_rejects_traversal_and_unsafe_plugin_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_plugin_id: str
) -> None:
    """
    越界路径、多级路径与绝对路径必须被拒绝，且不得在数据根外创建任何目录。
    """
    data_root = tmp_path / "plugins"
    monkeypatch.setattr(datadir, "plugin_data_root", lambda: data_root)
    plugin = _DummyPlugin()

    with pytest.raises(ValueError):
        plugin.get_data_path(bad_plugin_id)

    assert not (tmp_path / "outside").exists()
    assert not data_root.exists()
