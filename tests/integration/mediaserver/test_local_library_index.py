"""
核验同一目录按用户授权、复用物理扫描、增量更新逻辑版本和挂载恢复。
"""

import json
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.system import locallibrary as files
from app.api.dependencies import locallibrary as library
from app.schemas.token import TokenPayload


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """
    模拟两个用户共享的物理挂载和分钟时间桶，退出时释放所有索引。

    :param tmp_path: 独立的配置与媒体目录
    :param monkeypatch: 仅替换被测模块的时钟与配置路径
    :return: 可推进的时钟、配置及两个成员
    """
    root = tmp_path.resolve() / "media"
    root.mkdir()
    config = tmp_path / "media-libraries.json"
    config.write_text(json.dumps([dict(id="shared", name="家庭", root=str(root), users=[1, 2])]))
    state = SimpleNamespace(root=root, config=config, minute=1,
                            first=TokenPayload(sub=1, username="one"), second=TokenPayload(sub=2, username="two"))
    clock = SimpleNamespace(monotonic=lambda: state.minute * 60)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "time", clock)
    monkeypatch.setattr(library, "time", clock)
    yield state
    files.scan.cache_clear()
    library._index.cache_clear()
    files._nfo.cache_clear()


def test_unchanged_directories_reuse_cards(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    分钟切换后只检查目录属性，一个目录完成整理时不再遍历其余目录下的文件。

    :param catalog: 测试媒体库
    :param monkeypatch: 统计实际枚举和卡片生成次数
    """
    readdir = Mock(wraps=files._read_directory)
    metadata = Mock(wraps=files.metadata)
    monkeypatch.setattr(files, "_read_directory", readdir)
    monkeypatch.setattr(files, "metadata", metadata)
    watched = catalog.root / "a"
    untouched = catalog.root / "b"
    watched.mkdir()
    untouched.mkdir()
    (watched / "First.mkv").touch()
    (untouched / "Second.mkv").touch()
    snapshot = library.LocalLibrary(catalog.first, history=False)
    assert len(snapshot.items) == 2
    assert readdir.call_count == 3
    assert metadata.call_count == 2
    readdir.reset_mock()
    metadata.reset_mock()
    catalog.minute += 1
    assert library.LocalLibrary(catalog.second, history=False).items == snapshot.items
    assert not readdir.called
    assert not metadata.called
    (watched / "First.720p.mkv").touch()
    catalog.minute += 1
    changed = library.LocalLibrary(catalog.first, history=False)
    assert sorted(map(len, changed.paths.values())) == [1, 2]
    assert sorted(map(len, snapshot.paths.values())) == [1, 1]
    assert readdir.call_count == 1 and readdir.call_args.args[0] == watched
    assert all(call.args[1].parent == watched for call in metadata.call_args_list)
    readdir.reset_mock()
    metadata.reset_mock()
    catalog.minute += files._CALIBRATION_MINUTES
    assert library.LocalLibrary(catalog.first, history=False).items == changed.items
    assert readdir.call_count == 3
    assert not metadata.called


def test_cross_directory_versions_and_episode_changes(catalog: SimpleNamespace) -> None:
    """
    跨目录合并同一集的多个版本，改名、删除后重新统计父项且不改变旧请求的结果。

    :param catalog: 测试媒体库
    """
    primary = catalog.root / "primary"
    alternate = catalog.root / "alternate"
    primary.mkdir()
    alternate.mkdir()
    first = primary / "Show.S01E01.1080p.mkv"
    extra = alternate / "Show.S01E01.720p.mkv"
    first.touch()
    extra.touch()
    initial = library.LocalLibrary(catalog.first, history=False)
    assert len(initial.items) == 3 and len(next(iter(initial.paths.values()))) == 2
    second = extra.rename(alternate / "Show.S02E02.mkv")
    catalog.minute += 1
    updated = library.LocalLibrary(catalog.first, history=False)
    series = next(item for item in updated.items.values() if item.item_type == "Series")
    assert series.season_count == 2 and series.child_count == 2
    assert initial.items[series.item_id].season_count == 1
    assert files.inventory(catalog.root) == tuple(sorted((first, second)))
    first.unlink()
    catalog.minute += 1
    last = library.LocalLibrary(catalog.second, history=False)
    assert last.items[series.item_id].season_count == 1
    assert len(last.items) == 3
    assert files.inventory(catalog.root) == (second,)
    second.unlink()
    catalog.minute += 1
    assert not library.LocalLibrary(catalog.first, history=False).items
    assert not files.inventory(catalog.root)


def test_mount_recovery_and_links(catalog: SimpleNamespace) -> None:
    """
    挂载消失、恢复和目录替换为软链接均应刷新可见条目，禁止读到库外文件。

    :param catalog: 测试媒体库
    """
    root = catalog.root
    shows = root / "shows"
    shows.mkdir()
    film = shows / "Movie.mp4"
    film.touch()
    hidden = root / ".partial"
    hidden.mkdir()
    (hidden / "unfinished.mkv").touch()
    original = library.LocalLibrary(catalog.first, history=False)
    assert files.inventory(root) == (film,)
    offline = root.rename(root.with_name("offline"))
    catalog.minute += 1
    assert not library.LocalLibrary(catalog.first, history=False).items
    offline.rename(root)
    catalog.minute += 1
    assert library.LocalLibrary(catalog.first, history=False).items == original.items
    outside = shows.rename(root.parent / "private")
    shows.symlink_to(outside, target_is_directory=True)
    catalog.minute += 1
    assert not library.LocalLibrary(catalog.first, history=False).items
    assert not files.inventory(root)
    shows.unlink()
    outside.rename(root / "renamed")
    catalog.minute += 1
    restored = library.LocalLibrary(catalog.first, history=False)
    assert restored.items == original.items and restored.paths != original.paths


def test_shared_root_and_reauthorization(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    相同挂载只扫描一次，不同库标识隔离版本，撤权立即生效。

    :param catalog: 测试媒体库
    :param monkeypatch: 统计物理目录枚举次数
    """
    readdir = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", readdir)
    (catalog.root / "Movie.mp4").touch()
    catalog.config.write_text(json.dumps([
        dict(id="first", name="一", root=str(catalog.root), users=[1]),
        dict(id="second", name="二", root=str(catalog.root), users=[2]),
    ]))
    first = library.LocalLibrary(catalog.first, history=False)
    second = library.LocalLibrary(catalog.second, history=False)
    assert readdir.call_count == 1
    assert len(first.items) == len(second.items) == 1
    assert first.paths.keys().isdisjoint(second.paths)
    assert next(iter(first.paths.values())).keys().isdisjoint(next(iter(second.paths.values())))
    catalog.config.write_text("[]")
    assert not library.LocalLibrary(catalog.first, history=False).items


def test_calibration_and_parent_art(catalog: SimpleNamespace) -> None:
    """
    目录时间未变化的原地元数据更新通过校准可见，父目录海报变化则即时更新子项。

    :param catalog: 测试媒体库
    """
    season = catalog.root / "Season 1"
    season.mkdir()
    (season / "Show.S01E02.mkv").touch()
    nfo = season / "Show.S01E02.nfo"
    nfo.write_text("<episode><title>旧标题</title></episode>")
    original = library.LocalLibrary(catalog.first, history=False)
    episode_id = next(iter(original.paths))
    assert original.items[episode_id].title == "旧标题"
    poster = catalog.root / "poster.jpg"
    poster.touch()
    catalog.minute += 1
    assert len(library.LocalLibrary(catalog.first, history=False).art) == 2
    poster.unlink()
    catalog.minute += 1
    assert not library.LocalLibrary(catalog.first, history=False).art
    previous = nfo.stat()
    nfo.write_text("<episode><title>已经更新</title></episode>")
    os.utime(nfo, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    catalog.minute += files._CALIBRATION_MINUTES
    updated = library.LocalLibrary(catalog.second, history=False)
    assert updated.items[episode_id].title == "已经更新"
    assert original.items[episode_id].title == "旧标题"
