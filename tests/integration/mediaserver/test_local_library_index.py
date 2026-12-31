"""
核验同一目录按用户授权、复用物理扫描、增量更新逻辑版本和挂载恢复。
"""

import json
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.system import locallibrary as files
from app.modules.localmedia import library
from app.schemas.token import TokenPayload


@pytest.mark.parametrize("storage", ["local", "smb-fixture"])
def test_directory_fingerprint_matches_committed_format(tmp_path: Path, storage: str) -> None:
    """
    逐目录计算沿用旧版本字节，包括空库、顺序、特殊字符和远端 NFO 内容。
    """
    folder = files.LocalFolder(id="fixture", name="样本", root=tmp_path, storage=storage, merge_group="fixture-group")
    stamp = (1, 2, 3, 4, 5)
    entries = {
        tmp_path / "z": files.DirectorySnapshot(stamp, (), {tmp_path / "z" / "样片.mkv": 17}, {}, {}),
        tmp_path / "a": files.DirectorySnapshot(stamp, (), {tmp_path / "a" / "Z.mkv": 1, tmp_path / "a" / "A.mkv": 2},
                                               {"Z.nfo": stamp, "A.nfo": stamp}, {"A.nfo": {"title": '甲"乙'}}),
    }
    for directories in ({}, entries):
        ordered = sorted(directories.items())
        content = [(str(path), entry.stamp, sorted((p.name, mtime) for p, mtime in entry.videos.items()),
                    sorted(entry.sidecars.items())) for path, entry in ordered]
        for music in (False, True):
            prefix = ("page-v2" if storage == "local" else "page-v3", music, folder.root_key(), folder.merge_group)
            metadata = () if storage == "local" else ([(str(path), entry.metadata) for path, entry in ordered],)
            assert files.directory_fingerprint(folder, directories, music=music) == files.identity(*prefix, content, *metadata)
    changed = dict(entries)
    changed[tmp_path / "a"] = replace(entries[tmp_path / "a"], metadata={"A.nfo": {"title": "新"}})
    assert (files.directory_fingerprint(folder, entries, music=True) ==
            files.directory_fingerprint(folder, changed, music=True)) == (storage == "local")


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


def test_paged_cards_reuse_reverse_alias_lookup(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    多次读取同一页时复用同代的旧编号查询，不能重复遍历分库的完整别名表。
    """
    (catalog.root / "Show.S01E01.mkv").touch()
    view = library.LocalLibrary(catalog.first, history=False)
    _, snapshot = view._snapshots[0]
    pages = snapshot.pages
    assert pages is not None
    episode = next(item for item in snapshot.items.values() if item.item_type == "Episode")
    # 包含一个有效旧编号及一个与其他当前条目撞名的旧编号。
    series = next(item for item in snapshot.items.values() if item.item_type == "Series")
    aliases = Mock(wraps={"legacy-episode": episode.item_id, series.item_id: episode.item_id})
    monkeypatch.setattr(pages, "aliases", aliases)
    # 条目定位依赖原别名映射的 get，反向查询只应枚举一次 items。
    keys = (episode.item_id,)
    before = pages.read(keys)
    after = pages.read(keys)
    assert before is not None and after is not None and before.previous == after.previous
    assert after.previous[episode.item_id] == ["legacy-episode"]
    aliases.items.assert_called_once_with()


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
    assert len(library.LocalLibrary(catalog.first, history=False).art) == 3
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


def test_large_library_cache_and_forced_refresh(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """进程重启后复用有效快照，损坏缓存重新枚举，管理员强制刷新可获取原地更新。"""
    monkeypatch.setattr(files, "_LARGE_TREE", 1)
    (catalog.root / "A.mp4").touch()
    nfo = catalog.root / "A.nfo"
    nfo.write_text("<movie><title>旧</title><mpaa>R</mpaa></movie>")
    first = library.LocalLibrary(catalog.first, history=False)
    directory_cache = files._cache_file(catalog.root, "directories-v1")
    assert directory_cache.is_file()
    assert "mpaa" not in files._cache_file(catalog.root, "nfo-v1").read_text()
    files.scan.cache_clear()
    files._nfo.cache_clear()
    library._index.cache_clear()
    read = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", read)
    assert library.LocalLibrary(catalog.second, history=False).items == first.items
    assert not read.called
    data = json.loads(directory_cache.read_bytes())
    data[files.identity(str(catalog.root))][2]["../escape.mkv"] = 0
    directory_cache.write_text(json.dumps(data))
    files.scan.cache_clear()
    assert library.LocalLibrary(catalog.first, history=False).items == first.items
    assert read.call_count == 1
    nfo.write_text("<movie><title>新标题</title></movie>")
    settings = files.library_settings({})
    files.library_settings({}, files.LibraryChange(action="refresh", revision=settings.revision))
    updated = library.LocalLibrary(catalog.first, history=False)
    assert [item.title for item in updated.items.values()] == ["新标题"]


def test_disc_and_show_sidecars(catalog: SimpleNamespace) -> None:
    """只展示一张蓝光主片卡片，季海报、整剧海报和剧名取自对应目录。"""
    disc = catalog.root / "电影 (2025)"
    clip = disc / "BDMV" / "STREAM"
    clip.mkdir(parents=True)
    (clip / "00001.m2ts").write_bytes(b"1")
    (clip / "00002.m2ts").write_bytes(b"main")
    (disc / "poster.jpg").touch()
    (disc / "movie.nfo").write_text("<movie><title>蓝光电影</title></movie>")
    show = catalog.root / "TV"
    season = show / "Season 1"
    season.mkdir(parents=True)
    (season / "Original.S01E01.mp4").touch()
    (show / "tvshow.nfo").write_text("<tvshow><title>本地剧名</title><year>2025</year></tvshow>")
    (show / "poster.jpg").touch()
    (show / "season01-poster.jpg").touch()
    view = library.LocalLibrary(catalog.first, history=False)
    items = {item.item_type: item for item in view.items.values()}
    assert len(view.items) == 4
    movie = items["Movie"]
    assert movie.title == "蓝光电影" and view.art[movie.item_id] == disc / "poster.jpg"
    assert list(view.paths[movie.item_id].values()) == [clip / "00002.m2ts"]
    assert items["Series"].title == "本地剧名" and str(items["Series"].year) == "2025"
    assert view.art[items["Series"].item_id] == show / "poster.jpg"
    assert view.art[items["Season"].item_id] == show / "season01-poster.jpg"


@pytest.mark.parametrize("restart", [False, True])
def test_empty_replacement_does_not_confirm_deletion(catalog: SimpleNamespace, restart: bool) -> None:
    """
    原路径卸载后剩下的是另一个空目录。热扫描与冷启动都应保留原索引，原卷清空才允许清理。
    """
    root = catalog.root
    film = root / "Feature.mp4"
    film.touch()
    tree = files.scan(root)
    tree.refresh()
    assert tree.confirmed() and tree.inventory(catalog.minute) == (film,)
    original = root.rename(root.with_name("offline"))
    root.mkdir()
    if restart:
        files.scan.cache_clear()
        tree = files.scan(root)
    tree.refresh(calibrate=True)
    assert not tree.confirmed()
    assert not tree.inventory(catalog.minute)
    root.rmdir()
    original.rename(root)
    tree.refresh()
    assert tree.confirmed() and tree.inventory(catalog.minute) == (film,)
    film.unlink()
    tree.refresh()
    assert tree.confirmed() and not tree.inventory(catalog.minute)


def test_mount_shadow_and_changed_root_before_publish(catalog: SimpleNamespace,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """
    卸载点下露出的其他文件不属于原库，扫描结束后发生的根目录改动也不能确认发布。
    """
    root = catalog.root
    (root / "Movie.mp4").touch()
    monkeypatch.setattr(Path, "is_mount", lambda path: path == root)
    tree = files.scan(root)
    tree.refresh()
    assert tree.confirmed()
    (root / "Other.mkv").touch()
    assert not tree.confirmed()
    monkeypatch.setattr(Path, "is_mount", lambda _path: False)
    tree.refresh()
    assert not tree.confirmed() and not tree.inventory(catalog.minute)


def test_large_library_uses_one_readonly_card_until_scheduled_refresh(catalog: SimpleNamespace,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """大库常规浏览不另起扫描，后台复用叶节点，成员进度与详情不能污染只读卡片。"""
    monkeypatch.setattr(files, "_LARGE_TREE", 1)
    (catalog.root / "Film.mp4").touch()
    (catalog.root / "poster.jpg").touch()
    folders = files.folders(1)
    view = library.LocalLibrary(None, history=False, _job_folders=folders)
    key, = view.items
    snapshot = view._snapshots[0][1]
    assert snapshot.items[key] is view.items[key] and view.items[key].poster
    read = Mock(wraps=files._directory_snapshot)
    monkeypatch.setattr(files, "_directory_snapshot", read)
    catalog.minute += files._CALIBRATION_MINUTES + 1
    member = library.LocalLibrary(catalog.first, history=False)
    member.items[key].played = True
    assert not view.items[key].played and not read.called
    files.scan(catalog.root).refresh(calibrate=True)
    assert read.call_count == 1


@pytest.fixture
def unavailable_redis(monkeypatch: pytest.MonkeyPatch, compose_cache_backend) -> Mock:
    """
    配置宿主使用 Redis，并监测所有误入 Redis 的索引请求。
    """
    from app.adapters.cache.redis import RedisBackend

    failed = Mock(side_effect=OSError("redis unavailable"))
    compose_cache_backend("redis")
    monkeypatch.setattr(RedisBackend, "store", failed)
    monkeypatch.setattr(RedisBackend, "get", failed)
    return failed


def test_index_uses_file_cache_with_redis_unavailable(catalog: SimpleNamespace, unavailable_redis: Mock,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Redis 配置生效时索引仍使用持久卷，重启复用 NFO，回收文件后重新扫描且保留撤权语义。
    """
    (catalog.root / "A.mp4").touch()
    (catalog.root / "A.nfo").write_text("<movie><title>合成影片</title><mpaa>R</mpaa></movie>")
    key, = library.LocalLibrary(catalog.first, history=False).items
    directories = files._cache_file(catalog.root, "directories-v1")
    assert directories.exists() and files._cache_file(catalog.root, "nfo-v1").exists()
    assert files._cache_file(catalog.root, "mount-v1").exists()
    files.scan.cache_clear()
    library._index.cache_clear()
    files._nfo.cache_clear()
    listing = Mock(wraps=files._read_directory)
    parsing = Mock(wraps=files._parse_nfo)
    monkeypatch.setattr(files, "_read_directory", listing)
    monkeypatch.setattr(files, "_parse_nfo", parsing)
    assert library.LocalLibrary(catalog.second, history=False).items[key].title == "合成影片"
    assert not listing.called and not parsing.called
    for cached in directories.parent.iterdir():
        if cached != files._cache_file(catalog.root, "mount-v1"):
            cached.unlink()
    assert library.LocalLibrary(catalog.first, key, history=False).items[key].title == "合成影片"
    assert listing.called and parsing.called
    catalog.config.write_text("[]")
    assert not library.LocalLibrary(catalog.first, history=False).items
    unavailable_redis.assert_not_called()


def test_local_cache_retains_previous_bytes_on_write_failure(catalog: SimpleNamespace,
                                                           unavailable_redis: Mock,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """
    磁盘写失败保留上一代，错误摘要不能以已发布内容供后续查询。
    """
    import hashlib

    from app.adapters.cache.backends import FileBackend

    cache = files.index_cache(catalog.root, "fixture")
    initial = os.urandom(340)
    digest = hashlib.sha256(initial).digest()
    assert cache.write(initial) and cache.verified(digest) == initial
    with monkeypatch.context() as patch:
        patch.setattr(FileBackend, "set", Mock(side_effect=OSError("write failed")))
        assert not cache.write(b"changed") and cache.verified(digest) == initial
    assert cache.write(initial[:-1]) and cache.verified(digest) is None
    unavailable_redis.assert_not_called()


@pytest.mark.parametrize("redis", [False, True])
def test_index_cache_only_reads_requested_blocks(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                                 request, redis: bool) -> None:
    """
    核对冷请求、连续翻页、单个资源加载、内存释放和损坏重建，不能在进程中常驻整库卡片。
    """
    import gc
    from weakref import ref

    if redis:
        request.getfixturevalue("unavailable_redis")
    monkeypatch.setattr(library, "_CARD_BLOCK", 2)
    for number in range(9):
        (catalog.root / f"Movie{number}.mp4").touch()
    view = library.LocalLibrary(catalog.first, history=False)
    key = next(iter(view.items))
    original = view.items[key].title
    view.items[key].played = True
    pointer = ref(view._snapshots[0][1])
    del view
    gc.collect()
    assert pointer() is None and files.scan(catalog.root)._state._pending is None
    requested = []
    read = library.IndexCache.read

    def track(cache):
        """
        在存取层记录一次请求实际访问的分块。
        """
        requested.append(cache)
        return read(cache)

    monkeypatch.setattr(library.IndexCache, "read", track)
    detail = library.LocalLibrary(catalog.second, key, history=False)
    assert len(requested) == 1 and len(detail.items) == 1 and not detail.items[key].played
    assert detail.items[key].title == original
    requested.clear()
    monkeypatch.setattr(library.WatchHistory, "read_many", lambda *_: {})
    paged = library.LocalLibrary(catalog.second, history=False, page_reader=lambda _: ([key], 9))
    assert not requested
    page = paged.browse_items(start_index=0, limit=1)
    assert page.total_count == 9 and len(requested) == 1 and page.items[0].title == original
    assert requested[0].write(b"[]")
    assert library.LocalLibrary(catalog.second, key, history=False).items[key].title == original


def test_remote_directory_point_read_and_publication(catalog: SimpleNamespace,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """
    旧目录可按路径读取。迁移后点读只打开目标块，未提交的变更和丢失分块均不能授权 STRM。
    """
    root = catalog.root
    stamp = (0, 1, 2, 3, 4)
    branches = tuple(root / f"folder-{i}" for i in range(64))
    target = branches[-1]
    clip = target / "Film.mp4"
    entries = {path: files.DirectorySnapshot(stamp, (), {path / "Film.mp4": 2},
                                             {"Film.zh.srt": stamp}, {"Film.nfo": {"title": "测试"}})
               for path in branches}
    entries[root] = files.DirectorySnapshot(stamp, branches, {}, {}, {})
    legacy = files._DirectoryState(root, "fixture")
    legacy.publish(entries)
    legacy.release()
    state = files._DirectoryState(root, "fixture", partitioned=True)
    state.resume(legacy.checkpoint())
    assert state.select({target}) == {target: entries[target]}
    assert state.select(set(branches[::8])) == {key: entries[key] for key in branches[::8]}

    candidate = state.stage()
    candidate.publish(entries)
    candidate.release()
    cold = files._DirectoryState(root, "fixture", partitioned=True)
    cold.resume(candidate.checkpoint())
    restored = cold.restore()
    assert restored == entries
    read = Mock(wraps=files.IndexCache.read)
    monkeypatch.setattr(files.IndexCache, "read", lambda cache: read(cache))
    folder = files.LocalFolder(id="remote", name="测试", root=root, storage="nas", storage_type="smb")
    monkeypatch.setattr(files, "folder_tree", lambda _: cold)
    assert files.storage_contains(folder, clip)
    assert read.call_count == 1
    assert not files.storage_contains(folder, target / "missing.mp4")
    assert not files.storage_contains(folder, root / ".." / "unexpected.mp4")
    assert files.storage_sidecars(folder, clip) == [target / "Film.zh.srt"]
    changed = {**entries, target: files.DirectorySnapshot(stamp, (), {}, {}, {})}
    pending = cold.stage()
    pending.publish(changed)
    pending.release()
    assert files.storage_contains(folder, clip)
    assert pending.select({target}) == {target: changed[target]}
    prefix = files.identity(str(target))[:2]
    slot, _ = cold._parts[prefix]
    assert cold._part(prefix, slot).write(b"{}")
    assert not files.storage_contains(folder, clip)
    assert not files.storage_sidecars(folder, clip)


def test_prepare_folders_logs_warning_on_oserror(catalog: SimpleNamespace,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """
    分库扫描失败时输出可定位的告警，避免记录根目录和错误中的临时签名地址。

    :param catalog: 隔离的媒体目录和成员配置
    :param monkeypatch: 模拟远端故障并捕获告警
    """
    warning = Mock()
    monkeypatch.setattr(library, "logger", SimpleNamespace(warning=warning))
    error = OSError("https://cdn.example/movie.nfo?token=secret")
    monkeypatch.setattr(files, "folder_tree", Mock(side_effect=error))
    folder = files.LocalFolder(id="u115-movies", name="115电影", root=catalog.root, storage="cloud", storage_type="u115")
    scope = library.MediaLibraryScope(member=catalog.first, background=False, refresh=True)
    session = library.LocalCatalog(scope)
    session.folders = [folder]

    assert session._prepare_folders() == []
    warning.assert_called_once()
    message, *args = warning.call_args.args
    logged = message % tuple(args)
    assert folder.id in logged and "OSError" in logged and "u115" in args
    assert "secret" not in logged and str(folder.root) not in logged


def test_publication_streams_verified_directory_parts(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    已落盘的分块逐块交给发布器，首条可用时不能已解码整个分库。缺块或目录总数异常必须拒绝提交。
    """
    root = catalog.root
    tree = files.StorageTree(files.StorageDirectory("nas", "smb", root))
    state = tree._state
    paths = tuple(root / f"folder-{number}" for number in range(128))
    stamp = (0, 1, 2, 3, 4)
    entries = {path: files.DirectorySnapshot(stamp, (), {}, {}, {}) for path in paths}
    entries[root] = files.DirectorySnapshot(stamp, paths, {}, {}, {})
    state.publish(entries)
    state.release()
    read = Mock(wraps=state._part)
    monkeypatch.setattr(state, "_part", read)
    monkeypatch.setattr(state, "restore", Mock(side_effect=AssertionError("不应恢复整库目录")))
    rows = tree.publication_directories()
    first = next(rows)
    assert read.call_count == 1
    assert dict([first, *rows]) == entries
    assert read.call_count == len(state._parts) > 1
    state.count += 1
    with pytest.raises(OSError, match="不完整"):
        list(tree.publication_directories())
    state.count -= 1
    prefix, (slot, _) = next(reversed(state._parts.items()))
    assert state._part(prefix, slot).write(b"{}")
    with pytest.raises(OSError, match="不可用"):
        list(tree.publication_directories())


def test_incremental_directory_parts_match_full_publication(catalog: SimpleNamespace,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """
    增量发布仅编码变更所在分块，删除、同块冲突和未变化块损坏时仍与全量一致。

    :param catalog: 隔离的媒体根目录
    :param monkeypatch: 统计实际编码行数
    """
    root = catalog.root
    stamp = (0, 1, 2, 3, 4)
    paths = tuple(root / str(i) for i in range(600))
    rows = {p: files.DirectorySnapshot(stamp, (), {p / "a.mp4": 1}, {}, {}) for p in paths}
    rows[root] = files.DirectorySnapshot(stamp, paths, {}, {}, {})
    state = files._DirectoryState(root, "parts", partitioned=True)
    state.publish(rows)
    state.release()
    encode = Mock(wraps=files._DirectoryState._row)
    monkeypatch.setattr(files._DirectoryState, "_row", staticmethod(encode))
    candidate = state.stage()
    candidate.publish(rows, changed=frozenset())
    assert candidate.version is state.version and not encode.called
    removed, updated = paths[:2]
    new = rows.copy()
    del new[removed]
    new[updated] = replace(new[updated], videos={updated / "b.mp4": 2})
    new[root] = replace(new[root], children=paths[1:])
    changed = frozenset({root, removed, updated})
    prefixes = {files.identity(str(path))[:2] for path in changed}
    candidate = state.stage()
    candidate.publish(new, changed=changed)
    assert encode.call_count == sum(files.identity(str(path))[:2] in prefixes for path in new)
    candidate.release()
    assert state.restore() == rows and candidate.restore() == new
    full = files._DirectoryState(root, "full", partitioned=True)
    full.publish(new)
    assert full.checkpoint()["digest"] == candidate.checkpoint()["digest"]
    prefix, slot, _ = next(part for part in candidate.checkpoint()["parts"] if part[0] not in prefixes)
    assert candidate._part(prefix, slot).write(b"{}")
    repaired = candidate.stage()
    repaired.publish(new, changed=frozenset())
    repaired.release()
    assert repaired.restore() == new


def test_catalog_summary_shares_only_equal_values(catalog: SimpleNamespace) -> None:
    """
    同代查询行复用定位表和季、剧编号，标题、顺序和卡片取值与直接读取保持一致。

    :param catalog: 隔离的分库和成员
    """
    for episode in (1, 2):
        (catalog.root / f"Example.S01E0{episode}.mkv").touch()
    view = library.LocalLibrary(catalog.first, history=False)
    _, snapshot = view._snapshots[0]
    pages = snapshot.pages
    assert pages is not None
    summary = pages.summary()
    assert summary is not None and pages.summary() is summary
    first, second = [row for row in summary.rows.values() if row.kind == "Episode"]
    assert first.parent is second.parent and first.series is second.series
    assert first.key is next(key for key in pages._lookup if key == first.key)
    assert {first.episode, second.episode} == {1, 2}
    for row in (first, second):
        card = snapshot.items[row.key].model_dump(mode="json", exclude_defaults=True)
        assert library._CatalogRow.from_card(card, row.updated) == row


def test_artwork_queue_releases_only_after_writing(monkeypatch, tmp_path) -> None:
    """
    新一代覆盖旧预热任务。多个分库共享一次回收，命中缓存时不触发全局回收。
    """
    from app.startup.composition import localindex

    release = Mock()
    generate = Mock(side_effect=[2, 3, 0])
    submit = Mock()
    monkeypatch.setattr(localindex, "release_task_memory", release)
    monkeypatch.setattr(localindex.locallibrary, "warm_artwork", generate)
    monkeypatch.setattr(localindex, "_artwork_pending", {})
    monkeypatch.setattr(localindex, "_artwork_active", False)
    monkeypatch.setattr(localindex, "is_local_scan_stopped", lambda: False)
    monkeypatch.setattr(localindex, "ThreadHelper", lambda: SimpleNamespace(submit=submit))
    folders = [files.LocalFolder(id=key, name=key, root=tmp_path / key) for key in ("a", "b")]
    receipts = {row.id: {"directories": {}} for row in folders}
    localindex._queue_artwork(folders, receipts, "old")
    localindex._queue_artwork(folders, receipts, "latest")
    submit.assert_called_once()
    submit.call_args.args[0]()
    assert [call.args[2] for call in generate.call_args_list] == ["latest", "latest"]
    release.assert_called_once()
    localindex._queue_artwork(folders[:1], receipts, "unchanged")
    submit.call_args.args[0]()
    assert generate.call_count == 3
    release.assert_called_once()
