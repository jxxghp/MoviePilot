"""验证测试替身在异常退出和跨测试清理时不会污染其他模块。"""

from types import ModuleType, SimpleNamespace

import pytest

from app.testing import stub


def test_stub_modules_restores_originals_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """异常退出后恢复已有模块，并移除临时替身和原值为空的条目。"""
    original = ModuleType("app")
    modules = {"app": original, "app.empty": None}
    monkeypatch.setattr(stub, "sys", SimpleNamespace(modules=modules))
    replacements = {name: ModuleType(name) for name in ("app", "app.empty", "app.new")}
    with pytest.raises(RuntimeError, match="abort"):
        with stub.stub_modules(replacements):
            assert modules == replacements
            nested = ModuleType("app")
            with stub.stub_modules({"app": nested}):
                assert modules["app"] is nested
            assert modules == replacements
            raise RuntimeError("abort")
    assert modules == {"app": original}


@pytest.mark.parametrize("prefix", ["app.", None])
def test_module_snapshot_restores_only_selected_scope(monkeypatch: pytest.MonkeyPatch, prefix: str | None) -> None:
    """还原删除、替换和新增的模块，按包名匹配时保留相似前缀的外部改动。"""
    original = {name: ModuleType(name) for name in ("app", "app.auth", "app.kept", "apple")}
    modules = original.copy()
    monkeypatch.setattr(stub, "sys", SimpleNamespace(modules=modules))
    snapshot = stub.snapshot_modules(prefix)
    assert ("apple" in snapshot) == (prefix is None)
    del modules["app"]
    modules["app.auth"] = ModuleType("app.auth")
    modules["app.temp"] = ModuleType("app.temp")
    other = modules["apple"] = ModuleType("apple")
    stub.restore_modules(snapshot, prefix)
    assert modules == (original if prefix is None else {**original, "apple": other})
