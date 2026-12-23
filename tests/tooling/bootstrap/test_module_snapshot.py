"""
验证宿主和插件测试共享的模块隔离边界。
"""

import sys
from types import ModuleType

import pytest

from app.testing.stub import restore_modules, snapshot_modules, stub_modules


@pytest.mark.parametrize("prefix", ["mp_fixture.", None])
def test_restore_reverts_imports_and_respects_package_boundary(monkeypatch, prefix):
    """
    插件导入失败后恢复父包与被替换的子模块，仅按完整包名清理新增项。
    """
    parent = ModuleType("mp_fixture")
    child = ModuleType("mp_fixture.child")
    sibling = ModuleType("mp_fixture_extra")
    monkeypatch.setitem(sys.modules, parent.__name__, parent)
    monkeypatch.setitem(sys.modules, child.__name__, child)
    snapshot = snapshot_modules(prefix)
    try:
        del sys.modules[parent.__name__]
        sys.modules[child.__name__] = ModuleType(child.__name__)
        monkeypatch.setitem(sys.modules, "mp_fixture.late", ModuleType("mp_fixture.late"))
        monkeypatch.setitem(sys.modules, sibling.__name__, sibling)
    finally:
        restore_modules(snapshot, prefix)

    assert sys.modules[parent.__name__] is parent
    assert sys.modules[child.__name__] is child
    assert "mp_fixture.late" not in sys.modules
    assert (sibling.__name__ in sys.modules) == (prefix is not None)


def test_failed_nested_import_restores_outer_stub():
    """
    嵌套导入失败不得覆盖外层桩，也不得在退出后污染其他插件用例。
    """
    name = "mp_nested_fixture"
    outer = ModuleType(name)
    with stub_modules({name: outer}):
        with pytest.raises(ImportError), stub_modules({name: ModuleType(name)}):
            raise ImportError(name)
        assert sys.modules[name] is outer
    assert name not in sys.modules
