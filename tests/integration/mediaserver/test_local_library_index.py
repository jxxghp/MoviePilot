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
from app.modules.localmedia import library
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
def index_redis(monkeypatch: pytest.MonkeyPatch, compose_cache_backend) -> dict[str, object]:
    """
    使用宿主实际缓存路由，仅替换 Redis 的最终读写，不访问用户实例。

    :param monkeypatch: 临时替换连接方法
    :param compose_cache_backend: 测试完成后恢复宿主缓存选择
    :return: 记录索引各分块和发布清单的键空间
    """
    from app.adapters.cache.redis import RedisBackend

    values: dict[str, object] = {}

    def store(_self, key, value, *, ttl, region):
        """
        确保每次写入都带有效期，并且只写入独立区域。
        """
        assert region == "local-media" and 0 < ttl <= 48 * 3600
        values[key] = value

    compose_cache_backend("redis")
    monkeypatch.setattr(RedisBackend, "store", store)
    monkeypatch.setattr(RedisBackend, "get", lambda _self, key, **_kwargs: values.get(key))
    return values


def test_index_redis_cache_cold_read_and_eviction(catalog: SimpleNamespace, index_redis: dict,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """
    使用 Redis 时本地仅保留挂载保护。重启可以复用目录和 NFO，缓存淘汰或不可用时重建。
    """
    from app.adapters.cache.redis import RedisBackend

    (catalog.root / "A.mp4").touch()
    (catalog.root / "A.nfo").write_text("<movie><title>合成影片</title><mpaa>R</mpaa></movie>")
    key, = library.LocalLibrary(catalog.first, history=False).items
    assert len(index_redis) >= 6 and str(catalog.root) not in str(index_redis)
    assert not files._cache_file(catalog.root, "directories-v1").exists()
    assert not files._cache_file(catalog.root, "nfo-v1").exists()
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
    index_redis.clear()
    assert library.LocalLibrary(catalog.first, key, history=False).items[key].title == "合成影片"
    assert listing.called and parsing.called
    monkeypatch.setattr(RedisBackend, "store", Mock(side_effect=OSError("offline")))
    monkeypatch.setattr(RedisBackend, "get", Mock(side_effect=OSError("offline")))
    assert library.LocalLibrary(catalog.second, history=False).items[key].title == "合成影片"
    assert not files._cache_file(catalog.root, "directories-v1").exists()
    catalog.config.write_text("[]")
    assert not library.LocalLibrary(catalog.first, history=False).items


def test_redis_only_renews_confirmed_scan_blocks(catalog: SimpleNamespace, index_redis: dict,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """
    兼容旧清单。普通浏览和错误摘要都不改写 Redis，定时检查只给已过半程的有效块续期。
    """
    import hashlib

    from app.adapters.cache import localmedia

    cache = files.index_cache(catalog.root, "renew")
    clock = SimpleNamespace(time=lambda: catalog.minute * 60)
    monkeypatch.setattr(localmedia, "time", clock)
    data = b"catalog"
    digest = hashlib.sha256(data).digest()
    assert cache.write(data)
    key, = [key for key, value in index_redis.items() if isinstance(value, list)]
    assert index_redis[key][-1] == 60
    catalog.minute += 24 * 60
    assert cache.verified(digest) == data and cache.verified(b"invalid", renew=True) is None
    assert index_redis[key][-1] == 60
    assert cache.verified(digest, renew=True) == data and index_redis[key][-1] == clock.time()
    before = index_redis[key]
    catalog.minute += 1
    assert cache.verified(digest, renew=True) == data and index_redis[key] is before
    index_redis[key] = before[:2]
    assert cache.verified(digest, renew=True) == data and index_redis[key][-1] == clock.time()


def test_incomplete_redis_blocks_never_replace_confirmed_index(catalog: SimpleNamespace, index_redis: dict,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """
    断写不覆盖上代清单，丢失部分数据、顺序错乱和截断内容都视为缓存未命中。
    """
    from app.adapters.cache import localmedia
    from app.adapters.cache.redis import RedisBackend

    cache = files.index_cache(catalog.root, "fixture")
    monkeypatch.setattr(localmedia, "_BLOCK", 48)
    initial = os.urandom(340)
    assert cache.write(initial) and cache.read() == initial
    with monkeypatch.context() as patch:
        patch.setattr(RedisBackend, "store", Mock(side_effect=OSError))
        assert not cache.write(b"changed") and cache.read() == initial
    key = next(k for k in index_redis if k.endswith(".1"))
    value = index_redis.pop(key)
    assert cache.read() is None
    index_redis[key] = "broken"
    assert cache.read() is None
    index_redis[key] = value
    assert cache.read() == initial


@pytest.mark.parametrize("redis", [False, True])
def test_index_cache_only_reads_requested_blocks(catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                                 request, redis: bool) -> None:
    """
    核对冷请求、连续翻页、单个资源加载、内存释放和损坏重建，不能在进程中常驻整库卡片。
    """
    import gc
    from weakref import ref

    if redis:
        request.getfixturevalue("index_redis")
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
