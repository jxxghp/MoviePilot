"""
仅装载本地宿主模块的电影、缺集和媒体条目同步验收。下载器和外部媒体服务不参与。
"""

import json
from collections.abc import Iterator
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.system import locallibrary as files
from app.application import mediaserver, service
from app.chain.download.existence import DownloadExistenceOwner
from app.chain.mediaserver import MediaServerChain
from app.db.adapters.mediaserver import TransactionalMediaServerRepository
from app.db.base import Base
from app.db.models.mediaserver import LocalLibraryRevision, MediaServerItem
from app.domain.context import MediaInfo
from app.domain.meta.metavideo import MetaVideo
from app.domain.scraper import MediaScraperHelper
from app.modules.localmedia import LocalMediaModule, library
from app.runtime.config import settings
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource, MediaType


@pytest.fixture
def standalone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """
    使用空数据库、两份同名分库和独立模块目录，只有一位成员获得首个目录的授权。
    """
    from app.application import localrefresh

    # 本夹具独立装载模块，不能借用其他测试启动的宿主任务。异步场景各自装配和驱动队列。
    monkeypatch.setattr(localrefresh, "_queue", None)
    root = tmp_path.resolve() / "movies"
    shows = tmp_path.resolve() / "shows"
    root.mkdir()
    shows.mkdir()
    config = tmp_path / "media-libraries.json"
    config.write_text(json.dumps([
        dict(id="a", name="收藏", root=str(root), users=[7]),
        dict(id="b", name="收藏", root=str(shows), users=[8]),
    ]))
    (root / "Film.mp4").write_bytes(b"video")
    (root / "Film.nfo").write_text("<movie><title>电影甲</title><tmdbid>91</tmdbid><year>2024</year></movie>")
    (shows / "tvshow.nfo").write_text("<tvshow><title>连续剧乙</title><tmdbid>92</tmdbid></tvshow>")
    for number in (1, 3):
        (shows / f"Series.S01E{number:02d}.mp4").write_bytes(b"video")
    monkeypatch.setattr(settings, "LOCAL_EXISTS_SEARCH", False)
    module = LocalMediaModule()
    monkeypatch.setattr(files, "get_runtime_setting", lambda _key: tmp_path)
    monkeypatch.setattr(service, "_config_loader", lambda *_: [])
    monkeypatch.setattr(service, "_module_loader", lambda _kind: [module])
    dispatcher = ModuleInvocationDispatcher(
        module_catalog=SimpleNamespace(get_running_modules=lambda method: [module] if hasattr(module, method) else []),
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: {}),
        plugin_error_handler=Mock(), system_error_handler=Mock(), rate_limit_handler=Mock(),
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'standalone.db'}")
    sessions = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    chain = object.__new__(MediaServerChain)
    download = object.__new__(DownloadExistenceOwner)
    for owner in (chain, download):
        owner._module_dispatcher = dispatcher
        owner.media_server_repository = TransactionalMediaServerRepository(sessions)
    film = MediaInfo(type=MediaType.MOVIE, title="电影甲", year="2024", media_source=MediaSource.TMDB, media_id="91")
    tv = MediaInfo(type=MediaType.TV, title="连续剧乙", media_source=MediaSource.TMDB, media_id="92", seasons={1: [1, 2, 3]})
    yield SimpleNamespace(chain=chain, module=module, download=download, sessions=sessions, config=config,
                          root=root, shows=shows, film=film, tv=tv, dispatcher=dispatcher)
    engine.dispose()
    module.stop()
    files.scan.cache_clear()
    files._nfo.cache_clear()


def test_standalone_module_discovery_and_gaps(standalone: SimpleNamespace) -> None:
    """
    验证真实分发器上的模块发现、电影查重、系列季集及补缺，不使用文件管理查重。
    """
    state = standalone
    chain = state.chain
    assert not state.module.get_instances()
    assert not chain.librarys(library.SERVER)
    with mediaserver.media_library_scope(background=True):
        assert list(mediaserver.MediaServerHelper().get_services()) == [library.SERVER]
        assert [(row.id, row.item_count) for row in chain.librarys(library.SERVER)] == [("a", 1), ("b", 1)]
        assert chain.media_count(library.SERVER) == 2
        assert chain.items_count(library.SERVER, "b") == 1
        series, = chain.items(library.SERVER, "b")
        assert series.media_id == "92" and not series.path
        assert chain.iteminfo(library.SERVER, series.item_id).title == "连续剧乙"
        assert chain.episodes(library.SERVER, series.item_id)[0].episodes == [1, 3]
        assert set(chain.get_season_episode_ids(library.SERVER, series.item_id, 1)) == {1, 3}
        assert state.download.get_no_exists_info(MetaVideo("电影甲"), state.film) == (True, {})
        exists, missing = state.download.get_no_exists_info(MetaVideo("连续剧乙 S01"), state.tv,
                                                            raise_on_query_failure=True)
        assert not exists and missing["tmdb:92"][1].episodes == [2]
        state.film.media_id = "93"
        assert not chain.media_exists(state.film, itemid=series.item_id, server=library.SERVER)
    assert not chain.iteminfo(library.SERVER, series.item_id)
    assert not state.dispatcher._system_error_handler.called


@pytest.mark.parametrize("indexed", [False, True])
def test_member_chain_and_http_share_progress(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                              indexed: bool) -> None:
    """
    真实分发器和隔离数据库下，API、处理链共用成员权限及断点。乱序上报和撤权不能重写观看状态。
    """
    from fastapi import HTTPException

    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as endpoints
    from app.application import localwatch
    from app.application.security.userconfig import UserConfigurationService
    from app.db.adapters.configuration import TransactionalUserConfigurationRepository
    from app.db.adapters.localwatch import TransactionalWatchRepository
    from app.db.models.user import User
    from app.db.oper.userconfig import UserConfigOper
    from app.schemas.exception import BusinessRejectedError
    from app.schemas.mediaserver import MediaServerPlayedRequest, MediaServerProgressReportRequest

    state, chain, server = standalone, standalone.chain, library.SERVER
    watch_repository = TransactionalWatchRepository(state.sessions) if indexed else None
    if indexed:
        with state.sessions.begin() as session:
            session.add(User(id=7, name="alice"))
    monkeypatch.setattr(localwatch, "_repository", watch_repository)
    snapshot = object.__new__(UserConfigOper)
    snapshot.__init__()
    repository = TransactionalUserConfigurationRepository(state.sessions, snapshot, watch_repository=watch_repository)
    repository.load_snapshot()
    configuration = UserConfigurationService(repository)
    monkeypatch.setattr(localwatch, "get_configured_user_configuration", lambda: configuration)
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(endpoints, "MediaServerChain", lambda: chain)
    notify = Mock()
    monkeypatch.setattr(chain, "notify_local_playback", notify)
    user = TokenPayload(sub=7, username="alice")
    assert chain.sync_local() == (2, 0)
    page = endpoints.browse_library(server, userinfo=user, start_index=0, limit=2, favorite_service=None).data
    assert page.total_count == 1 and page.items[0].title == "电影甲"
    item_id = page.items[0].item_id
    view = chain.user_library(user, item_id)
    source = next(iter(view.paths[item_id]))
    session = view.history.begin(item_id, source)
    report = MediaServerProgressReportRequest(
        server=server, item_id=item_id, play_session_id=session, media_source_id=source,
        seq=2, position_ms=2100, duration_ms=8000,
    )
    assert endpoints.report_progress(report, user).data.reported
    assert mediaserver.current_library_scope() is None
    with mediaserver.media_library_scope(member=user):
        assert chain.browse_items(server, limit=2).items[0].resume_position_ms == 2100
        assert chain.playing(server)[0].item_id == item_id
        late = report.model_copy(update={"seq": 1, "position_ms": 100})
        assert not chain.report_progress_detail(**late.model_dump())["reported"]
        assert not chain.set_played(server, item_id, played=True, user_token="unrelated")
        assert chain.report_progress_detail(**report.model_copy(update={"seq": 3, "state": "stopped"}).model_dump())["reported"]
    assert not endpoints.report_progress(report, user).data.reported
    assert notify.call_count == 1
    assert endpoints.set_played(MediaServerPlayedRequest(server=server, item_id=item_id, played=True), user).data
    with mediaserver.media_library_scope(member=user):
        assert chain.browse_items(server).items[0].played
        assert not chain.playing(server)
    assert not chain.browse_items(server)
    state.config.write_text("[]")
    with pytest.raises(HTTPException) as denied:
        endpoints.report_progress(report, user)
    assert denied.value.status_code == 404
    assert mediaserver.current_library_scope() is None
    with chain.member_scope(user), pytest.raises(mediaserver.MediaServerItemUnavailable):
        chain.item_detail(server, item_id)
    assert issubclass(mediaserver.MediaServerItemUnavailable, BusinessRejectedError)


@pytest.mark.asyncio
async def test_member_provider_is_exclusive(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同编号的其他服务优先级更高时，无权访问、空结果及只读操作仍须限定到模块，外部查询保持原协议。
    """
    dispatch = standalone.dispatcher
    foreign = SimpleNamespace(get_priority=lambda: -1, get_name=lambda: "external",
                              mediaserver_item_detail=Mock(return_value=None), mediaserver_delete_item=Mock())
    catalog = dispatch._module_catalog
    previous = catalog.get_running_modules
    monkeypatch.setattr(catalog, "get_running_modules", lambda name: (
        [foreign] if hasattr(foreign, name) else []) + previous(name))
    plugin = Mock(return_value=None)
    monkeypatch.setattr(dispatch, "execute_plugin_modules", plugin)
    assert standalone.chain.item_detail(library.SERVER, "shared") is None
    assert await dispatch.async_dispatch("mediaserver_item_detail", library.SERVER, "shared") is None
    assert standalone.chain.delete_item(library.SERVER, "shared") is None
    foreign.mediaserver_item_detail.assert_not_called()
    foreign.mediaserver_delete_item.assert_not_called()
    plugin.assert_not_called()
    standalone.chain.item_detail("remote", "shared")
    foreign.mediaserver_item_detail.assert_called_once()
    monkeypatch.setattr(catalog, "get_running_modules", lambda _method: [foreign])
    assert standalone.chain.member_source(TokenPayload(sub=7), library.SERVER) == (True, None)
    assert standalone.chain.item_detail(library.SERVER, "shared") is None
    foreign.mediaserver_item_detail.assert_called_once()


def test_reserved_service_name_never_creates_external_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    内建库停用或没有装载时，外部服务器的同名配置仍不得参与聚合搜索或实例初始化。

    :param monkeypatch: 使用独立的服务目录，避免启动任何真实客户端
    """
    from app.modules.emby import EmbyModule
    from app.runtime.extensions.service import ServiceConfigHelper
    from app.schemas.system import MediaServerConf

    valid = MediaServerConf(name="cinema", type="emby", enabled=True)
    reserved = valid.model_copy(update={"name": library.SERVER})
    monkeypatch.setattr(ServiceConfigHelper, "get_mediaserver_configs", lambda: [valid, reserved])
    module = object.__new__(EmbyModule)
    module._service_name = "emby"
    assert module.get_configs() == {valid.name: valid}


def test_member_scope_cannot_escalate(standalone: SimpleNamespace) -> None:
    """
    嵌套任务、空身份、撤权和远端用户名都不能把成员视图切到后台。
    """
    chain = standalone.chain
    member = TokenPayload(sub=7, username="viewer")
    with mediaserver.media_library_scope(member=member), mediaserver.media_library_scope(background=True):
        assert chain.media_count(library.SERVER) == 1
        assert not chain.media_exists(standalone.tv)
        assert chain.media_exists(standalone.film).server == library.SERVER
        assert not chain.librarys(library.SERVER, username="admin")
    standalone.config.write_text("[]")
    for user in (member, TokenPayload()):
        with mediaserver.media_library_scope(member=user):
            assert not chain.librarys(library.SERVER)
            assert not chain.media_exists(standalone.film)


@pytest.mark.parametrize("problem", ["offline", "incomplete", "invalid"])
def test_uncertain_index_fails_closed(standalone: SimpleNamespace, problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    目录离线、子目录不可读或配置破损都必须中断补缺，不能把未知状态当成整季缺失。
    """
    if problem == "offline":
        standalone.shows.rename(standalone.shows.with_name("unmounted"))
    elif problem == "invalid":
        standalone.config.write_text("[")
    else:
        hidden = standalone.shows / "folder"
        hidden.mkdir()
        read = files._directory_snapshot
        monkeypatch.setattr(files, "_directory_snapshot", lambda path, *args: None if path == hidden else read(path, *args))
    with mediaserver.media_library_scope(background=True), pytest.raises(mediaserver.MediaServerQueryError):
        standalone.download.get_no_exists_info(MetaVideo("连续剧乙 S01"), standalone.tv, raise_on_query_failure=True)


@pytest.mark.parametrize("phase", ["read", "publish", "offline"])
def test_skip_unavailable_library_without_alert(standalone: SimpleNamespace, phase: str,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """
    从读取卡片到提交前任一阶段断开存储，在线库继续更新。真实的模块错误处理器不得发送通知或系统异常事件。
    """
    state = standalone
    chain = state.chain
    chain.messagehelper = Mock()
    chain.eventmanager = Mock()
    monkeypatch.setattr(state.dispatcher, "_system_error_handler", chain._ChainBase__handle_system_error)
    assert chain.sync_local() == (2, 0)
    with state.sessions() as db:
        original = db.query(LocalLibraryRevision).filter_by(library="b").one().fingerprint
    (state.shows / "Series.S01E02.mp4").touch()
    (state.root / "Another.mp4").touch()
    missing = state.shows.with_name("missing")
    if phase == "offline":
        state.shows.rename(missing)
    elif phase == "read":
        index = library._index("b", state.shows, "", int(library.music_enabled()), "local", "")
        monkeypatch.setattr(index, "read", Mock(side_effect=OSError("目录暂不可用")))

    def disconnect(value: float, text: str) -> None:
        """
        枚举成功后、数据库事务开启前卸载，验证写入范围会再次收窄。
        """
        assert text
        if phase == "publish" and value == 95:
            state.shows.rename(missing)

    assert chain.sync_local(progress_callback=disconnect) == (1, 0)
    with state.sessions() as db:
        assert db.query(LocalLibraryRevision).filter_by(library="b").one().fingerprint == original
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 3]}
        assert db.query(MediaServerItem).filter_by(library="a").count() == 2
    with mediaserver.media_library_scope(background=True):
        assert chain.media_exists(state.film, server=library.SERVER, raise_on_query_failure=True).itemid
        with pytest.raises(mediaserver.MediaServerQueryDeferred):
            chain.media_exists(state.tv, server=library.SERVER, raise_on_query_failure=True)
    state.root.rename(state.root.with_name("also-offline"))
    publish = Mock(wraps=chain.media_server_repository.replace_local)
    monkeypatch.setattr(chain.media_server_repository, "replace_local", publish)
    assert chain.sync_local() == (0, 0)
    publish.assert_not_called()
    chain.messagehelper.put.assert_not_called()
    chain.eventmanager.send_event.assert_not_called()


def test_expired_operation_does_not_restore_background(standalone: SimpleNamespace) -> None:
    """
    线程复制的上下文过期后，即使进入后台查重也不能把成员请求转换成全库访问。
    """
    def count_later() -> None:
        """
        模拟迟于原请求完成的子任务。
        """
        with mediaserver.media_library_scope(background=True):
            assert not standalone.module.get_instances()

    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        context = copy_context()
        service_instance = standalone.module.get_instance(library.SERVER)
        assert service_instance.statistic().movie_count == 1
    with pytest.raises(mediaserver.MediaServerQueryError):
        service_instance.statistic()
    context.run(count_later)


def test_filtered_member_projection_and_paging(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同名库以编号隔离，限制按版本生效，发现和同步均不查询账号观看记录。
    """
    monkeypatch.setattr(library.WatchHistory, "read", Mock(side_effect=AssertionError("不得读取历史")))
    first, second = json.loads(standalone.config.read_text())
    first["allowed_ratings"] = {"7": ["PG"]}
    standalone.config.write_text(json.dumps([first, second]))
    for number in (1, 2):
        (standalone.root / f"Other{number}.mkv").touch()
        (standalone.root / f"Other{number}.nfo").write_text(f"<movie><title>样例{number}</title><mpaa>PG</mpaa></movie>")
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        chain = standalone.chain
        rows = list(chain.items(library.SERVER, "a"))
        assert {row.title for row in rows} == {"样例1", "样例2"}
        assert list(chain.items(library.SERVER, "a", start_index=1, limit=1)) == rows[1:]
        assert list(chain.items(library.SERVER, "b")) == []
        assert chain.items_count(library.SERVER, "a") == 2
        assert not chain.media_exists(standalone.film)
        assert not chain.librarys(library.SERVER, user_token="external")
        assert not chain.librarys(library.SERVER, remote_user_id="7")
    with mediaserver.media_library_scope(background=True):
        assert standalone.chain.media_count(library.SERVER) == 4
    assert not library.WatchHistory.read.called


def test_distinct_titles_and_episode_provider_identity(standalone: SimpleNamespace) -> None:
    """
    同名同年电影不能借用另一来源的模糊结果，单集的编号不能被当作整剧编号。
    """
    (standalone.root / "Also.mkv").touch()
    (standalone.root / "Also.nfo").write_text("<movie><title>电影甲</title><tmdbid>93</tmdbid><year>2024</year></movie>")
    (standalone.shows / "tvshow.nfo").unlink()
    for number in (1, 3):
        (standalone.shows / f"Series.S01E{number:02d}.nfo").write_text(
            f"<episodedetails><showtitle>连续剧乙</showtitle><showtmdbid>92</showtmdbid>"
            f"<tmdbid>{500 + number}</tmdbid></episodedetails>"
        )
    with mediaserver.media_library_scope(background=True):
        chain = standalone.chain
        assert chain.media_exists(standalone.film).itemid
        standalone.film.media_source = MediaSource.Douban
        assert not chain.media_exists(standalone.film)
        assert chain.media_exists(standalone.tv).seasons == {1: [1, 3]}
        standalone.tv.media_id = "501"
        assert not chain.media_exists(standalone.tv)


def test_persistent_catalog_reload_and_isolated_refresh(standalone: SimpleNamespace) -> None:
    """
    首次空库同步、重复刷新、冷启动、单库移动和下线。外部记录及未选目录均保持原值。
    """
    state = standalone
    chain = state.chain
    with state.sessions.begin() as db:
        db.add(MediaServerItem(server="elsewhere", library="a", item_id="untouched", title="外部"))
    chain.sync()
    with state.sessions() as db:
        records = {row.media_id: row for row in db.query(MediaServerItem) if row.server == library.SERVER}
        assert set(records) == {"91", "92"}
        assert records["92"].seasoninfo == {"1": [1, 3]}
        assert len(records["92"].note["versions"]) == 2
        assert not records["91"].path and str(state.root) not in json.dumps(records["91"].note)
        film_id = records["91"].item_id
    state.module.stop()
    files.scan.cache_clear()
    files._nfo.cache_clear()
    assert chain.media_server_repository.get_item_id(server=library.SERVER, mtype="电影", media_source=MediaSource.TMDB,
                                                     media_id="91") == film_id
    assert chain.sync_local() == (0, 0)
    (state.shows / "Series.S01E02.mp4").touch()
    (state.root / "Film.mp4").rename(state.root / "Renamed.mp4")
    (state.root / "Film.nfo").rename(state.root / "Renamed.nfo")
    assert chain.sync_local("a") == (1, 0)
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 3]}
        assert db.query(MediaServerItem).filter_by(media_id="91").one().item_id == film_id
    offline = state.shows.rename(state.shows.with_name("offline"))
    (state.root / "Renamed.mp4").unlink()
    assert chain.sync_local() == (0, 1)
    assert chain.sync_local("b") == (0, 0)
    state.dispatcher._system_error_handler.assert_not_called()
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 2
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 3]}
    offline.rename(state.shows)
    assert chain.sync_local() == (1, 0)
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 2, 3]}
        assert db.query(MediaServerItem).filter_by(server="elsewhere").one().item_id == "untouched"
    state.config.write_text("[]")
    chain.sync(server=library.SERVER)
    with state.sessions() as db:
        assert db.query(MediaServerItem).one().server == "elsewhere"


def test_group_sync_and_concurrent_edit(standalone: SimpleNamespace) -> None:
    """
    同组作品只保存一次。扫描期间配置变化时不发布旧结果，不提前删除任何分库。
    """
    state = standalone
    rows = json.loads(state.config.read_text())
    for row in rows:
        row["merge_group"] = "pair"
    state.config.write_text(json.dumps(rows))
    (state.shows / "Alt.mp4").touch()
    (state.shows / "Alt.nfo").write_bytes((state.root / "Film.nfo").read_bytes())
    assert state.chain.sync_local("b") == (2, 0)
    with state.sessions() as db:
        row = db.query(MediaServerItem).filter_by(media_id="91").one()
        assert row.note["libraries"] == ["a", "b"] and len(row.note["versions"]) == 2
    (state.root / "Film.mp4").unlink()
    offline = state.shows.rename(state.shows.with_name("unavailable"))
    assert state.chain.sync_local("a") == (0, 0)
    state.dispatcher._system_error_handler.assert_not_called()
    with state.sessions() as db:
        assert len(db.query(MediaServerItem).filter_by(media_id="91").one().note["versions"]) == 2
    offline.rename(state.shows)

    def change_config(**kwargs: object) -> None:
        """
        在扫描后、提交前模拟另一个管理请求撤销目录。
        """
        if kwargs.get("value"):
            state.config.write_text("[]")

    with pytest.raises(mediaserver.MediaServerQueryError):
        state.chain.sync_local(progress_callback=change_config)
    with state.sessions() as db:
        assert len(db.query(MediaServerItem).filter_by(media_id="91").one().note["versions"]) == 2


@pytest.mark.parametrize("same_directory", [True, False])
def test_same_title_series_do_not_fill_each_others_gaps(standalone: SimpleNamespace, same_directory: bool) -> None:
    """
    两部剧共用片名时按整剧编号拆分，不允许另一部作品的第二集填补当前订阅的缺集。
    """
    state = standalone
    old = files.identity("b", "series", "连续剧乙")
    member = TokenPayload(sub=8)
    original = library.LocalLibrary(member, history=False)
    assert original.items[old].media_id == "92"
    another = state.shows if same_directory else state.shows / "remake"
    another.mkdir(exist_ok=True)
    (another / "Series.S01E02.mp4").touch()
    (another / "Series.S01E02.nfo").write_text(
        "<episodedetails><showtitle>连续剧乙</showtitle><showtmdbid>93</showtmdbid><mpaa>PG</mpaa></episodedetails>"
    )
    assert state.chain.sync_local("b") == (2, 0)
    with mediaserver.media_library_scope(member=member):
        series = state.chain.media_exists(state.tv, itemid=old)
        assert series.seasons == {1: [1, 3]}
        assert not state.chain.iteminfo(library.SERVER, old)
        exists, gaps = state.download.get_no_exists_info(MetaVideo("连续剧乙 S01"), state.tv,
                                                          raise_on_query_failure=True)
        assert not exists and gaps["tmdb:92"][1].episodes == [2]
        state.tv.media_id = "93"
        other = state.chain.media_exists(state.tv)
        assert other.seasons == {1: [2]} and other.itemid != series.itemid
    rows = json.loads(state.config.read_text())
    rows[1]["allowed_ratings"] = {"8": ["PG"]}
    state.config.write_text(json.dumps(rows))
    visible = library.LocalLibrary(member, history=False)
    assert set(visible.episodes_map(other.itemid)[1]) == {2}
    assert old not in visible.items and old not in visible.aliases
    assert series.itemid not in visible.items


@pytest.mark.asyncio
async def test_discovery_and_play_links_follow_membership(standalone: SimpleNamespace,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """
    点击发现卡片与单条查询返回同一可播放身份。权限撤销后即使数据库仍有索引也不能命中。
    """
    from unittest.mock import AsyncMock

    from app.api.dependencies import locallibrary
    from app.api.endpoints import media as discovery
    from app.api.endpoints import mediaserver as endpoints
    from app.application.subscription.cards import MediaStatusService
    from app.schemas.media import MediaStatusQuery

    state = standalone
    state.chain.sync_local()
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(endpoints, "DownloadChain", lambda: state.download)
    monkeypatch.setattr(discovery, "get_media_mapping_port", lambda: None)
    external = SimpleNamespace(async_card_items=AsyncMock(return_value=[]), find_item=AsyncMock(return_value=None))
    status = MediaStatusService(external, SimpleNamespace(async_card_subscriptions=AsyncMock(return_value=[])))
    user = TokenPayload(sub=7, username="alice")
    actor = SimpleNamespace(id=7, name="alice", is_superuser=False, permissions={"library": True})
    queries = [MediaStatusQuery(media_source=MediaSource.TMDB, media_id=key, mtype=kind, season=season)
               for key, kind, season in (("91", MediaType.MOVIE, None), ("92", MediaType.TV, 1), ("92", MediaType.TV, 2))]
    queries.extend(MediaStatusQuery(media_source=MediaSource.TMDB, media_id=str(200 + index), mtype=MediaType.MOVIE)
                   for index in range(47))
    with monkeypatch.context() as checks:
        checks.setattr(library._CardPages, "_cache", Mock(side_effect=AssertionError("发现页读取了卡片块")))
        movie, show, other, *missing = await discovery.media_status(queries, status, actor)
        assert len(missing) == 47 and all(row.item_id is None for row in missing)
        result = await endpoints.exists_local(mtype="电影", media_source=MediaSource.TMDB, media_id="91", service=external, _=user)
    assert movie.server == library.SERVER and movie.item_id and not show.item_id and not other.item_id
    assert result.data == {"item": {"id": movie.item_id, "server": library.SERVER}}
    play = endpoints.play_item(movie.item_id, _=user, server=library.SERVER)
    assert play.data["url"] == f"/media-library/play?item={movie.item_id}"
    actor.id = user.sub = 8
    movie2, show, other, *_ = await discovery.media_status(queries, status, actor)
    assert not movie2.item_id and show.item_id and not other.item_id
    assert not endpoints.play_item(movie.item_id, _=user, server=library.SERVER).success
    assert endpoints.play_item(show.item_id, _=user).data["url"] == f"/media-library/local?item={show.item_id}"
    state.config.write_text("[]")
    assert not any(row.item_id for row in await discovery.media_status(queries, status, actor))
    assert not endpoints.play_item(show.item_id, _=user, server=library.SERVER).success


def test_discovery_uses_only_same_generation_and_preserves_title_matching(standalone: SimpleNamespace) -> None:
    """
    原始标题与旧视图一致。当前目录与数据库对不上时仍读取新目录，不能用旧代判定未入库。
    """
    state = standalone
    film = state.root / "Film.nfo"
    film.write_text("<movie><title>MixedCase</title><tmdbid>91</tmdbid><year>2024</year></movie>")
    assert state.chain.sync_local() == (2, 0)
    user = TokenPayload(sub=7)
    view = state.chain.user_library(user, history=False, candidates=True)
    assert not view.discover_candidates(set(), {"mixedcase"})
    matches = view.discover_candidates({"92"}, {"MixedCase"})
    assert [(row.media_id, row.title) for row in matches] == [("91", "MixedCase")]
    assert not view.items
    (state.root / "Added.mp4").touch()
    files.scan(state.root).invalidate()
    stale = state.chain.user_library(user, history=False, candidates=True)
    assert stale.revisions != view.revisions
    assert state.chain.media_server_repository.local_candidates(
        mediaserver.LocalCandidateQuery(stale.revisions, {"91"}, set()),
    ) is None
    assert [row.title for row in stale.discover_candidates(set(), {"Added"})] == ["Added"]


@pytest.mark.parametrize("phase", ["queued", "running", "offline"])
def test_rss_defers_unconfirmed_library_without_error(standalone: SimpleNamespace, phase: str,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """
    真实经过 RSS 准入、订阅缺集、下载查重和模块分发，建库或断连不报错、不结算、不投递。
    """
    from app.application import localrefresh
    from app.application.subscription.activity import SubscriptionActivityService
    from app.application.subscription.contract import SubscriptionSnapshot
    from app.application.subscription.execution import SubscriptionExecutionAdmission
    from app.application.subscription.observability import MatchExecutionSummary
    from app.chain.subscribe import match
    from app.chain.subscribe.facade import SubscribeChain

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    if phase == "offline":
        state.shows.rename(state.shows.with_name("offline"))
    else:
        queue.status = localrefresh.LocalScanStatus(state=phase, library_id="b")
    state.chain.messagehelper = Mock()
    state.chain.eventmanager = Mock()
    monkeypatch.setattr(state.dispatcher, "_system_error_handler", state.chain._ChainBase__handle_system_error)
    monkeypatch.setattr("app.chain.subscribe.refresh.DownloadChain", lambda: state.download)
    meta = MetaVideo("连续剧乙 S01")
    monkeypatch.setattr(match, "_prepare_subscription_match", lambda *_: (meta, state.tv, {}, [], []))
    errors = Mock()
    monkeypatch.setattr(match.logger, "error", errors)
    sub = SubscriptionSnapshot(id=2, name="连续剧乙", type="电视剧", season=1, start_episode=1, total_episode=3,
                               media_source=MediaSource.TMDB, media_id="92", lack_episode=1, state="R", activity_key="rss")
    chain = object.__new__(SubscribeChain)
    chain.subscription_repository = Mock()
    chain.subscription_repository.get.return_value = sub
    chain._subscription_execution_admission = SubscriptionExecutionAdmission()
    chain._reconcile_pending_before_match = lambda current: current
    chain._SubscribeChain__refresh_total_episode_before_completion = lambda **kwargs: kwargs["subscribe"]
    chain._SubscribeChain__refresh_subscribe_progress_with_no_exists = Mock()
    chain.finish_subscribe_or_not = Mock()
    activity = Mock()
    chain.subscription_activity = SubscriptionActivityService(activity)
    summary = MatchExecutionSummary(total=1, candidate_count=1)
    chain._check_match_subscription(sub, {}, Mock(), Mock(), summary, None, 1)
    assert (summary.skipped, summary.failed, summary.completed, summary.release_failures) == (1, 0, 0, 0)
    event = activity.save.call_args.args[0]
    assert event.status == "not_submitted" and "暂缓" in event.details["reason"] and not event.counts["submitted"]
    errors.assert_not_called()
    state.chain.messagehelper.put.assert_not_called()
    state.chain.eventmanager.send_event.assert_not_called()
    chain._SubscribeChain__refresh_subscribe_progress_with_no_exists.assert_not_called()
    chain.finish_subscribe_or_not.assert_not_called()
    assert sub.lack_episode == 1 and sub.state == "R"
    if phase == "offline":
        state.shows.with_name("offline").rename(state.shows)
    assert state.chain.sync_local("b") == (0, 0)
    ready, gaps = chain.resolve_subscribe_missing(sub, meta, state.tv)
    assert not ready and gaps["tmdb:92"][1].episodes == [2]


def test_subscription_resolves_local_movie_and_episode_gap(standalone: SimpleNamespace,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """
    复用实际订阅缺集和完成判断，断网时电影和剧集都不能误投，新集到位后不再补订。
    """
    from app.application.subscription.contract import SubscriptionSnapshot
    from app.chain.subscribe.facade import SubscribeChain

    state = standalone
    monkeypatch.setattr("app.chain.subscribe.refresh.DownloadChain", lambda: state.download)
    chain = object.__new__(SubscribeChain)
    movie = SubscriptionSnapshot(id=1, name="电影甲", type="电影", media_source=MediaSource.TMDB, media_id="91")
    show = SubscriptionSnapshot(id=2, name="连续剧乙", type="电视剧", season=1, start_episode=1, total_episode=3,
                                media_source=MediaSource.TMDB, media_id="92", lack_episode=1, state="R")
    assert chain.resolve_subscribe_missing(movie, MetaVideo("电影甲"), state.film) == (True, {})
    ready, gaps = chain.resolve_subscribe_missing(show, MetaVideo("连续剧乙 S01"), state.tv)
    assert not ready and gaps["tmdb:92"][1].episodes == [2]
    offline = state.shows.rename(state.shows.with_name("unavailable"))
    # 仅剧集目录离线不影响在线电影去重，恢复并刷新剧集库后即可完成订阅。
    assert chain.resolve_subscribe_missing(movie, MetaVideo("电影甲"), state.film) == (True, {})
    with pytest.raises(mediaserver.MediaServerQueryError):
        chain.resolve_subscribe_missing(show, MetaVideo("连续剧乙 S01"), state.tv)
    offline.rename(state.shows)
    (state.shows / "Series.S01E02.mp4").touch()
    assert state.chain.sync_local("b") == (1, 0)
    assert chain.resolve_subscribe_missing(show, MetaVideo("连续剧乙 S01"), state.tv) == (True, {})
    # 两库都离线时，不能把任一作品判为缺失，重新挂载后通过定时扫描恢复。
    state.shows.rename(offline)
    movies = state.root.rename(state.root.with_name("movies-unavailable"))
    for sub, info in ((movie, state.film), (show, state.tv)):
        with pytest.raises(mediaserver.MediaServerQueryError):
            chain.resolve_subscribe_missing(sub, MetaVideo(sub.name), info)
    movies.rename(state.root)
    offline.rename(state.shows)
    assert state.chain.sync_local(scheduled=True) == (1, 0)
    assert chain.resolve_subscribe_missing(movie, MetaVideo("电影甲"), state.film) == (True, {})
    assert chain.resolve_subscribe_missing(show, MetaVideo("连续剧乙 S01"), state.tv) == (True, {})
    assert mediaserver.current_library_scope() is None


@pytest.mark.parametrize("source", [MediaSource.TMDB, MediaSource.Douban, MediaSource.Bangumi, MediaSource.IMDb])
def test_host_scraper_nfo_identity_round_trip(standalone: SimpleNamespace, source: MediaSource) -> None:
    """
    使用 MP 实际通用刮削输出，确认来源与原生 ID 共同进入电影和整剧的持久化索引。
    """
    film, tv = standalone.film, standalone.tv
    film.media_source = tv.media_source = source
    if source == MediaSource.IMDb:
        film.media_id, tv.media_id = "tt0000091", "tt0000092"
    (standalone.root / "Film.nfo").write_text(MediaScraperHelper.get_metadata_nfo(film))
    (standalone.shows / "tvshow.nfo").write_text(MediaScraperHelper.get_metadata_nfo(tv))
    assert standalone.chain.sync_local() == (2, 0)
    with standalone.sessions() as db:
        assert {(row.media_source, row.media_id) for row in db.query(MediaServerItem)} == {
            (str(source), film.media_id), (str(source), tv.media_id),
        }
    with mediaserver.media_library_scope(background=True):
        assert standalone.chain.media_exists(tv).seasons == {1: [1, 3]}
        assert standalone.chain.media_exists(film).type == MediaType.MOVIE


def test_missing_nfo_uses_relative_library_path(standalone: SimpleNamespace) -> None:
    """
    缺失或损坏的描述文件可用 MP 整理标签和中文季集回退。有效的 NFO 字段优先。
    """
    film = standalone.root / "备用电影 (2024) {tmdb-123}"
    film.mkdir()
    (film / "备用电影.1080p.mkv").touch()
    (film / "备用电影.1080p.nfo").write_text("<movie>")
    show = standalone.shows / "另一个剧 (2025) [tmdbid-124]" / "Season 02"
    show.mkdir(parents=True)
    (show / "第3集.mp4").touch()
    (show / "第3集.nfo").write_text("<episodedetails><title>归来</title><tmdbid>333</tmdbid></episodedetails>")
    (show / "另一个剧.S02E04.mp4").touch()
    (standalone.root / "冲突 {tmdb-333}.mkv").touch()
    (standalone.root / "冲突 {tmdb-333}.nfo").write_text("<movie><title>保留</title><tmdbid>125</tmdbid></movie>")
    standalone.chain.sync_local()
    with standalone.sessions() as db:
        movies = {row.media_id: row for row in db.query(MediaServerItem)}
        assert set(movies) == {"91", "92", "123", "124", "125"}
        assert movies["123"].year == "2024" and movies["123"].title == "备用电影"
        assert movies["125"].title == "保留"
        assert movies["124"].seasoninfo == {"2": [3, 4]}
        assert movies["124"].title == "另一个剧"
    view = library.LocalLibrary(TokenPayload(sub=8), history=False)
    assert any(item.episode_number == 3 and item.title == "归来" for item in view.items.values())


def test_transfer_scrape_and_removal_refresh_only_changed_folders(standalone: SimpleNamespace,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """
    从已提交整理事件、刮削标准模块和存储链触发真实差异更新，合并重复提示，扫描失败重试。
    """
    from app.application import localrefresh
    from app.chain.storage import StorageChain
    from app.runtime.events import Event
    from app.schemas.file import FileItem
    from app.schemas.mediaserver import RefreshMediaItem
    from app.schemas.transfer import TransferInfo
    from app.schemas.types import EventType

    state = standalone
    state.chain.sync_local()
    scheduled = []
    refresh = Mock(wraps=state.chain.refresh_local_paths)
    queue = localrefresh.LocalRefreshQueue(refresh, files.settings_present)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=scheduled.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    enumerate_dir = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", enumerate_dir)
    target = state.shows / "Series.S01E02.mp4"
    target.touch()
    fileitem = FileItem(path=str(target), storage="local", type="file")
    event = Event(EventType.TransferComplete, {"transferinfo": TransferInfo(target_item=fileitem)})
    state.chain.refresh_after_transfer(event)
    state.chain.refresh_after_transfer(event)
    assert len(scheduled) == 1
    scheduled.pop()()
    assert refresh.call_count == 1
    assert {call.args[0] for call in enumerate_dir.call_args_list} == {state.shows}
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 2, 3]}
    (state.root / "Film.nfo").write_text("<movie><title>新标题</title><tmdbid>91</tmdbid></movie>")
    state.module.mediaserver_refresh_items([RefreshMediaItem(target_path=state.root / "Film.mp4")])
    scheduled.pop()()
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="91").one().title == "新标题"
    storage = object.__new__(StorageChain)
    storage.run_module = Mock(return_value=True)
    target.unlink()
    storage.delete_file(fileitem)
    assert len(scheduled) == 1
    calls = 0

    def transient(paths: set[Path]) -> None:
        """
        首次目录检查暂不可用，下一次必须再次接到同一文件变更。
        """
        nonlocal calls
        calls += 1
        assert target in paths
        if calls == 1:
            raise OSError("临时不可用")
        state.chain.refresh_local_paths(paths)

    refresh.side_effect = transient
    scheduled.pop()()
    assert calls == 2
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 3]}
    queue.close()
    state.chain.refresh_after_transfer(event)
    assert not scheduled


def test_first_local_sync_batches_mixed_rows(standalone: SimpleNamespace) -> None:
    """
    首次同步混合有无身份的影片时只发出一批新增命令，重扫无变化不重复写入。
    """
    from sqlalchemy import event

    for index in range(100):
        title = f"样例{index:03d}"
        (standalone.root / (title + ".mp4")).touch()
        if index % 2:
            (standalone.root / (title + ".nfo")).write_text(
                f"<movie><title>{title}</title><tmdbid>{1000 + index}</tmdbid></movie>"
            )
    writes: list[str] = []
    with standalone.sessions() as db:
        engine = db.get_bind()

    def record(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        """
        在驱动边界统计实际写操作次数，不依赖 ORM 中间行为。
        """
        operation = statement.split(maxsplit=1)[0].upper()
        if operation in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement.split()[2])

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert standalone.chain.sync_local() == (102, 0)
        assert writes == ["localdirectory", "localmediaversion", "localmediaentry", "localindexstate"] * 2 + [
            "mediaserveritem", "locallibraryrevision",
        ]
        writes.clear()
        assert standalone.chain.sync_local() == (0, 0)
        assert not writes
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_local_projection_keeps_batches_atomic(standalone: SimpleNamespace) -> None:
    """
    兼容投影分批入库。后一批失败时，已执行的首批、目录和索引代号均不发布。
    """
    from sqlalchemy import event

    repository = standalone.chain.media_server_repository
    assert standalone.chain.sync_local() == (2, 0)
    before = repository.local_generations()
    for number in range(501):
        (standalone.root / f"New Film {number:04d}.mp4").touch()
    with standalone.sessions() as db:
        engine = db.get_bind()
    insertions = []

    def interrupt(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """
        记录两批新增作品，并在第二批执行前模拟数据库失败。
        """
        if statement.startswith("INSERT INTO mediaserveritem"):
            insertions.append(parameters)
            if len(insertions) == 2:
                raise OSError("projection interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(OSError, match="projection interrupted"):
            standalone.chain.sync_local("a")
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert len(insertions) == 2
    assert repository.local_generations() == before
    with standalone.sessions() as db:
        assert db.query(MediaServerItem).filter_by(library="a").count() == 1
    assert standalone.chain.sync_local("a") == (501, 0)
    with standalone.sessions() as db:
        assert db.query(MediaServerItem).filter_by(library="a").count() == 502


def test_local_page_without_authorized_revisions_never_opens_session() -> None:
    """
    未取得任何已授权目录指纹时不能查询全库，也不能把未确认的目录当作空库。
    """
    sessions = Mock()
    repository = TransactionalMediaServerRepository(sessions)
    query = mediaserver.LocalPageQuery(
        revisions={}, item_types=set(), keyword="", year=None, sort="name", descending=False, offset=0, limit=20,
    )
    assert repository.local_page(query) is None
    sessions.assert_not_called()


def test_indexed_browse_rejects_stale_revision(standalone: SimpleNamespace) -> None:
    """
    列表视图已读取新文件但后台尚未发布时，旧指纹不能决定本页编号或总数。同步后再恢复数据库分页。
    """
    state = standalone
    assert state.chain.sync_local() == (2, 0)
    (state.root / "New.mp4").touch()
    files.scan(state.root).invalidate()
    view = state.chain.user_library(TokenPayload(sub=7), paged=True)
    query = mediaserver.LocalPageQuery(
        revisions=view.revisions, item_types=set(), keyword="", year=None, sort="name", descending=False, offset=0, limit=2,
    )
    assert set(query.revisions) == {"a"}
    assert state.chain.media_server_repository.local_page(query) is None
    page = view.browse_items(start_index=0, limit=2, sort_by="name")
    assert page.total_count == 2 and {row.title for row in page.items} == {"电影甲", "New"}
    assert state.chain.sync_local("a") == (1, 0)
    assert state.chain.media_server_repository.local_page(query) == ([row.item_id for row in page.items], 2)


@pytest.mark.parametrize("descending", [True, False])
def test_indexed_browse_preserves_nanoseconds(standalone: SimpleNamespace, descending: bool) -> None:
    """
    PostgreSQL 的 INTEGER 容不下纳秒时间戳。按修改时间翻页时不能用浮点数或文本丢失数值顺序。
    """
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql

    sessions = standalone.sessions
    revisions = {"movies": "a", "series": "b"}
    modified = 1750489682000000000
    with sessions.begin() as db:
        for library_id, revision in revisions.items():
            db.add(LocalLibraryRevision(library=library_id, fingerprint=revision))
        for item_id, library_id, stamp in (("z", "movies", 9), ("b", "series", modified), ("a", "movies", modified + 1)):
            db.add(MediaServerItem(server=LOCAL_MEDIA_SERVER, library=library_id, item_id=item_id,
                                   note={"local_index": 1, "modified": stamp, "title": item_id}))
    statements = []

    def capture(execution) -> None:
        """用 PostgreSQL 方言复核真实分页语句，避免 SQLite 的 64 位整数掩盖溢出。"""
        statements.append(execution.statement)

    event.listen(sessions, "do_orm_execute", capture)
    try:
        expected = ["a", "b", "z"] if descending else ["z", "b", "a"]
        for offset, item_id in enumerate(expected):
            query = mediaserver.LocalPageQuery(
                revisions=revisions, item_types=set(), keyword="", year=None, sort="date_created",
                descending=descending, offset=offset, limit=1,
            )
            assert standalone.chain.media_server_repository.local_page(query) == ([item_id], 3)
    finally:
        event.remove(sessions, "do_orm_execute", capture)
    sql = str(statements[-1].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    ordering = sql.split("ORDER BY", 1)[1]
    assert "'modified'" in ordering and "AS BIGINT" in ordering and "AS INTEGER" not in ordering


def test_series_played_atomic(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    整剧标记应只提交一次。中途写入失败时，数据库和成员快照都应保留之前的完整状态。
    """
    from sqlalchemy import event, text
    from sqlalchemy.exc import IntegrityError

    state = standalone
    for number in range(4, 41):
        (state.shows / f"Series.S01E{number:02d}.mp4").touch()
    state.chain.sync_local()
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=8, username="bob")
    view = state.chain.user_library(user)
    series = next(item for item in view.items.values() if item.item_type == "Series")
    assert series.unplayed_count == 39
    with state.sessions() as session:
        engine = session.get_bind()
    commits = Mock()
    event.listen(engine, "commit", commits)
    try:
        view.mark_played(series.item_id, True)
        assert commits.call_count == 1
    finally:
        event.remove(engine, "commit", commits)
    _restart_library(state, monkeypatch)
    view = state.chain.user_library(user)
    assert view.require(series.item_id).played
    with engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER reject_second BEFORE UPDATE ON userconfig "
                          "WHEN OLD.id = 2 BEGIN SELECT RAISE(ABORT, 'interrupted'); END"))
    with pytest.raises(IntegrityError):
        view.mark_played(series.item_id, False)
    assert state.chain.user_library(user).require(series.item_id).played
    _restart_library(state, monkeypatch)
    assert state.chain.user_library(user).require(series.item_id).played


@pytest.mark.parametrize("legacy", [False, True])
def test_series_reads_only_its_own_blocks(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                         legacy: bool) -> None:
    """
    分集与父项各占一块，重启后只读取相关分块，兼容旧清单缺少逐季定位的情况。
    """
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    state = standalone
    for number in range(25):
        (state.shows / f"Other{number}.mp4").touch()
    assert state.chain.sync_local() == (27, 0)
    state.module.stop()
    files.scan.cache_clear()
    viewer = TokenPayload(sub=8, username="bob")
    view = state.chain.user_library(viewer, history=False)
    show = next(item for item in view.items.values() if item.item_type == "Series")
    season = next(item for item in view.items.values() if item.item_type == "Season")
    if legacy:
        view._snapshots[0][1].pages._children.pop(season.item_id, None)
    del view
    blocks = []
    original = library._CardPages._cache

    def observe(pages, number, slot):
        """
        记录查询实际接触的卡片块，防止结果正确却意外读取全库。
        """
        blocks.append(number)
        return original(pages, number, slot)

    monkeypatch.setattr(library._CardPages, "_cache", observe)
    monkeypatch.setattr(library.WatchHistory, "read_many", lambda _self, ids: {key: {"played": True} for key in ids})
    with state.chain.member_scope(viewer):
        detail = state.chain.item_detail(library.SERVER, season.item_id)
        assert (detail.episode_count, detail.unplayed_count, detail.played) == (2, 0, True)
        assert 3 <= len(blocks) <= (5 if legacy else 3)
        blocks.clear()
        assert state.chain.seasons(library.SERVER, show.item_id)[0].played
        assert len(blocks) == 4
        blocks.clear()
        episodes = state.chain.season_episodes(library.SERVER, show.item_id, season_id=season.item_id)
        assert [row.episode_number for row in episodes] == [1, 3]
        assert len(blocks) == 4
    blocks.clear()
    with state.chain.member_scope(viewer, paged=True):
        page = state.chain.browse_items(library.SERVER, parent_id=season.item_id, start_index=1, limit=1)
        assert page.total_count == 2 and page.items[0].episode_number == 3
        assert 3 <= len(blocks) <= (5 if legacy else 3)


def test_resume_reads_only_matching_blocks(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    首页续播按账号断点选块，兼容旧电影编号，已看和已撤权的作品不能占用返回名额。
    """
    from app.application import localwatch

    state = standalone
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    for number in range(25):
        (state.root / f"Other{number}.mp4").touch()
    state.chain.sync_local()
    viewer = TokenPayload(sub=7, username="alice")
    view = state.chain.user_library(viewer, history=False)
    movie = next(row for row in view.items.values() if row.title == "电影甲")
    previous = view.history.previous[movie.item_id][0]
    other = next(key for key in view.paths if key != movie.item_id)
    del view
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    config = localwatch.get_configured_user_configuration()
    cache = Mock(wraps=library._CardPages._cache)
    monkeypatch.setattr(library._CardPages, "_cache", lambda *args: cache(*args))
    with state.chain.member_scope(viewer):
        assert not state.chain.playing(library.SERVER)
        assert cache.call_count == 0
        for key, updated in ((previous, 2), (other, 1)):
            config.set("alice", "LibraryWatch." + key, {"position": 600, "duration": 1000, "updated": updated})
        latest, = state.chain.playing(library.SERVER, count=1)
        assert latest.item_id == movie.item_id and latest.percent == 60
        assert cache.call_count == 1
        config.set("alice", "LibraryWatch." + movie.item_id, {"played": True, "updated": 3})
        assert [row.item_id for row in state.chain.playing(library.SERVER)] == [other]
        settings_data = json.loads(state.config.read_text())
        settings_data[0]["allowed_ratings"] = {"7": []}
        state.config.write_text(json.dumps(settings_data))
        assert not state.chain.playing(library.SERVER)


def test_indexed_resume_reads_only_recent_authorized_records(standalone: SimpleNamespace,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """
    从独立观看表越过较新的无权记录，继承已授权旧编号，允许账号改名并清理注销数据。
    """
    from sqlalchemy import event, text

    from app.application import localwatch
    from app.db.adapters.localwatch import TransactionalWatchRepository
    from app.db.models.user import User

    state = standalone
    with state.sessions() as session:
        engine = session.get_bind()

    def enable_foreign_keys(connection, _record):
        """隔离会话与宿主一样在连接上启用账号外键。"""
        connection.execute("PRAGMA foreign_keys=ON")

    if engine.dialect.name == "sqlite":
        engine.dispose()
        event.listen(engine, "connect", enable_foreign_keys)
    with state.sessions.begin() as session:
        session.add(User(id=7, name="alice"))
    assert state.chain.sync_local() == (2, 0)
    viewer = TokenPayload(sub=7, username="alice")
    view = state.chain.user_library(viewer, history=False)
    movie, = view.items.values()
    legacy = view.history.previous[movie.item_id][0]
    repository = TransactionalWatchRepository(state.sessions)
    monkeypatch.setattr(localwatch, "_repository", repository)
    repository.write("alice", {**{f"unavailable-{i}": {"position": 500, "updated": i + 3} for i in range(35)},
                               legacy: {"position": 600, "duration": 1000, "updated": 2}})
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    enumerate_library = Mock(side_effect=AssertionError("续播不能枚举全库条目编号"))
    monkeypatch.setattr(library._CardPages, "watch_keys", enumerate_library)
    with state.chain.member_scope(viewer):
        latest, = state.chain.playing(library.SERVER, count=1)
        assert latest.item_id == movie.item_id and latest.percent == 60
        localwatch.WatchHistory("alice").played(movie.item_id, True)
        assert not state.chain.playing(library.SERVER, count=1)
    enumerate_library.assert_not_called()
    with state.sessions.begin() as session:
        session.execute(text('UPDATE "user" SET name=:name WHERE id=7'), {"name": "alice-new"})
    assert not repository.read("alice", {legacy})
    assert repository.read("alice-new", {legacy})[legacy]["position"] == 600
    with state.sessions.begin() as session:
        session.execute(text('DELETE FROM "user" WHERE id=7'))
    assert not repository.recent("alice-new", None, 100)


def test_cold_library_overview(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    重启后库列表和筛选项只读已提交的统计。改名立即生效，新增分级时须按授权重新计算。
    """
    state = standalone
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    (state.root / "Film-poster.jpg").write_bytes(b"image")
    for number in range(25):
        (state.root / f"Other{number}.mp4").touch()
    assert state.chain.sync_local() == (27, 0)
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    settings_data = json.loads(state.config.read_text())
    settings_data[0]["name"] = "新名称"
    state.config.write_text(json.dumps(settings_data))
    cache = Mock(wraps=library._CardPages._cache)
    monkeypatch.setattr(library._CardPages, "_cache", lambda *args: cache(*args))
    with state.chain.member_scope(TokenPayload(sub=7, username="alice"), paged=True):
        folder, = state.chain.librarys(library.SERVER)
        assert (folder.name, folder.item_count, len(folder.image_list)) == ("新名称", 26, 1)
        assert state.chain.filter_options(library.SERVER, library_id="a").years == [2024]
        assert not state.chain.filter_options(library.SERVER, library_id="b").item_types
        assert cache.call_count == 0
        latest = state.chain.latest(library.SERVER, count=2, offset=3)
        assert len(latest) == 2 and cache.call_count == 0
        page = state.chain.browse_items(library.SERVER, start_index=3, limit=2)
        assert [item.item_id for item in latest] == [item.item_id for item in page.items]
        assert cache.call_count == 0
        settings_data[0]["allowed_ratings"] = {"7": []}
        state.config.write_text(json.dumps(settings_data))
        folder, = state.chain.librarys(library.SERVER)
        assert folder.item_count == 0 and not folder.image_list
        assert not state.chain.filter_options(library.SERVER, library_id="a").years
        assert not state.chain.latest(library.SERVER, count=2)


def test_indexed_browse_uses_authorized_page_and_history(standalone: SimpleNamespace,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证 SQL 分页确实生效，只有本页及其子集读取观看记录，其他目录的数量与排序不参与。
    """
    from sqlalchemy import event

    state = standalone
    for index in range(10):
        (state.root / f"Film{index}.mp4").touch()
        (state.root / f"Film{index}.nfo").write_text(
            f"<movie><title>Test_{index}</title><year>2024</year><rating>{10-index}</rating></movie>")
    assert state.chain.sync_local() == (12, 0)
    state.module.stop()
    files.scan.cache_clear()
    keys = []
    statements = []

    def read(_self, ids):
        """
        记录一次用户配置批读涉及的编号。
        """
        keys.append(list(ids))
        return {}

    def observe(_conn, _cursor, statement, _parameters, _context, _many):
        """
        验证指纹、计数和排序由数据库完成。
        """
        statements.append(statement)

    monkeypatch.setattr(library.WatchHistory, "read_many", read)
    member = TokenPayload(sub=7, username="alice")
    with state.sessions() as db:
        engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with state.chain.member_scope(member, paged=True):
            page = state.chain.browse_items(
                library.SERVER, start_index=4, limit=2, keyword="TeST_", year=2024, item_type="电影",
                sort_by="rating", library_id="a",
            )
        assert page.total_count == 10 and [row.title for row in page.items] == ["Test_4", "Test_5"]
        assert len(statements) == 3 and "LIMIT" in statements[-1] and "ORDER BY" in statements[-1]
        assert "localmediaentry" in statements[-1] and "mediaserveritem" not in statements[-1]
        assert keys == [[row.item_id for row in page.items]]
        page = state.chain.user_library(TokenPayload(sub=8), paged=True).browse_items(start_index=0, limit=2)
        assert len(keys[-1]) == 2 and page.items[0].episode_count == 2 and page.total_count == 1
        settings = json.loads(state.config.read_text())
        settings[0]["allowed_ratings"] = {"7": []}
        state.config.write_text(json.dumps(settings))
        assert not state.chain.user_library(member, paged=True).browse_items(start_index=0, limit=10).total_count
        assert len(statements) == 5
        state.config.write_text(json.dumps(settings[1:]))
        assert not state.chain.user_library(member, paged=True).browse_items(start_index=0, limit=10).items
    finally:
        event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.asyncio
async def test_manual_and_periodic_index_status(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    定时扫描独占队列直至写入完成，管理员及定时任务不会重复启动，目录离线保留原索引。
    """
    from app.api.dependencies.locallibrary import manage_libraries
    from app.application import localrefresh

    state = standalone
    jobs = []
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    assert state.chain.local_index_enabled() and not hasattr(state.module, "scheduler_job")
    stages = []

    def observe(value: float, text: str) -> None:
        """收到真实目录扫描进度时模拟下一个定时周期，不能产生待执行的重扫。"""
        stages.append((value, text))
        assert localrefresh.local_scan_status().progress == int(value)
        assert not queue.run_scheduled(lambda: pytest.fail("重复扫描"))

    await state.chain.index_local_library(progress_callback=observe)
    assert not jobs and [v for v, _ in stages] == sorted(v for v, _ in stages)
    assert stages[-1][0] == 100 and any("读取元数据" in text for _, text in stages)
    status = manage_libraries({})
    assert status.scan.state == "complete" and status.scan.changed == 2 and status.scan.progress == 100
    change = files.LibraryChange(action="refresh", id="a", revision=status.revision)
    offline = state.root.rename(state.root.with_name("out"))
    assert manage_libraries({}, change).scan.library_id == "a"
    await state.chain.index_local_library(progress_callback=observe)
    assert len(jobs) == 1 and manage_libraries({}).scan.state == "queued"
    jobs.pop()()
    skipped = manage_libraries({}).scan
    assert skipped.state == "complete" and skipped.progress == 100 and "跳过 1" in skipped.message
    state.dispatcher._system_error_handler.assert_not_called()
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 2
    offline.rename(state.root)
    manage_libraries({}, change)
    jobs.pop()()
    assert manage_libraries({}).scan.state == "complete"


def test_local_scan_advances_within_second_folder(standalone: SimpleNamespace) -> None:
    """
    第二个分库包含多个批次和下一层目录。目录数增加时进度要推进，不能提早进入元数据阶段。
    """
    state = standalone
    for number in range(260):
        (state.shows / str(number) / "season").mkdir(parents=True)
    stages = []

    def observe(value: float, text: str) -> None:
        """
        保留调度器收到的实际进度，确认不暴露绝对路径。
        """
        assert str(state.shows) not in text
        stages.append((value, text))

    assert state.chain.sync_local(progress_callback=observe) == (2, 0)
    checked = [(int(value), text) for value, text in stages if "2/2" in text and "目录" in text]
    assert len({value for value, _ in checked}) >= 5
    assert "521" in checked[-1][1] and checked[-1][0] == 35
    assert all(value < 35 for value, _ in checked[:-1])
    assert [value for value, _ in stages] == sorted(value for value, _ in stages)
    assert [value for value, _ in stages if value >= 100] == [100]


@pytest.mark.parametrize("cold", [False, True])
def test_read_during_index_build(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, cold: bool) -> None:
    """在真正的目录扫描锁内暂停写入，浏览与统计继续，严格查重等待，撤权立即生效。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.application import localrefresh

    state = standalone
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    if not cold:
        assert state.chain.sync_local() == (2, 0)
    (state.root / "Later.mp4").touch()
    read = files._directory_snapshot
    waiting, resume = Event(), Event()

    def delay(path, *args):
        """只暂停第一层检查，模拟目录数量较多时有其他请求进入。"""
        if path == state.root:
            waiting.set()
            assert resume.wait(10)
        return read(path, *args)

    monkeypatch.setattr(files, "_directory_snapshot", delay)
    viewer = TokenPayload(sub=7, username="member")
    with ThreadPoolExecutor(max_workers=2) as workers:
        operation = workers.submit(state.chain.sync_local, "a")
        try:
            assert waiting.wait(5)
            view = workers.submit(state.chain.user_library, viewer, history=False).result(timeout=2)
            row, = view.libraries()
            assert row.index_state == ("indexing" if cold else None)
            assert row.item_count == (None if cold else 1)
            with mediaserver.media_library_scope(member=viewer):
                assert state.module.media_statistic()[0].movie_count == (0 if cold else 1)
            with mediaserver.media_library_scope(background=True), pytest.raises(
                    mediaserver.MediaServerQueryError, match="暂缓判断缺失"):
                state.chain.media_exists(state.film, server=library.SERVER, raise_on_query_failure=True)
            viewer.sub = 99
            assert not state.chain.user_library(viewer, history=False).libraries()
        finally:
            resume.set()
        assert operation.result(timeout=5) == (2 if cold else 1, 0)
    viewer.sub = 7
    assert state.chain.user_library(viewer, history=False).libraries()[0].item_count == 2
    state.root.rename(state.root.with_name("disconnected"))
    row, = state.chain.user_library(viewer, history=False).libraries()
    assert row.index_state == "offline" and row.item_count is None


def test_dashboard_includes_only_scoped_local_counts(standalone: SimpleNamespace) -> None:
    """
    仪表板通过已验证的账号统计；没有请求作用域的分发、明确的外部服务查询均不计入本地库。
    """
    from app.api.endpoints import dashboard
    from app.application.dashboard import DashboardQueryService
    from app.chain.dashboard import DashboardChain

    chain = object.__new__(DashboardChain)
    chain._module_dispatcher = standalone.dispatcher
    monthly = SimpleNamespace(movies=0, tv_shows=0, episodes=0, music=0)
    query = DashboardQueryService(repository=SimpleNamespace(monthly_media_statistics=lambda: monthly),
                                  media_statistics=chain.media_statistic)
    admin = SimpleNamespace(id=1, is_superuser=True)
    stats = dashboard.statistic(service=query, _=admin)
    assert (stats.movie_count, stats.tv_count, stats.episode_count) == (1, 1, 2)
    assert dashboard.statistic(name=library.SERVER, service=query, _=admin).movie_count == 1
    assert not dashboard.statistic(name="external", service=query, _=admin).movie_count
    assert not chain.media_statistic()
    member = SimpleNamespace(id=7, is_superuser=False)
    visible = dashboard.statistic(service=query, _=member)
    assert visible.movie_count == 1 and not visible.tv_count
    assert dashboard.statistic2("", service=query).episode_count == 2
    assert not chain.media_statistic()


def test_music_album_and_recording_use_host_tags(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    实际读取两份带标签的静音 WAV，检验音乐开关、整专曲数、单曲冲突和目录隔离。
    """
    import wave

    from mutagen.id3 import TALB, TIT2, TPE1, TRCK
    from mutagen.wave import WAVE

    from app.domain.context import MusicInfo

    state = standalone
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    for number in (1, 2):
        path = state.root / f"song{number}.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", ""))
            audio.writeframes(bytes(16000))
        tagged = WAVE(path)
        tagged.add_tags()
        for frame in (TALB(text="样例专辑"), TIT2(text=f"样例曲目{number}"), TPE1(text="测试艺人"), TRCK(text=str(number))):
            tagged.tags.add(frame)
        tagged.save()
    assert state.chain.sync_local() == (3, 0)
    album = MusicInfo(music_type="album", title="样例专辑", artists=["测试艺人"], total_tracks=2)
    song = MusicInfo(title="样例曲目2", artists=["测试艺人"], album="样例专辑", track_number=2)
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        catalog = state.module.get_instance()
        assert catalog.statistic().music_count == 2
        parent = catalog.exists(album).itemid
        track = catalog.exists(song).itemid
        assert catalog.view.require(track).parent_id == parent
        assert [row.item_id for row in catalog.view.search_library("曲目2", ["音乐"], 10)] == [track]
        assert catalog.view.browse(parent_id=parent, offset=0, limit=10).total_count == 2
        album.total_tracks = 3
        song.artists = ["另一位"]
        assert not catalog.exists(album) and not catalog.exists(song)
    with mediaserver.media_library_scope(member=TokenPayload(sub=8)):
        assert state.module.get_instance().statistic().music_count == 0
    with state.sessions() as db:
        row = db.query(MediaServerItem).filter_by(item_type=MediaType.MUSIC.value).one()
        assert row.note["song_count"] == 2 and len(row.note["versions"]) == 2
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    assert track not in library.LocalLibrary(TokenPayload(sub=7), history=False).items
    assert state.chain.sync_local() == (0, 1)
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    assert track in library.LocalLibrary(TokenPayload(sub=7), history=False).items
    assert all((state.root / f"song{i}.wav").is_file() for i in (1, 2))


def test_music_playback_progress_excluded_from_playing_and_preserves_resume(
    standalone: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    音乐曲目记录播放进度后仍保留详情续播点，但不得出现在继续观看中或挤占影视名额。
    """
    import wave

    from mutagen.id3 import TALB, TIT2, TPE1, TRCK
    from mutagen.wave import WAVE

    from app.application import localwatch
    from app.db.adapters.localwatch import TransactionalWatchRepository
    from app.db.models.user import User

    state = standalone
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    with state.sessions.begin() as session:
        session.add(User(id=7, name="alice"))
    for number in (1, 2):
        path = state.root / f"resume-song{number}.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", ""))
            audio.writeframes(bytes(16000))
        tagged = WAVE(path)
        tagged.add_tags()
        for frame in (
            TALB(text="续播专辑"),
            TIT2(text=f"续播曲目{number}"),
            TPE1(text="测试艺人"),
            TRCK(text=str(number)),
        ):
            tagged.tags.add(frame)
        tagged.save()
    state.chain.sync_local()

    viewer = TokenPayload(sub=7, username="alice")
    view = state.chain.user_library(viewer, history=False)
    movie = next(row for row in view.items.values() if row.item_type == "Movie")
    album = next(row for row in view.items.values() if row.item_type == "MusicAlbum")
    tracks = sorted(
        (row for row in view.items.values() if row.item_type == "Audio"),
        key=lambda row: row.track_number or 0,
    )
    assert len(tracks) == 2
    del view

    repository = TransactionalWatchRepository(state.sessions)
    monkeypatch.setattr(localwatch, "_repository", repository)
    repository.write(
        "alice",
        {
            movie.item_id: {"position": 600, "duration": 1000, "updated": 1},
            tracks[0].item_id: {"position": 500, "duration": 2000, "updated": 10},
            tracks[1].item_id: {"position": 900, "duration": 2000, "updated": 20},
        },
    )

    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    original_watch_keys = library._CardPages.watch_keys
    enumerate_library = Mock(side_effect=AssertionError("新版索引清单下续播不能枚举全库条目"))
    monkeypatch.setattr(library._CardPages, "watch_keys", enumerate_library)

    # 1. 新版清单 + 独立观看表：更晚播放的音乐不出现在继续观看，且不挤占影视名额
    with state.chain.member_scope(viewer):
        playing_rows = state.chain.playing(library.SERVER, count=1)
        assert [row.item_id for row in playing_rows] == [movie.item_id]
        # 音乐详情与专辑曲目仍完整保留播放断点，支持专辑内继续播放
        track_detail = state.chain.item_detail(library.SERVER, tracks[1].item_id)
        assert track_detail.resume_position_ms == 900
        album_tracks = state.chain.browse_items(library.SERVER, parent_id=album.item_id, start_index=0, limit=10)
        resume_by_id = {row.item_id: row.resume_position_ms for row in album_tracks.items}
        assert resume_by_id[tracks[0].item_id] == 500
        assert resume_by_id[tracks[1].item_id] == 900
    enumerate_library.assert_not_called()

    # 2. 模拟升级前遗留的旧版持久化清单（缺少 music 字段）：仍须越过音乐返回更早的影视条目
    folder_index = library._folder_index(state.chain.user_library(viewer, history=False).folders[0])
    assert folder_index._pages is not None
    folder_index._pages._music.clear()
    folder_index._pages.music_indexed = False
    with state.chain.member_scope(viewer):
        legacy_manifest_rows = state.chain.playing(library.SERVER, count=1)
        assert [row.item_id for row in legacy_manifest_rows] == [movie.item_id]

    # 3. 旧用户配置回退路径（独立观看表不可用时）：同样跳过音乐并返回影视条目
    monkeypatch.setattr(library._CardPages, "watch_keys", original_watch_keys)
    monkeypatch.setattr(localwatch, "_repository", None)
    config = localwatch.get_configured_user_configuration()
    config.set("alice", "LibraryWatch." + movie.item_id, {"position": 600, "duration": 1000, "updated": 1})
    config.set("alice", "LibraryWatch." + tracks[0].item_id, {"position": 500, "duration": 2000, "updated": 10})
    config.set("alice", "LibraryWatch." + tracks[1].item_id, {"position": 900, "duration": 2000, "updated": 20})
    with state.chain.member_scope(viewer):
        fallback_rows = state.chain.playing(library.SERVER, count=1)
        assert [row.item_id for row in fallback_rows] == [movie.item_id]

    # 4. 全量视图路径（包含音乐与影视断点时）：home(resume=True) 仍排除音乐条目
    full_view = library.LocalLibrary(viewer, history=True)
    assert any(item.item_type == "Audio" and item.resume_position_ms for item in full_view.items.values())
    assert [row.item_id for row in full_view.home(5, resume=True)] == [movie.item_id]


def test_host_search_and_wallpapers_are_member_only(standalone: SimpleNamespace) -> None:
    """
    未绑定身份或只处于全局任务的插件不能提取本地壁纸，显式成员只得到自己的缩略图入口。
    """
    state = standalone
    (state.root / "Film-fanart.jpg").write_bytes(b"preview")
    assert not state.module.mediaserver_latest_images(None)
    with mediaserver.media_library_scope(background=True):
        assert not state.module.mediaserver_latest_images(None)
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        assert not state.chain.search_library("连续剧")
        result, = state.chain.search_library("电影甲")
        assert result.item_id == state.chain.latest(library.SERVER)[0].item_id
        image, = state.module.mediaserver_latest_images(None)
        assert result.item_id in image and "index=-2" in image and str(state.root) not in image
    with mediaserver.media_library_scope(member=TokenPayload(sub=8)):
        assert not state.module.mediaserver_latest_images(None)
        assert not state.chain.search_library("电影甲")


def _sample_movie(path: Path) -> None:
    """
    生成八秒静音测试视频。无本机 FFmpeg 时仍保留业务和字节范围用例，解码验证单独执行。
    """
    import shutil
    import subprocess

    if binary := shutil.which("ffmpeg"):
        subprocess.run([binary, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=8:d=8",
                        "-an", "-c:v", "mpeg4", "-movflags", "+faststart", str(path)], check=True, timeout=20)
    else:
        path.write_bytes(b"isolated-local-library-sample" * 128)


def _restart_library(state: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """移除所有进程内目录快照后，仅从本次 SQLite 数据库恢复播放状态。"""
    from app.application import localwatch
    from app.application.security.userconfig import UserConfigurationService
    from app.db.adapters.configuration import TransactionalUserConfigurationRepository
    from app.db.oper.userconfig import UserConfigOper

    state.module.stop()
    files.scan.cache_clear()
    files._storage_tree.cache_clear()
    files._nfo.cache_clear()
    snapshot = object.__new__(UserConfigOper)
    snapshot.__init__()
    repository = TransactionalUserConfigurationRepository(state.sessions, snapshot)
    repository.load_snapshot()
    config = UserConfigurationService(repository)
    monkeypatch.setattr(localwatch, "get_configured_user_configuration", lambda: config)


def _delivery_chains(state: SimpleNamespace, inbox: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """
    连接真实下载、订阅、完成及观看记录事务，仅替换外部来源、下载器、通知和统计上报。
    """
    from app.application.directory import DirectoryHelper
    from app.chain.download import DownloadChain
    from app.chain.subscribe.facade import SubscribeChain
    from app.db.adapters.history.download import TransactionalDownloadHistoryRepository
    from app.db.adapters.subscription import TransactionalSubscriptionRepository
    from app.schemas.message import Message
    from app.schemas.system import TransferDirectoryConf
    from app.startup.composition import subscription

    def restart() -> None:
        """重建本地媒体、存储和成员快照。"""
        _restart_library(state, monkeypatch)

    restart()
    monkeypatch.setattr(DirectoryHelper, "get_download_dirs", lambda _self: [
        TransferDirectoryConf(name="样例", priority=1, storage="local", download_path=str(inbox))])
    monkeypatch.setattr("app.chain.download.submission.MediaChain", lambda: SimpleNamespace(supplement_tmdb_info=lambda info, _meta: info))
    monkeypatch.setattr(subscription, "SessionFactory", state.sessions)
    monkeypatch.setattr(subscription, "_publish_completed", Mock())
    monkeypatch.setattr(subscription, "_publish_modified_sync", Mock())
    download = object.__new__(DownloadChain)
    download.media_server_repository = state.chain.media_server_repository
    download._module_dispatcher = state.dispatcher
    download.eventmanager = Mock()
    download.eventmanager.send_event.return_value = None
    download.post_message = Mock()
    download._submit_download_added_task = Mock()
    download.download_history_repository = TransactionalDownloadHistoryRepository(sync_session=state.sessions,
                                                                                 async_session=Mock())
    download.download_torrent = Mock(return_value=(b"isolated-test-content", "test", []))
    download.download = Mock(return_value=("isolated", "fixture-hash", "Original", "添加下载成功"))
    monkeypatch.setattr("app.chain.subscribe.refresh.DownloadChain", lambda: download)
    subscribe = object.__new__(SubscribeChain)
    subscribe.subscription_repository = TransactionalSubscriptionRepository(state.sessions, Mock())
    subscribe.subscription_completion_scope = subscription.subscription_completion_scope
    subscribe.sync_subscription_mutation_scope = subscription.sync_subscription_mutation_scope
    subscribe.eventmanager = download.eventmanager
    subscribe.post_message = Mock()
    subscribe._SubscribeChain__build_completion_notification = Mock(return_value=Message(title="已完成"))
    subscribe._SubscribeChain__report_completed = Mock(return_value=True)
    state.chain.eventmanager = download.eventmanager
    return SimpleNamespace(download=download, subscribe=subscribe, restart=restart, completion=subscription._publish_completed)


def _transfer_and_scrape(state: SimpleNamespace, meta: MetaVideo, info: MediaInfo, source: Path,
                         target: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    测试实际冻结计划、复制和刮削落盘。两条变更提示交由同一队列处理，不在用例里主动同步库。
    """
    from app.application import localrefresh
    from app.application.transfer.workflow import TransferPlanningInput
    from app.chain.scraping import ScrapingChain, ScrapingConfig
    from app.modules.filemanager.storages.local import LocalStorage
    from app.modules.filemanager.transhandler import TransHandler
    from app.runtime.events import Event
    from app.schemas.types import EventType, ScrapingTarget

    storage = LocalStorage()
    item = storage.get_item(source)
    handler = TransHandler()
    monkeypatch.setattr("app.modules.filemanager.transhandler.eventmanager.send_event", Mock(return_value=None))
    plan = TransferPlanningInput(source_fileitem=item.model_dump(mode="json"), target_path=str(target),
                                 target_storage="local", requested_transfer_type="copy", need_scrape=True)
    checkpoint = handler.plan_transfer(plan, meta=meta, mediainfo=info, source_oper=storage, target_storage="local",
                                       target_path=target, transfer_type="copy", need_scrape=True, need_rename=True,
                                       need_notify=False, overwrite_mode="never", episodes_info=None, preview=False)
    final = Path(checkpoint.final_target_path)
    assert final.is_relative_to(target) and not final.exists()
    result = handler.execute_transfer_plan(checkpoint, meta=meta, mediainfo=info, source_oper=storage, target_oper=storage)
    assert result.success and result.need_scrape and final.read_bytes() == source.read_bytes()
    jobs = []
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    state.chain.refresh_after_transfer(Event(EventType.TransferComplete, {
        "transferinfo": result, "fileitem": item, "meta": meta, "mediainfo": info,
    }))
    scraper = object.__new__(ScrapingChain)
    scraper.scraping_policies = ScrapingConfig()
    scraper.storagechain = SimpleNamespace(get_file_item=lambda storage, path: LocalStorage().get_item(path),
                                           upload_file=storage.upload)
    scraper.metadata_nfo = lambda meta, **kwargs: MediaScraperHelper.get_metadata_nfo(**kwargs)
    scraper._submit_mediaserver_refresh = state.module.mediaserver_refresh_items
    tv = info.type == MediaType.TV
    with scraper._nfo_refresh_batch():
        if tv:
            scraper._scrape_nfo_generic(storage.get_item(target), meta, info, ScrapingTarget.TV)
        scraper._scrape_nfo_generic(storage.get_item(final), meta, info, ScrapingTarget.EPISODE if tv else ScrapingTarget.MOVIE,
                                    parent_fileitem=storage.get_item(final.parent), season_number=1 if tv else None,
                                    episode_number=2 if tv else None)
    assert final.with_suffix(".nfo").is_file() and len(jobs) == 1
    jobs.pop()()
    assert queue.status.state == "complete" and queue.status.changed == 1
    return final


def _verify_local_resume(state: SimpleNamespace, user: TokenPayload, work: str, content: bytes,
                         restart, monkeypatch: pytest.MonkeyPatch, tv: bool) -> None:
    """
    两个隔离的 HTTP 客户端验证清单、字节范围、重载续播、已看、迟到回调与换集。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as routes

    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(routes, "MediaServerChain", lambda: state.chain)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1/mediaserver")
    for dependency in (routes.require_library, routes.require_library_image, routes.require_library_stream):
        app.dependency_overrides[dependency] = lambda: user
    app.dependency_overrides[routes.get_optional_mediaserver_favorite_service] = lambda: None
    base = "http://testserver/api/v1/mediaserver/"
    with TestClient(app, base_url=base) as first:
        params = {"server": library.SERVER, "itemid": work}
        detail = first.get("detail", params=params).json()["data"]
        assert detail["item_id"] == work
        if tv:
            episodes = first.get("episodes", params=params).json()["data"]["1"]
            assert set(episodes) == {"1", "2", "3"}
            params["itemid"] = episodes["2"]
        manifest = first.get("stream-info", params=params).json()["data"]
        url = manifest["content_url"]
        assert first.get(url).content == content
        stream = first.get(url, headers={"Range": "bytes=16-63"})
        assert stream.status_code == 206 and stream.content == content[16:64]
        report = dict(server=library.SERVER, item_id=params["itemid"], media_source_id=manifest["media_source_id"],
                      play_session_id=manifest["play_session_id"], seq=1, state="stopped", position_ms=3200, duration_ms=8000)
        assert first.post("progress", json=report).json()["data"]["reported"]
    restart()
    with TestClient(app, base_url=base) as second:
        resumed = second.get("stream-info", params=params).json()["data"]
        assert resumed["resume_position_ms"] == 3200 and resumed["play_session_id"] != report["play_session_id"]
        assert not second.post("progress", json=dict(report, seq=2)).json()["data"]["reported"]
        report.update(play_session_id=resumed["play_session_id"], position_ms=7980)
        assert second.post("progress", json=report).json()["data"]["reported"]
        assert second.get("detail", params=params).json()["data"]["played"]
        assert not second.post("progress", json=dict(report, seq=3, position_ms=20)).json()["data"]["reported"]
        if tv:
            third = second.get("stream-info", params=dict(params, itemid=episodes["3"])).json()["data"]
            assert third["episode_number"] == 3 and not third["resume_position_ms"]
        user.sub = 999
        assert second.get(url).status_code == 404


@pytest.mark.parametrize("tv", [False, True], ids=["movie", "series"])
def test_independent_delivery_to_resume(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tv: bool) -> None:
    """
    只配置 MP 本地服务的两个独立场景。从发现、订阅、真实批选和下载历史到整理、刮削、自动入库和观看。
    """
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.api.dependencies import locallibrary
    from app.api.endpoints import media as discovery
    from app.application.subscription.cards import MediaStatusService
    from app.application.subscription.contract import SubscriptionIdentity, SubscriptionPatch
    from app.db.models.subscribehistory import SubscribeHistory
    from app.db.oper.mediaserver import MediaServerOper
    from app.db.oper.subscribe import SubscribeOper
    from app.domain.context import Context, TorrentInfo
    from app.schemas.media import MediaStatusQuery
    from app.workflow.actions.add_download import AddDownloadAction

    state = standalone
    inbox = state.root.parent / "inbox"
    inbox.mkdir()
    (state.root / "Film.mp4").unlink()
    (state.root / "Film.nfo").unlink()
    target = state.shows if tv else state.root
    info = state.tv if tv else state.film
    info.year = "2024"
    user = TokenPayload(sub=8 if tv else 7, username="alice")
    chains = _delivery_chains(state, inbox, monkeypatch)
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(discovery, "get_media_mapping_port", lambda: None)
    monkeypatch.setattr("app.workflow.actions.add_download.DownloadChain", lambda: chains.download)
    actor = SimpleNamespace(id=user.sub, name=user.username, is_superuser=False, permissions={"library": True})
    season = 1 if tv else None
    query = MediaStatusQuery(media_source=info.media_source, media_id=info.media_id, title=info.title,
                             year=info.year, mtype=info.type, season=season)

    async def card():
        """
        从发现 API 查询实际 SQLite 投影和当前账号的本地可见条目。
        """
        engine = create_async_engine(f"sqlite+aiosqlite:///{inbox.parent / 'standalone.db'}")
        try:
            async with AsyncSession(engine) as session:
                status = MediaStatusService(MediaServerOper(session), SubscribeOper(session))
                return (await discovery.media_status([query], status, actor))[0]
        finally:
            await engine.dispose()

    assert not service._config_loader(None) and settings.LOCAL_EXISTS_SEARCH is False
    with state.sessions() as db:
        assert not db.query(MediaServerItem).count()
    before = asyncio.run(card())
    assert bool(before.item_id) == tv and not before.subscribed
    identity = SubscriptionIdentity(media_source=info.media_source, media_id=info.media_id, type=info.type.value, season=season)
    payload = SubscriptionPatch(dict(name=info.title, year=info.year, type=info.type.value, state="R", season=season,
                                     media_source=info.media_source, media_id=info.media_id,
                                     total_episode=3 if tv else None, start_episode=1, lack_episode=1, username="alice"))
    repository = chains.subscribe.subscription_repository
    sub_id, _ = repository.add(identity, payload, username="alice")
    sub = repository.get(sub_id)
    assert sub and asyncio.run(card()).subscribed
    meta = MetaVideo("连续剧乙 S01E02" if tv else "电影甲 2024")
    ready, gaps = chains.subscribe.resolve_subscribe_missing(sub, meta, info)
    assert not ready
    if tv:
        assert gaps["tmdb:92"][1].episodes == [2]
    candidates = []
    for number in ([1, 2, 3] if tv else [1, 2]):
        title = f"连续剧乙 S01E{number:02d}" if tv else f"电影甲 2024 {number}080p"
        candidates.append(Context(meta_info=MetaVideo(title), media_info=info,
                                  torrent_info=TorrentInfo(title=title, site_name="样例", enclosure="https://fixture.invalid/input")))
    downloaded, left = chains.download.batch_download(contexts=candidates, no_exists=gaps, save_path=str(inbox))
    assert not left and len(downloaded) == 1
    assert not tv or downloaded[0].selected_episodes == [2]
    chains.download.download.assert_called_once()
    assert chains.download.download_history_repository.get_by_hash("fixture-hash")
    source = inbox / ("Series.S01E02.mp4" if tv else "Film.mp4")
    _sample_movie(source)
    final = _transfer_and_scrape(state, meta, info, source, target, monkeypatch)
    ready, gaps = chains.subscribe.resolve_subscribe_missing(sub, meta, info)
    assert ready and not gaps
    chains.subscribe.finish_subscribe_or_not(sub, meta, info, lefts=gaps, force=ready)
    chains.completion.assert_called_once()
    assert repository.get(sub_id) is None
    with state.sessions() as db:
        assert db.query(SubscribeHistory).one().media_id == info.media_id
        record = db.query(MediaServerItem).filter_by(media_id=info.media_id).one()
        if tv:
            assert record.seasoninfo == {"1": [1, 2, 3]}
        work = record.item_id
    after = asyncio.run(card())
    assert (after.item_id, after.server, after.subscribed) == (work, library.SERVER, False)
    assert AddDownloadAction("only-missing")._skip_existing(info, meta)
    chains.download.download.assert_called_once()
    assert library.LocalLibrary(user).home(1)[0].item_id == work
    _verify_local_resume(state, user, work, final.read_bytes(), chains.restart, monkeypatch, tv)


def test_scheduled_index_keeps_new_events(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    扫描时新到达的整理事件合并为一次增量刷新，排队耗时从第一次事件开始计算。
    """
    from app.application import localrefresh

    jobs = []
    changed = standalone.shows / "Series.S01E02.mkv"
    refresh = Mock()
    queue = localrefresh.LocalRefreshQueue(refresh, files.settings_present, standalone.chain.sync_local)
    clock = iter([1.0, 3.0, 3.5])
    trace = Mock()
    monkeypatch.setattr(localrefresh, "monotonic", lambda: next(clock))
    monkeypatch.setattr(localrefresh, "logger", trace)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))

    def scan() -> None:
        """
        模拟校准期间到达两个相同事件和一次到期时钟。
        """
        queue.request([changed])
        queue.request([changed])
        assert not jobs and not queue.run_scheduled(scan)

    assert queue.run_scheduled(scan) and len(jobs) == 1
    jobs.pop()()
    refresh.assert_called_once_with({changed})
    assert trace.debug.call_args.args[1:] == (1, 0, 2.0, 0.5)
    standalone.config.write_text("[]")
    assert not standalone.chain.local_index_enabled()


@pytest.mark.parametrize("retry", [False, True])
def test_local_refresh_overflow_calibrates_and_keeps_later_changes(
    standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    """
    普通积压和失败重试均受路径上限约束。完整校准期间到达的新事件仍单独处理。
    """
    from app.application import localrefresh

    jobs = []
    paths = [standalone.shows / f"Changed-{number}.mkv" for number in range(7)]
    incremental = Mock()
    calibrate = Mock()
    queue = localrefresh.LocalRefreshQueue(incremental, files.settings_present, calibrate)
    monkeypatch.setattr(localrefresh, "_MAX_PENDING_PATHS", 3)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))

    def refresh(batch) -> None:
        """
        模拟前一批校准失败，且等待期间又到达两条变更。
        """
        if batch == set(paths[:2]):
            queue.request(paths[2:4])
            raise OSError("fixture")

    incremental.side_effect = refresh
    calibrate.side_effect = lambda _: queue.request([paths[6]])
    if retry:
        queue.request(paths[:2])
    else:
        queue.request(paths[:6])
        assert queue._requested == {None} and not queue._paths
    assert len(jobs) == 1
    jobs.pop()()
    calibrate.assert_called_once_with(None)
    assert [call.args[0] for call in incremental.call_args_list] == (
        [set(paths[:2]), {paths[6]}] if retry else [{paths[6]}]
    )
    assert not jobs and not queue._requested and not queue._paths


@pytest.fixture
def stored_library(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """三个互不共享的存储账号提供相同的虚拟目录。只替换底层文件访问，不创建镜像挂载。"""
    from io import BytesIO

    from app.adapters.system import readonlystorage
    from app.schemas.exception import StorageQueryError
    from app.schemas.file import FileItem
    from app.schemas.system import StorageConf

    state = standalone
    state.config.write_text(json.dumps({"enabled": True, "folders": []}))
    stores = {"nas-a": "smb", "cloud-b": "u115", "cloud-c": "alipan"}
    state.accounts = [StorageConf(id=key, type=kind, name=key, config={"private": "hidden"})
                      for key, kind in stores.items()]
    base = state.root
    state.data = {key: {
        base: None,
        base / "Film.mp4": key.encode() * 50,
        base / "Film.nfo": f"<movie><title>{key}</title><mpaa>G</mpaa><tmdbid>{100 + n}</tmdbid></movie>".encode(),
        base / "poster.jpg": b"poster-" + key.encode(),
        base / "Film.zh.srt": b"caption-" + key.encode(),
        base / "Unrelated.srt": b"ignored",
        base / "TV": None,
        base / "TV/tvshow.nfo": b"<tvshow><title>Serie</title><tmdbid>92</tmdbid></tvshow>",
        base / "TV/Show.S01E01.mkv": b"one", base / "TV/Show.S01E03.mkv": b"three",
    } for n, key in enumerate(stores)}
    state.offline = set()
    state.listed = []

    def get(storage, path):
        """精确返回文件或目录信息，包含模拟的提供方私有字段以核对输出隔离。"""
        if path not in state.data[storage]:
            return None
        data = state.data[storage][path]
        return FileItem(storage=storage, type="dir" if data is None else "file", path=str(path),
                        name=path.name, size=len(data) if data is not None else None,
                        fileid="private-object-" + path.name, modify_time=7, pickcode="private-pickcode")

    def children(item):
        """中途离线的子目录不能用部分结果替代完整快照。"""
        state.listed.append((item.storage, Path(item.path)))
        if item.storage in state.offline and item.name == "TV":
            raise StorageQueryError("临时不可用")
        return [get(item.storage, path) for path in state.data[item.storage] if path.parent == Path(item.path)]

    def opened(item):
        """用可定位流模拟 SMB，无完整文件下载。"""
        data = state.data[item.storage][Path(item.path)]
        return BytesIO(data), len(data)

    state.reader = SimpleNamespace(get_file_item_strict=get, list_files_strict=children,
                                   supports_file_stream=lambda _: True, open_file_stream=opened,
                                   get_file_stream_url=lambda _: None)
    monkeypatch.setattr(readonlystorage, "_accounts", lambda: state.accounts)
    monkeypatch.setattr(readonlystorage, "_reader", lambda: state.reader)
    _restart_library(state, monkeypatch)
    state.folders = {}
    for n, key in enumerate(stores):
        folder = files.library_settings({7+n: "member"}, files.LibraryChange(
            action="save", name=key, root=str(base), storage=key, users=[7+n],
            revision=files.library_settings({}).revision,
        )).folders[-1]
        assert folder.storage_type == stores[key]
        state.folders[key] = folder
    yield state
    files._storage_tree.cache_clear()


def test_storage_progress_includes_inline_metadata(stored_library: SimpleNamespace) -> None:
    """
    SMB 在列目录时已读取元数据。深层展开、复扫和缩库时均只遍历一次，不能回退或提前完成。
    """
    state = stored_library
    files_by_path = state.data["nas-a"]
    branch = state.root / "extra"
    files_by_path[branch] = None
    for number in range(30):
        files_by_path[branch / str(number)] = None
    stages = []

    def observe(value: float, text: str) -> None:
        """
        检查所有阶段共享的进度以及本次分库的真实枚举计数。
        """
        assert str(state.root) not in text
        stages.append((value, text))

    for count in (33, 33, 3):
        if count == 3:
            for number in range(30):
                del files_by_path[branch / str(number)]
        stages.clear()
        state.listed.clear()
        state.chain.sync_local(state.folders["nas-a"].id, progress_callback=observe)
        assert len(state.listed) == len(set(state.listed)) == count
        checked = [(value, text) for value, text in stages if "1/1" in text and "目录" in text]
        assert checked[0][0] < checked[1][0] < checked[-1][0]
        assert checked[-1][0] == 62 and str(count) in checked[-1][1]
        assert all(value < 62 for value, _ in checked[:-1])
        assert [value for value, _ in stages] == sorted(value for value, _ in stages)
        assert stages[-2][0] == 95 and stages[-1][0] == 100


def test_storage_first_scan_counts_unopened_subtrees(stored_library: SimpleNamespace) -> None:
    """
    首扫按深度优先遍历多层分组，尚未展开的同级分组不能按单个空目录计算。
    """
    state = stored_library
    data = state.data["nas-a"]
    # 包含夹具自带的 TV 分组，让十棵子树大小完全相同。
    for group in range(10):
        base = state.root / (f"group-{group}" if group else "TV")
        data[base] = None
        for number in range(20):
            data[base / str(number)] = None
    checks = []

    def observe(value: float, text: str) -> None:
        """按扫描顺序采样本次任务的目录阶段。"""
        if text.startswith("分库 1/1"):
            checks.append(value)

    state.chain.sync_local(state.folders["nas-a"].id, progress_callback=observe)
    assert len(state.listed) == len(set(state.listed)) == 211
    assert checks == sorted(checks)
    # 根目录已检查，第五棵完整子树结束时，剩下的五棵仍应占分组工作的另一半。
    assert checks[1 + 5 * 21] == pytest.approx((checks[1] + checks[-1]) / 2)


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_storage_scan_restarts_off_request(stored_library: SimpleNamespace,
                                                       monkeypatch: pytest.MonkeyPatch, committed: bool) -> None:
    """
    只有首建才登记恢复任务。重启后已有索引能在 SMB 阻塞、合并刷新及停止期间持续浏览。
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.api.dependencies.locallibrary import manage_libraries
    from app.application import localrefresh

    state = stored_library
    if committed:
        assert state.chain.sync_local() == (6, 0)
    _restart_library(state, monkeypatch)
    viewer = TokenPayload(sub=7)
    jobs = []

    def submit(job):
        """按宿主线程池的规则复制上下文，防止旧成员身份干扰独立任务。"""
        from contextvars import copy_context

        context = copy_context()
        jobs.append(lambda: context.run(job))

    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=submit))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    state.listed.clear()

    def visible() -> tuple[str | None, int | None]:
        """只检查成员可见的单个分库，不接触其他存储的标题。"""
        row, = state.chain.user_library(viewer, history=False).libraries()
        return row.index_state, row.item_count

    initial = (None, 2) if committed else ("indexing", None)
    change = files.LibraryChange(action="refresh", id=state.folders["nas-a"].id, revision=manage_libraries({}).revision)
    with state.chain.member_scope(viewer):
        assert visible() == initial
    assert visible() == initial
    if committed:
        assert not jobs and manage_libraries({}).scan.state == "idle"
        assert manage_libraries({}, change).scan.state == "queued"
    assert not state.listed and len(jobs) == 1
    assert manage_libraries({}).scan.state == "queued"
    waiting, resume = Event(), Event()
    children = state.reader.list_files_strict

    def delayed(item):
        """等待发布停止信号，期间不能由第二个请求再进入目录枚举。"""
        waiting.set()
        assert resume.wait(8)
        return children(item)

    state.reader.list_files_strict = delayed
    stopped = (None, 2) if committed else ("offline", None)
    with ThreadPoolExecutor(max_workers=2) as workers:
        operation = workers.submit(jobs.pop())
        try:
            assert waiting.wait(3)
            assert workers.submit(visible).result(2) == initial
            assert workers.submit(manage_libraries, {}, change).result(2).scan.state == "running"
            assert workers.submit(manage_libraries, {}).result(2).scan.state == "running"
            assert not queue._requested
            assert localrefresh.stop_local_scan().state == "stopped"
            assert workers.submit(visible).result(2) == stopped
        finally:
            resume.set()
        operation.result(3)
    assert not jobs and visible() == stopped
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == (6 if committed else 0)
    assert manage_libraries({}, change).scan.state == "queued"
    jobs.pop()()
    assert visible() == (None, 2) and not jobs
    assert {storage for storage, _ in state.listed} == {"nas-a"}


@pytest.mark.parametrize("stop", [False, True])
def test_committed_browse_during_publish(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                         stop: bool) -> None:
    """
    本机重启后复用已提交版本，写库前只读旧页，停止时不发布未入库的卡片。
    """
    from app.application import localrefresh

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    jobs = []
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    viewer = TokenPayload(sub=7, username="viewer")
    listing = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", listing)

    def titles() -> set[str]:
        """
        核对分页计数与卡片来自同一批结果。
        """
        view = state.chain.user_library(viewer, paged=True)
        page = view.browse_items(start_index=0, limit=36)
        assert page.total_count == len(page.items)
        return {row.title for row in page.items}

    assert titles() == {"电影甲"} and not jobs and not listing.called
    (state.root / "Arrival.mp4").touch()

    def before_commit(value: float, text: str) -> None:
        """
        暂停在目录和卡片均已生成但尚未写入数据库的阶段。
        """
        if value == 95:
            assert text and titles() == {"电影甲"}
            if stop:
                queue.stop_scan()

    result = state.chain.sync_local("a", progress_callback=before_commit)
    assert result == (None if stop else (1, 0))
    expected = {"电影甲"} if stop else {"电影甲", "Arrival"}
    assert titles() == expected
    _restart_library(state, monkeypatch)
    assert titles() == expected and not jobs
    state.config.write_text("[]")
    assert not titles()


@pytest.mark.parametrize("event", [False, True])
def test_failed_commit_keeps_old_index_and_defers_missing(standalone: SimpleNamespace,
                                                         monkeypatch: pytest.MonkeyPatch, event: bool) -> None:
    """
    子目录变更不修改根目录时间。数据库拒绝提交后重启也不能用旧季集判断缺失。
    """
    from app.application import localrefresh

    state = standalone
    season = state.shows / "Season 1"
    season.mkdir()
    sibling = state.shows / "Other"
    sibling.mkdir()
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    assert state.chain.sync_local() == (2, 0)
    (season / "Series.S01E02.mp4").touch()
    with monkeypatch.context() as patch:
        patch.setattr(state.chain.media_server_repository, "replace_local", Mock(side_effect=OSError("rollback")))
        with pytest.raises(OSError, match="rollback"):
            state.chain.sync_local("b", scheduled=True)
    _restart_library(state, monkeypatch)
    queue.status = localrefresh.LocalScanStatus()
    viewer = TokenPayload(sub=8)
    view = state.chain.user_library(viewer, history=False)
    assert sorted(row.episode_number for row in view.items.values() if row.item_type == "Episode") == [1, 3]
    assert queue.status.state == "idle"
    with mediaserver.media_library_scope(background=True), pytest.raises(mediaserver.MediaServerQueryDeferred):
        state.chain.media_exists(state.tv, server=library.SERVER, raise_on_query_failure=True)
    if event:
        # 新事件来自别的子目录，必须同时处理上次没有提交的第 2 集。
        target = sibling / "Another.mp4"
        target.touch()
        state.chain.refresh_local_paths({target})
        assert queue.status.changed == 2
    else:
        assert state.chain.sync_local("b", scheduled=True) == (1, 0)
    _restart_library(state, monkeypatch)
    with mediaserver.media_library_scope(background=True):
        assert state.chain.media_exists(state.tv, server=library.SERVER, raise_on_query_failure=True).seasons == {1: [1, 2, 3]}


@pytest.mark.parametrize("evict", ["cards", "directories"])
def test_independent_index_eviction_keeps_committed_page(standalone: SimpleNamespace,
                                                        monkeypatch: pytest.MonkeyPatch, evict: str) -> None:
    """
    目录与卡片分别按最近访问时间释放。任意一侧先释放后，仍可以恢复原有页面而无需请求扫描。
    """
    from app.application import localrefresh

    state = standalone
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    jobs = []
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    assert state.chain.sync_local() == (2, 0)
    viewer = TokenPayload(sub=7)
    if evict == "cards":
        library._index.cache_clear()
    else:
        files.scan.cache_clear()
    listing = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", listing)
    page = state.chain.user_library(viewer, paged=True).browse_items(start_index=0, limit=36)
    assert [item.title for item in page.items] == ["电影甲"] and not jobs and not listing.called


@pytest.mark.parametrize("missing", ["cards", "manifest", "directories"])
def test_cache_loss_recovers_only_affected_library(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                                 missing: str) -> None:
    """
    模拟磁盘或 Redis 清理掉一份缓存，其他分库仍然可读且不触发扫描。
    """
    from app.application import localrefresh

    state = standalone
    jobs = []
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    assert state.chain.sync_local() == (2, 0)
    folder = files.folders(7)[0]
    index = library._folder_index(folder)
    if missing == "manifest":
        index._checkpoint._path.write_text("invalid")
    elif missing == "cards":
        assert index._pages._cache(0, index._pages._blocks[0][0]).write(b"invalid")
    else:
        assert files.folder_tree(folder)._state.cache.write(b"invalid")
    _restart_library(state, monkeypatch)
    queue.status = localrefresh.LocalScanStatus()
    listing = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", listing)
    assert state.chain.user_library(TokenPayload(sub=8), history=False).libraries()[0].item_count == 1
    viewer = TokenPayload(sub=7)
    row, = state.chain.user_library(viewer, history=False).libraries()
    assert not listing.called
    if missing == "directories":
        assert row.item_count == 1 and not jobs
        assert state.chain.sync_local("a") == (0, 0)
    else:
        assert row.index_state == "indexing" and len(jobs) == 1 and queue.status.library_id == "a"
        jobs.pop()()
    assert {call.args[0] for call in listing.call_args_list} == {state.root}
    _restart_library(state, monkeypatch)
    assert state.chain.user_library(viewer, history=False).libraries()[0].item_count == 1 and not jobs


def test_scheduled_reuses_unchanged_directories(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    文件事件及周期校准只枚举变化的本地目录，保留未变化的兄弟目录和原地更新的 NFO。
    """
    state = standalone
    sibling = state.root / "sibling"
    sibling.mkdir()
    (sibling / "Existing.mp4").touch()
    assert state.chain.sync_local() == (3, 0)
    _restart_library(state, monkeypatch)
    listing = Mock(wraps=files._read_directory)
    monkeypatch.setattr(files, "_read_directory", listing)
    repo = state.chain.media_server_repository
    generations = repo.local_generations()
    with monkeypatch.context() as checks:
        checks.setattr(library._CardPages, "_cache", Mock(side_effect=AssertionError("重复读取了卡片块")))
        checks.setattr(repo, "replace_local", Mock(side_effect=AssertionError("启动了不需要的作品写事务")))
        assert state.chain.sync_local(scheduled=True) == (0, 0)
        assert repo.local_generations() == generations
    assert not listing.called
    (state.root / "Film.nfo").write_text("<movie><title>新标题</title><tmdbid>91</tmdbid></movie>")
    (state.shows / "Series.S01E02.mp4").touch()
    assert state.chain.sync_local(scheduled=True) == (2, 0)
    assert sibling not in {call.args[0] for call in listing.call_args_list}
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="91").one().title == "新标题"
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 2, 3]}


def test_unchanged_scan_repairs_missing_legacy_revision(standalone: SimpleNamespace,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同一目录指纹也须核对兼容投影回执。缺失时重新发布兼容结果，保留已有关系代号。
    """
    state = standalone
    assert state.chain.sync_local() == (2, 0)
    repo = state.chain.media_server_repository
    generations = repo.local_generations()
    with state.sessions.begin() as db:
        db.query(LocalLibraryRevision).filter_by(library="a").delete()
    publish = Mock(wraps=repo.replace_local)
    monkeypatch.setattr(repo, "replace_local", publish)
    assert set(repo.local_revisions(generations)) == {"b"}
    assert state.chain.sync_local("a", scheduled=True) == (0, 0)
    publish.assert_called_once()
    assert repo.local_generations() == generations
    assert set(repo.local_revisions(generations)) == {"a", "b"}
    assert not repo.local_revisions({**generations, "a": "expired"})


def test_verified_card_blocks_follow_metadata_owner(standalone: SimpleNamespace,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """
    删除相同版本的来源后，跨块目录的首片会迁移。旧片保留给并发读者，新片只写一次元数据。

    :param standalone: 隔离的缓存和分库
    :param monkeypatch: 每块只容纳一个编号，记录实际编码
    """
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    folder = files.LocalFolder(id="test", name="测试", root=standalone.shows)
    first, second, shared = (folder.root / name for name in ("a", "b", "z"))
    groups = {}
    for path, ids in ((first, "a"), (second, "b"), (shared, "ab")):
        group = library._Cards(folder, {})
        group.signature = path.name
        for key in ids:
            group.items[key] = library.MediaServerItemDetail(item_id=key, title=key, server="测试服务器")
            group.updated[key] = 1
        groups[path] = group
    groups[shared].aliases = {"legacy": "b"}
    old = library._Index(groups)
    old.groups = groups
    old.fingerprint = "first"
    previous = library._CardPages(folder, old, 0)
    assert previous.publish(old, None, verified=False)
    layout = {}
    restored = previous.groups(layout=layout)
    assert restored is not None
    assert restored[shared].items["a"].model_fields_set == groups[shared].items["a"].model_fields_set
    frozen = library._Index(restored)
    frozen.groups = restored
    frozen.directory_delta = old.fingerprint, frozenset(), frozenset()
    stable = library._CardPages(folder, frozen, 1)
    with monkeypatch.context() as patch:
        patch.setattr(stable, "_row", Mock(side_effect=AssertionError("不变的已验证块不应重编码")))
        assert stable.publish(frozen, previous, verified=True, layout=layout)
        assert stable._blocks == previous._blocks

    del restored[first]
    changed = library._Index(restored)
    changed.groups = restored
    changed.directory_delta = old.fingerprint, frozenset({first}), frozenset({"a"})
    current = library._CardPages(folder, changed, 1)
    assert current.publish(changed, previous, verified=True, layout=layout)
    decoded = current.groups(("b",))
    assert decoded[shared].signature == "z" and decoded[shared].aliases == {"legacy": "b"}
    assert current.groups(("a",))[shared].signature == ""
    assert previous.groups(("a",))[shared].signature == "z"
    assert first in previous.groups() and first not in current.groups()


def test_incremental_episode_reuses_committed_cards(standalone: SimpleNamespace,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """
    冷启动后增删一集，只重算本季。父级图片变化需要同时刷新五季，分块内跨目录版本保持完整。

    :param standalone: 空数据库和独立分库
    :param monkeypatch: 模拟进程重启，观察实际解析和写缓存的范围
    """
    from app.application import localrefresh

    state = standalone
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, state.chain.sync_local)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(library, "_CARD_BLOCK", 2)
    for season in range(1, 6):
        directory = state.shows / "Example" / f"Season {season}"
        directory.mkdir(parents=True)
        (directory / f"Example.S0{season}E01.mp4").touch()
    (state.shows / "Example" / "tvshow.nfo").write_text("<tvshow><title>样片</title><tmdbid>99</tmdbid></tvshow>")
    assert state.chain.sync_local("b") == (2, 0)
    _restart_library(state, monkeypatch)
    parsed = Mock(wraps=library._cards)
    monkeypatch.setattr(library, "_cards", parsed)
    target = state.shows / "Example" / "Season 1" / "Example.S01E02.mkv"
    writes = []
    write = library.IndexCache.write

    def record(cache, data):
        """
        统计该次操作需要重写的目录、卡片和发布清单。
        """
        writes.append(cache)
        return write(cache, data)

    monkeypatch.setattr(library.IndexCache, "write", record)
    signatures = Mock(wraps=library._LibraryIndex._signature)
    monkeypatch.setattr(library._LibraryIndex, "_signature", staticmethod(signatures))
    target.touch()
    state.chain.refresh_local_paths({target})
    assert [call.args[0] for call in signatures.call_args_list] == [target.parent]
    assert parsed.call_count == 2 and all(call.args[0].parent == target.parent for call in parsed.call_args_list)
    assert len(writes) <= 4
    _restart_library(state, monkeypatch)
    viewer = TokenPayload(sub=8)
    page = state.chain.user_library(viewer, paged=True).browse_items(start_index=0, limit=1, keyword="样片")
    assert page.total_count == 1 and page.items[0].season_count == 5 and page.items[0].episode_count == 6
    parsed.reset_mock()
    target.unlink()
    assert state.chain.sync_local("b", scheduled=True) == (1, 0)
    assert parsed.call_count == 1
    parsed.reset_mock()
    (target.parent.parent / "poster.jpg").touch()
    state.chain.refresh_local_paths({target.parent.parent / "poster.jpg"})
    assert parsed.call_count == 5
    _restart_library(state, monkeypatch)
    view = state.chain.user_library(viewer, history=False)
    assert view.art[page.items[0].item_id] == target.parent.parent / "poster.jpg"
    episodes = view.episodes_map(page.items[0].item_id)
    assert {season: list(items) for season, items in episodes.items()} == {season: [1] for season in range(1, 6)}


def test_local_file_event_limits_legacy_projection_reads(standalone: SimpleNamespace,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """
    新增、删除目录时只编码变化的目录和关联作品，读取对应的兼容行，并保留无关记录。
    """
    from sqlalchemy import event

    from app.db.models.mediaserver import LocalDirectory, LocalMediaEntry, LocalMediaVersion

    state = standalone
    nested = state.root / "other"
    nested.mkdir()
    (nested / "Unrelated.mp4").touch()
    assert state.chain.sync_local() == (3, 0)
    _restart_library(state, monkeypatch)
    with state.sessions() as db:
        engine = db.get_bind()
        unrelated = db.query(MediaServerItem).filter_by(title="Unrelated").one().item_id
        directory = db.query(LocalDirectory).filter_by(relative_path="other").one()
        directory_key = directory.directory_id
        untouched = (directory.id, db.query(LocalMediaEntry).filter_by(item_id=unrelated).one().id)
    reads = []
    directories = []
    prepare = Mock(wraps=state.chain.media_server_repository.replace_local)
    monkeypatch.setattr(state.chain.media_server_repository, "replace_local", prepare)

    def capture(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """
        记录旧兼容记录查询范围，校验使用作品 ID 索引且不会装载无关条目。
        """
        if statement.startswith("SELECT") and "FROM mediaserveritem" in statement:
            reads.append((statement, parameters))
        if statement.startswith("SELECT") and "FROM localdirectory" in statement:
            directories.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    target = state.root / "added" / "Added.mp4"
    try:
        target.parent.mkdir()
        target.touch()
        assert state.chain.sync_local("a", changed_paths=frozenset({target})) == (1, 0)
        target.unlink()
        target.parent.rmdir()
        assert state.chain.sync_local("a", changed_paths=frozenset({target})) == (0, 1)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(reads) == 2
    assert all("mediaserveritem.item_id IN" in sql and unrelated not in str(args) for sql, args in reads)
    assert len(directories) == 2
    assert all("localdirectory.directory_id IN" in sql and directory_key not in str(args) for sql, args in directories)
    (addition,), (deletion,) = (call.kwargs["batches"] for call in prepare.call_args_list)
    assert addition.base_fingerprint and deletion.base_fingerprint == addition.fingerprint
    assert {row["relative_path"] for row in addition.directories.values()} == {".", "added"}
    assert {row["relative_path"] for row in deletion.directories.values()} == {"."}
    assert deletion.removed_directories == {files.identity("added")}
    assert unrelated not in (addition.works | deletion.works)
    assert all({item.item_id for item in call.args[0]} <= batch.works
               and unrelated not in {item.item_id for item in call.args[0]}
               for batch, call in zip((addition, deletion), prepare.call_args_list))
    with state.sessions() as db:
        assert db.query(LocalDirectory).filter_by(relative_path="other").one().id == untouched[0]
        assert db.query(LocalMediaEntry).filter_by(item_id=unrelated).one().id == untouched[1]
        assert not db.query(LocalMediaVersion).filter_by(relative_path="added/Added.mp4").count()
        assert sorted(row.title for row in db.query(MediaServerItem).all()) == ["Unrelated", "电影甲", "连续剧乙"]


@pytest.mark.parametrize("failure", ["missing_receipt", "wrong_base", "wrong_scope", "missing_work", "write_error"])
def test_local_directory_delta_recovers(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                        failure: str) -> None:
    """
    旧回执失效时恢复完整批次。过期来源、缺作品及事务中断不能改变已提交的目录、版本和兼容投影。
    """
    from dataclasses import replace

    from sqlalchemy import event

    from app.db.models.mediaserver import LocalDirectory, LocalMediaEntry, LocalMediaVersion

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    repo = state.chain.media_server_repository
    before = repo.local_generations()
    publish = repo.replace_local
    attempted = []

    def capture(items, libraries, revisions, **kwargs):
        """
        在候选数据已冻结时模拟并发回执失效或不完整的生产者。
        """
        batch, = kwargs["batches"]
        attempted.append(batch)
        if failure == "wrong_base":
            kwargs["batches"] = [replace(batch, base_fingerprint="expired")]
        if failure == "wrong_scope":
            kwargs["batches"] = [replace(batch, scope_key="other-root")]
        if failure == "missing_work":
            kwargs["batches"] = [replace(batch, works=frozenset(), entries=[])]
        return publish(items, libraries, revisions, **kwargs)

    def interrupt(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        """
        在代号切换、旧行删除后触发写入错误，检查事务能恢复所有旧行。
        """
        if statement.startswith("INSERT INTO localmediaversion"):
            raise OSError("delta interrupted")

    target = state.root / "Film.nfo"
    target.write_text("<movie><title>改名后的电影</title><tmdbid>91</tmdbid></movie>")
    with state.sessions.begin() as db:
        engine = db.get_bind()
        if failure == "missing_receipt":
            db.query(LocalLibraryRevision).filter_by(library="a").delete()
    with monkeypatch.context() as patch:
        patch.setattr(repo, "replace_local", capture)
        if failure == "missing_receipt":
            assert state.chain.sync_local("a", changed_paths=frozenset({target})) == (1, 0)
            assert attempted[0].base_fingerprint is None
            assert repo.local_revisions(repo.local_generations()).keys() == before.keys()
            return
        if failure == "write_error":
            event.listen(engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises((OSError, ValueError), match="局部批次|delta interrupted"):
                state.chain.sync_local("a", changed_paths=frozenset({target}))
        finally:
            if failure == "write_error":
                event.remove(engine, "before_cursor_execute", interrupt)
    assert attempted[0].base_fingerprint
    assert repo.local_generations() == before
    with state.sessions() as db:
        assert db.query(LocalDirectory).filter_by(library="a").one().relative_path == "."
        assert db.query(LocalMediaVersion).filter_by(library="a").one().relative_path == "Film.mp4"
        assert db.query(LocalMediaEntry).filter_by(library="a").one().title == "电影甲"
        assert db.query(MediaServerItem).filter_by(library="a").one().title == "电影甲"
    _restart_library(state, monkeypatch)
    assert state.chain.sync_local("a", changed_paths=frozenset({target})) == (1, 0)
    assert repo.local_generations()["a"] != before["a"]


def test_local_directory_delta_tracks_series_conflicts(standalone: SimpleNamespace,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同名剧出现和消失时，未重列的目录也会重新编号。同一部剧其余目录的版本继续参与聚合。
    """
    from app.db.models.mediaserver import LocalMediaEntry, LocalMediaVersion

    state = standalone
    first = state.shows / "first"
    second = state.shows / "second"
    repeat = state.shows / "repeat"
    for folder in (first, repeat):
        folder.mkdir()
        (folder / "Title.S01E01.mp4").touch()
        (folder / "tvshow.nfo").write_text("<tvshow><title>同名</title><tmdbid>101</tmdbid></tvshow>")
    assert state.chain.sync_local() == (3, 0)
    with state.sessions() as db:
        original = db.query(LocalMediaEntry).filter_by(kind="Series", provider_id="101").one().item_id
    _restart_library(state, monkeypatch)
    publish = Mock(wraps=state.chain.media_server_repository.replace_local)
    monkeypatch.setattr(state.chain.media_server_repository, "replace_local", publish)
    target = second / "Title.S01E02.mp4"
    second.mkdir()
    target.touch()
    nfo = second / "tvshow.nfo"
    nfo.write_text("<tvshow><title>同名</title><tmdbid>102</tmdbid></tvshow>")
    assert state.chain.sync_local("b", changed_paths=frozenset({target})) == (2, 1)
    batch, = publish.call_args.kwargs["batches"]
    assert batch.base_fingerprint and original in batch.works
    assert {row["relative_path"] for row in batch.directories.values()} == {".", "first", "repeat", "second"}
    with state.sessions() as db:
        series = db.query(LocalMediaEntry).filter_by(kind="Series", title="同名").all()
        assert {row.provider_id for row in series} == {"101", "102"}
        assert original not in {row.item_id for row in series}
        paths = db.query(LocalMediaVersion).filter_by(work_id=next(row.item_id for row in series
                                                                 if row.provider_id == "101")).all()
        assert {row.relative_path for row in paths} == {"first/Title.S01E01.mp4", "repeat/Title.S01E01.mp4"}
    _restart_library(state, monkeypatch)
    target.unlink()
    nfo.unlink()
    second.rmdir()
    assert state.chain.sync_local("b", changed_paths=frozenset({target})) == (1, 2)
    with state.sessions() as db:
        assert db.query(LocalMediaEntry).filter_by(kind="Series", title="同名").one().item_id == original
        assert db.query(LocalMediaVersion).filter_by(work_id=original).count() == 2
        assert db.query(MediaServerItem).filter_by(item_id=original).one().seasoninfo == {"1": [1]}


def test_scheduled_storage_batches_attributes_and_reuses_unchanged_nfo(stored_library: SimpleNamespace,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """
    SMB 每层用一批目录属性，父目录时间不变也能发现深层增删和描述文件原地更新。
    """
    state = stored_library
    folder = state.folders["nas-a"]
    data = state.data[folder.storage]
    series = state.root / "TV"
    nfo = state.root / "Film.nfo"
    stamps = {state.root: 100, series: 100, nfo: 200}
    get = state.reader.get_file_item_strict
    listed = state.reader.list_files_strict

    def stamped(item):
        """
        只有目录或文件自身变更会更新其纳秒属性。
        """
        if item:
            item.modify_time_ns = stamps.get(Path(item.path), 100)
        return item

    state.reader.get_file_item_strict = lambda storage, path: stamped(get(storage, path))
    state.reader.list_files_strict = lambda item: [stamped(child) for child in listed(item)]
    opened = Mock(wraps=state.reader.open_file_stream)
    state.reader.open_file_stream = opened
    assert state.chain.sync_local(folder.id) == (2, 0)
    _restart_library(state, monkeypatch)
    state.listed.clear()
    opened.reset_mock()
    assert state.chain.sync_local(folder.id, scheduled=True) == (0, 0)
    assert state.listed == [(folder.storage, state.root), (folder.storage, series)] and not opened.called
    state.listed.clear()
    target = series / "Show.S01E02.mkv"
    data[target] = b"two"
    stamps[series] += 1
    assert state.chain.sync_local(folder.id, scheduled=True) == (1, 0)
    assert state.listed == [(folder.storage, state.root), (folder.storage, series)] and not opened.called
    state.listed.clear()
    data[nfo] = data[nfo].replace(b"nas-a", b"new-a")
    stamps[nfo] += 1
    assert state.chain.sync_local(folder.id, scheduled=True) == (1, 0)
    assert opened.call_count == 1 and Path(opened.call_args.args[0].path) == nfo
    assert state.listed == [(folder.storage, state.root), (folder.storage, series)]
    state.listed.clear()
    del data[target]
    state.chain.refresh_local_paths({(folder.storage, target)})
    assert state.listed == [(folder.storage, state.root), (folder.storage, series)]
    assert opened.call_count == 1
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 3]}
        assert db.query(MediaServerItem).filter_by(media_id="100").one().title == "new-a"


def test_storage_forced_metadata_refresh_updates_relations(stored_library: SimpleNamespace) -> None:
    """
    存储返回相同时间和大小时，手动重读 NFO 仍会更新数据库卡片并切换提交代。
    """
    state = stored_library
    folder = state.folders["nas-a"]
    repo = state.chain.media_server_repository
    assert state.chain.sync_local(folder.id) == (2, 0)
    before = repo.local_generations()[folder.id]
    nfo = state.root / "Film.nfo"
    state.data[folder.storage][nfo] = state.data[folder.storage][nfo].replace(b"nas-a", b"new-a")
    assert state.chain.sync_local(folder.id, recheck_metadata=True) == (1, 0)
    assert repo.local_generations()[folder.id] != before
    view = state.chain.user_library(TokenPayload(sub=7), paged=True)
    page = view.browse_items(start_index=0, limit=1, keyword="new-a")
    assert page.total_count == 1 and page.items[0].title == "new-a"


def test_u115_uses_signing_agent_for_local_index_and_playback(stored_library: SimpleNamespace,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """
    模拟拒收错误 UA 的 115 CDN，验证只读 NFO 建库、按需取图、Range 播放和失败保留。

    :param stored_library: 同路径的隔离网盘
    :param monkeypatch: 记录签链和上游请求
    """
    from io import BytesIO

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image

    from app.adapters import mediastream
    from app.adapters.network.http import RequestUtils
    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as routes
    from app.modules.filemanager.storages.u115 import U115Pan

    state = stored_library
    folder = state.folders["cloud-b"]
    image = BytesIO()
    Image.effect_noise((1400, 2100), 40).convert("RGB").save(image, format="JPEG", quality=95)
    state.data[folder.storage][state.root / "poster.jpg"] = image.getvalue()
    agent = "W115Storage/2.0"
    provider = object.__new__(U115Pan)
    provider._request_utils = RequestUtils()
    provider._init_session()
    # 模拟鉴权后的签链接口，保留真实请求头配置和直链解析。
    signer = Mock(return_value={"file": {"url": {"url": "https://cdn.example/signed?token=secret"}}})
    monkeypatch.setattr(provider, "_request_api", signer)
    assert provider._request_utils._headers["User-Agent"] == agent
    upstream_requests = []
    rejected = False

    def signed_stream(item):
        """
        模拟提供方按文件签链，使用真实直链接口取得其要求的请求头。
        """
        url, headers = provider.get_stream_url(item)
        return url.replace("/signed?", f"/{item.name}?"), headers

    def upstream(url, requested_range, _hosts, *, extra_headers):
        """
        CDN 只接受签链使用的 UA，并按实际请求返回文件内容或首个字节区间。
        """
        name = url.split("?", 1)[0].rsplit("/", 1)[-1]
        data = state.data[folder.storage][state.root / ("TV/tvshow.nfo" if name == "tvshow.nfo" else name)]
        upstream_requests.append((name, requested_range, dict(extra_headers)))
        status = 403 if rejected or extra_headers.get("User-Agent") != agent else (206 if requested_range else 200)
        headers = {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}
        if requested_range:
            headers["Content-Range"] = f"bytes 1-7/{len(data)}"
            data = data[1:8]
        context = Mock()
        context.__exit__ = Mock(return_value=False)
        return Mock(status_code=status, headers=headers, iter_content=Mock(return_value=iter([data]))), context, Mock()

    monkeypatch.setattr(state.reader, "get_file_stream_url", signed_stream)
    monkeypatch.setattr(mediastream, "_open_upstream_stream", upstream)
    assert state.chain.sync_local(folder.id) == (2, 0)
    assert {req[0] for req in upstream_requests} == {"Film.nfo", "tvshow.nfo"}
    signer.assert_called_with("POST", "/open/ufile/downurl", "data", data={"pick_code": "private-pickcode"})
    user = TokenPayload(sub=8, username="viewer")
    view = library.LocalLibrary(user)
    film = next(row for row in view.items.values() if row.item_type == "Movie")
    assert film.title == "cloud-b" and film.media_id == "101"
    app = FastAPI()
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(routes, "MediaServerChain", lambda: state.chain)
    app.include_router(routes.router, prefix="/api/v1/mediaserver")
    for dependency in (routes.require_library, routes.require_library_image, routes.require_library_stream):
        app.dependency_overrides[dependency] = lambda: user
    with TestClient(app, base_url="http://testserver/api/v1/mediaserver/") as client:
        manifest = client.get("stream-info", params={"server": library.SERVER, "itemid": film.item_id}).json()["data"]
        assert {req[0] for req in upstream_requests} == {"Film.nfo", "tvshow.nfo"}
        assert "secret" not in str(manifest) and "private-pickcode" not in str(manifest)
        poster = "http://testserver" + film.poster
        card = poster + "&poster_width=512"
        result = client.get(card)
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        assert Image.open(BytesIO(result.content)).width == 512
        assert len(result.content) < len(image.getvalue())
        assert upstream_requests[-1] == ("poster.jpg", None, {"User-Agent": agent})
        count = len(upstream_requests)
        monkeypatch.setattr(files, "_artwork_cache", files._RenderedMedia())
        assert client.get(card).content == result.content and len(upstream_requests) == count
        user.sub = 100
        assert client.get(card).status_code == 404 and len(upstream_requests) == count
        user.sub = 8
        assert client.get(poster).content == image.getvalue()
        partial = client.get(card, headers={"Range": "bytes=1-7"})
        assert partial.status_code == 206 and partial.content == image.getvalue()[1:8]
        # 模拟同路径被同尺寸的另一对象替换，不能继续命中旧文件的缩略图。
        get_item = state.reader.get_file_item_strict

        def changed(storage, path):
            """保留时间和长度，只替换网盘的对象编号。"""
            item = get_item(storage, path)
            if item and item.name == "poster.jpg":
                item.fileid = "replaced-object"
            return item

        monkeypatch.setattr(state.reader, "get_file_item_strict", changed)
        count = len(upstream_requests)
        assert client.get(card).status_code == 200 and len(upstream_requests) == count + 1
        assert client.get(card).status_code == 200 and len(upstream_requests) == count + 1
        response = client.get(manifest["content_url"], headers={"Range": "bytes=1-7", "User-Agent": "Browser fixture"})
        assert response.status_code == 206
        assert response.content == state.data[folder.storage][state.root / "Film.mp4"][1:8]
        assert upstream_requests[-1] == ("Film.mp4", "bytes=1-7", {"User-Agent": agent})

    rejected = True
    warning = Mock()
    monkeypatch.setattr(library, "logger", SimpleNamespace(warning=warning))
    generation = state.chain.media_server_repository.local_generations()
    assert state.chain.sync_local(folder.id, recheck_metadata=True) == (0, 0)
    assert state.chain.media_server_repository.local_generations() == generation
    warning.assert_called_once()
    assert folder.id in warning.call_args.args and "u115" in warning.call_args.args
    assert "secret" not in str(warning.call_args) and str(state.root) not in str(warning.call_args)


@pytest.mark.parametrize("storage,uid", [("nas-a", 7), ("cloud-b", 8), ("cloud-c", 9)])
def test_storage_library_index_and_playback(stored_library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                            storage: str, uid: int) -> None:
    """仅配置非本机存储完成查重、三账号同路径隔离、HTTP 播放、跨客户端接力及撤权。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as routes

    state = stored_library
    assert state.chain.sync_local() == (6, 0)
    assert state.chain.sync_local() == (0, 0)
    with state.sessions() as session:
        shows = session.query(MediaServerItem).filter_by(media_id="92").all()
        assert len(shows) == 3 and all(item.seasoninfo == {"1": [1, 3]} for item in shows)
    user = TokenPayload(sub=uid, username="viewer")
    view = library.LocalLibrary(user)
    film = next(value for value in view.items.values() if value.item_type == "Movie")
    assert film.title == storage and len(view.folders) == 1
    app = FastAPI()
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(routes, "MediaServerChain", lambda: state.chain)
    app.include_router(routes.router, prefix="/api/v1/mediaserver")
    for dependency in (routes.require_library, routes.require_library_image, routes.require_library_stream):
        app.dependency_overrides[dependency] = lambda: user
    app.dependency_overrides[routes.get_optional_mediaserver_favorite_service] = lambda: None
    with TestClient(app, base_url="http://testserver/api/v1/mediaserver/") as client:
        params = {"server": library.SERVER, "itemid": film.item_id}
        manifest = client.get("stream-info", params=params).json()["data"]
        assert "private-" not in str(manifest) and str(state.root) not in str(manifest)
        assert client.head(manifest["content_url"], headers={"Range": "bytes=1-7"}).status_code == 206
        track, = manifest["subtitles"]
        assert client.get(track["url"]).content == b"caption-" + storage.encode()
        assert client.get(track["url"].replace("Film.zh.srt", "Unrelated.srt")).status_code == 404
        assert client.get("http://testserver" + film.poster).content == b"poster-" + storage.encode()
    _verify_local_resume(state, user, film.item_id, state.data[storage][state.root / "Film.mp4"],
                         lambda: _restart_library(state, monkeypatch), monkeypatch, False)


def test_storage_failed_scan_and_scoped_refresh(stored_library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """失败保留原始条目，恢复后按存储回执增量更新，账号移除不回退到同路径本地目录。"""
    from app.application import localrefresh
    from app.runtime.events import Event
    from app.schemas.file import FileItem
    from app.schemas.types import EventType

    state = stored_library
    assert state.chain.sync_local() == (6, 0)
    state.listed.clear()
    state.offline.add("cloud-b")
    state.data["cloud-c"][state.root / "New.mp4"] = b"new"
    assert state.chain.sync_local() == (1, 0)
    assert state.listed.count(("cloud-b", state.root / "TV")) == 1
    state.dispatcher._system_error_handler.assert_not_called()
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 7
    state.offline.clear()
    state.listed.clear()
    jobs = []
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    target = state.root / "TV/Show.S01E02.mkv"
    state.data["cloud-b"][target] = b"two"
    item = FileItem(storage="cloud-b", type="file", path=str(target))
    state.chain.refresh_after_transfer(Event(EventType.TransferComplete, {
        "transferinfo": SimpleNamespace(target_item=item),
    }))
    jobs.pop()()
    assert queue.status.state == "complete" and {name for name, _ in state.listed} == {"cloud-b"}
    with state.sessions() as db:
        rows = db.query(MediaServerItem).filter_by(media_id="92").all()
        assert sum(row.seasoninfo == {"1": [1, 2, 3]} for row in rows) == 1
    state.accounts.pop(1)
    assert not library.LocalLibrary(TokenPayload(sub=8), history=False).items
    assert state.chain.sync_local() == (0, 0)
    state.dispatcher._system_error_handler.assert_not_called()
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 7
    assert library.LocalLibrary(TokenPayload(sub=7), history=False).items


def test_storage_ratings_and_account_binding(stored_library: SimpleNamespace) -> None:
    """按存储实例校验重叠、已有目录的兼容编辑、分级更改和类型替换。"""
    state = stored_library
    current = files.library_settings({})
    assert "private" not in current.model_dump_json()
    with pytest.raises(ValueError, match="相互包含"):
        files.library_settings({}, files.LibraryChange(action="save", name="重叠", revision=current.revision,
                                                        storage="nas-a", root=str(state.root / "TV")))
    first = current.folders[0]
    revised = files.library_settings({7: "viewer"}, files.LibraryChange(
        action="save", name="改名", id=first.id, root=str(state.root), users=[7],
        allowed_ratings={7: ["G"]}, revision=current.revision,
    ))
    assert revised.folders[0].storage == "nas-a"
    member = TokenPayload(sub=7)
    film, = library.LocalLibrary(member, history=False).items
    state.data["nas-a"][state.root / "Film.nfo"] = b"<movie><mpaa>R</mpaa></movie>"
    assert not library.LocalLibrary(member, film, history=False).items
    state.accounts[0].type = "u115"
    assert not library.LocalLibrary(member, history=False).items


def test_library_switch_removes_service_and_preserves_index(standalone: SimpleNamespace,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """
    关停时撤销服务与待执行扫描，保留持久化索引。重启使用原有权限和分库，同时重新校准变动。
    """
    from app.api.dependencies import locallibrary as admin
    from app.application import localrefresh

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    jobs = []
    updated = Mock()
    scan = Mock(wraps=state.chain.sync_local)
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, scan)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(admin, "update_local_library_job", updated)
    queue.request_scan("a")
    current = admin.manage_libraries({})
    assert current.scan.state == "queued" and current.enabled
    off = admin.manage_libraries({}, files.LibraryChange(action="set_enabled", enabled=False, revision=current.revision))
    assert not off.enabled and not state.chain.local_index_enabled() and not files.settings_present()
    assert not files.folders(7, True) and not files.folders(8)
    assert not queue.run_scheduled(scan)
    jobs.pop()()
    queue.request([state.root / "Film.mp4"])
    assert not jobs and not scan.called and updated.call_count == 1
    with mediaserver.media_library_scope(background=True):
        assert not state.module.get_instances() and not mediaserver.get_builtin_media_config()
        assert not state.chain.media_exists(state.film, server=library.SERVER)
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        assert not mediaserver.member_library_restricted()
    assert state.chain.sync_local() is None
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 2
    (state.root / "Added.mp4").touch()
    active = admin.manage_libraries({}, files.LibraryChange(action="set_enabled", enabled=True, revision=off.revision))
    assert active.folders == current.folders and active.enabled and state.chain.local_index_enabled()
    assert len(jobs) == 1 and updated.call_count == 2
    jobs.pop()()
    scan.assert_called_once_with(None)
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 3


def test_library_switch_empty_does_not_schedule(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    仅打开总开关而未配置目录时不提供入口、扫描或查重，显式关闭可跨目录编辑保持。
    """
    from app.api.dependencies import locallibrary as admin

    standalone.config.unlink()
    scan = Mock()
    monkeypatch.setattr(admin, "request_local_scan", scan)
    current = admin.manage_libraries({})
    assert not current.enabled and not files.settings_present()
    active = admin.manage_libraries({}, files.LibraryChange(action="set_enabled", enabled=True, revision=current.revision))
    assert active.enabled and not files.settings_present() and not standalone.chain.local_index_enabled()
    assert not files.folders(7, True) and not scan.called
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        assert not mediaserver.member_library_restricted()
    off = admin.manage_libraries({}, files.LibraryChange(action="set_enabled", enabled=False, revision=active.revision))
    config = standalone.config.parent / "config"
    config.mkdir()
    standalone.config.rename(config / standalone.config.name)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: config)
    saved = admin.manage_libraries({}, files.LibraryChange(action="save", name="电影", root=str(standalone.root),
                                                          revision=off.revision))
    assert not saved.enabled and saved.folders and not files.settings_present() and not scan.called


@pytest.mark.parametrize("stop_at", [1, 95])
def test_stop_local_scan_cancels_queued_and_running_scan(standalone: SimpleNamespace, stop_at: int,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """
    管理员点击停止索引后可清空待执行队列并协作中断在途扫描，同时保留此前已入库的索引条目。
    """
    from app.api.dependencies import locallibrary as admin
    from app.application import localrefresh

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    jobs = []
    scan = Mock(wraps=state.chain.sync_local)
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present, scan)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    monkeypatch.setattr(localrefresh, "ThreadHelper", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(localrefresh, "time", SimpleNamespace(sleep=lambda _: None))

    current = admin.manage_libraries({})
    queued = admin.manage_libraries({}, files.LibraryChange(action="refresh", id="a", revision=current.revision))
    assert queued.scan is not None and queued.scan.state == "queued"
    stopped = admin.manage_libraries({}, files.LibraryChange(action="stop", id="a", revision=queued.revision))
    assert stopped.scan is not None and stopped.scan.state == "stopped"
    assert stopped.revision == queued.revision
    jobs.pop()()
    assert not scan.called

    # 模拟扫描进行到进度回调时触发停止，应安全中止并保留已提交索引而不进入 failed 状态。
    restarted = admin.manage_libraries({}, files.LibraryChange(action="refresh", id="a", revision=stopped.revision))
    assert restarted.scan is not None and restarted.scan.state == "queued"
    (state.root / "Later.mp4").touch()
    state.chain.messagehelper = Mock()
    state.chain.eventmanager = Mock()
    monkeypatch.setattr(state.dispatcher, "_system_error_handler", state.chain._ChainBase__handle_system_error)

    def trigger_stop_on_progress(*, value: float, text: str) -> None:
        """
        在目录枚举或写入前请求停止，阻止新项目提交到数据库。
        """
        assert text
        if value >= stop_at:
            localrefresh.stop_local_scan()

    assert state.chain.sync_local("a", progress_callback=trigger_stop_on_progress) is None
    assert localrefresh.local_scan_status().state == "stopped"
    state.chain.messagehelper.put.assert_not_called()
    state.chain.eventmanager.send_event.assert_not_called()
    with state.sessions() as db:
        assert db.query(MediaServerItem).count() == 2


def test_smb_compatibility_playback(stored_library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    共享库按开关提供同源自适应分片，保留直出并在撤销转码后拒绝旧地址。

    :param stored_library: 多个同路径的存储实例
    :param monkeypatch: 替换探测器、编码器和宿主服务
    """
    from urllib.parse import urljoin

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as routes

    state = stored_library
    state.chain.sync_local()
    user = TokenPayload(sub=7, username="viewer")
    film = next(row for row in library.LocalLibrary(user).items.values() if row.item_type == "Movie")
    params = {"server": library.SERVER, "itemid": film.item_id}
    probe = Mock(return_value={"format": {"duration": "13", "bit_rate": "8000000"}, "streams": [
        {"codec_type": "video", "codec_name": "h264"}, {"codec_type": "audio", "codec_name": "aac"},
    ]})
    render = Mock(return_value=b"encoded")
    monkeypatch.setattr(files, "_probe", probe)
    monkeypatch.setattr(files, "render", render)
    monkeypatch.setattr(files, "conversion_capabilities", lambda: {"libx264", "scale", "format", "aac"})
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(routes, "MediaServerChain", lambda: state.chain)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1/mediaserver")
    for dependency in (routes.require_library, routes.require_library_stream):
        app.dependency_overrides[dependency] = lambda: user
    app.dependency_overrides[routes.get_optional_mediaserver_favorite_service] = lambda: None

    def enable(storage: str, uid: int, value: bool) -> bool:
        """
        通过真实设置入口切换当前实例的转码权限。

        :param storage: 存储实例编号
        :param uid: 分库成员编号
        :param value: 请求的转码开关
        :return: 实际保存的转码开关
        """
        folder = state.folders[storage]
        settings = files.library_settings({uid: "member"}, files.LibraryChange(
            action="save", id=folder.id, name=storage, root=str(state.root), storage=storage, users=[uid],
            revision=files.library_settings({}).revision, convert=value,
        ))
        return next(row.convert for row in settings.folders if row.id == folder.id)

    with TestClient(app, base_url="http://testserver/api/v1/mediaserver/") as client:
        assert len(client.get("detail", params=params).json()["data"]["media_sources"]) == 1
        probe.assert_not_called()
        assert not enable("cloud-b", 8, True)
        assert enable("nas-a", 7, True)
        sources = client.get("detail", params=params).json()["data"]["media_sources"]
        key = sources[0]["id"]
        assert [row["id"] for row in sources] == [key, key + "_auto", key + "_720"]
        assert sources[0]["compatible_source_id"] == sources[1]["id"]
        assert probe.call_args.args[-1] == ("nas-a", state.root)
        info = client.get("stream-info", params={**params, "media_source_id": key + "_auto"}).json()["data"]
        url = info["content_url"]
        master = client.get(url).text
        assert "480.m3u8" in master and "720.m3u8" in master and "nas-a" not in master
        playlist = client.get(urljoin(url, master.splitlines()[-1])).text
        last = urljoin(url, playlist.splitlines()[-2])
        assert client.head(last).status_code == 200
        render.assert_not_called()
        assert client.get(last).content == b"encoded"
        assert render.call_args.args[:5] == (state.root / "Film.mp4", 12, "480", False, 1)
        assert render.call_args.kwargs["remote"].storage == "nas-a"
        assert client.get("stream", params=params, headers={"Range": "bytes=0-4"}).content == b"nas-a"
        assert not enable("nas-a", 7, False)
        assert client.get(last).status_code == 404
        render.assert_called_once()


def test_committed_subscriptions_and_dashboard_do_not_load_full_view(standalone: SimpleNamespace,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """
    重启后的订阅与仪表板使用同一代查询表。同源编号、跨源同名及季集结果与原逻辑一致。
    """
    state = standalone
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    indexes = [library._folder_index(folder) for folder in files.library_settings({}).folders]
    for index in indexes:
        index.restore(files.folder_tree(index._folder))
    creates = Mock(side_effect=AssertionError("热路径不应建立完整成员视图"))
    read = Mock(wraps=library._CardPages._cache)
    monkeypatch.setattr(library.LocalLibrary, "__init__", creates)
    monkeypatch.setattr(library._CardPages, "_cache", lambda *args: read(*args))
    with mediaserver.media_library_scope(background=True):
        catalog = state.module.get_instance()
        existing = catalog.exists(state.tv)
        assert existing.seasons == {1: [1, 3]}
        assert catalog.statistic().episode_count == 2
        assert catalog.exists(state.film).type == MediaType.MOVIE
    reads = read.call_count
    assert reads > 0
    with mediaserver.media_library_scope(background=True):
        catalog = state.module.get_instance()
        conflicting = MediaInfo(type=MediaType.MOVIE, title="电影甲", year="2024", media_source=MediaSource.TMDB,
                                media_id="999")
        fallback = MediaInfo(type=MediaType.MOVIE, title="电影甲", year="2024", media_source=MediaSource.Douban,
                             media_id="999")
        assert catalog.exists(conflicting) is None
        assert catalog.exists(fallback).itemid == catalog.exists(state.film).itemid
        assert catalog.statistic().movie_count == 1
    assert read.call_count == reads
    creates.assert_not_called()


def test_strict_cold_existence_reads_committed_candidates(standalone: SimpleNamespace,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """
    严格查重只从同代数据库读取候选及缺集信息，非授权分库和未确认的结果不得进入判断。
    """
    from app.application import localrefresh

    state = standalone
    repo = state.chain.media_server_repository
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    reader = Mock(wraps=repo.local_candidates)
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present,
                                          state.chain.sync_local, candidates=reader)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    with monkeypatch.context() as checks:
        blocked = Mock(side_effect=AssertionError("冷查重不应读取已发布的卡片块"))
        checks.setattr(library._CardPages, "_cache", blocked)
        with mediaserver.media_library_scope(background=True):
            assert state.download.existing_media(state.tv).seasons == {1: [1, 3]}
            assert state.download.existing_media(state.film).type == MediaType.MOVIE
            for source, found in ((MediaSource.TMDB, False), (MediaSource.Douban, True)):
                target = MediaInfo(type=MediaType.MOVIE, title=" 电影甲 ", year="2024",
                                   media_source=source, media_id="999")
                assert bool(state.download.existing_media(target)) is found
        assert reader.call_count == 4
        assert all(call.args[0].include_episodes for call in reader.call_args_list)
        blocked.assert_not_called()
    reader.reset_mock()
    with mediaserver.media_library_scope(member=TokenPayload(sub=7)):
        assert state.module.get_instance().exists(state.tv) is None
    reader.assert_not_called()
    state.shows.rename(state.shows.with_name("offline"))
    with mediaserver.media_library_scope(background=True):
        assert state.download.existing_media(state.film)
        with pytest.raises(mediaserver.MediaServerQueryDeferred):
            state.download.existing_media(state.tv)
    reader.assert_not_called()


def test_merged_browse_pages_follow_current_sources(standalone: SimpleNamespace,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """
    合并页保留主来源片名、次来源成员关系及稳定计数。撤权后不再使用旧索引的标题或总数。
    """
    state = standalone
    config = json.loads(state.config.read_text())
    for row in config:
        row.update(users=[7], merge_group="shared")
    state.config.write_text(json.dumps(config))
    (state.shows / "Original.mp4").touch()
    (state.shows / "Original.nfo").write_text("<movie><title>Alternate</title><tmdbid>91</tmdbid></movie>")
    (state.root / "OnlyA.mp4").touch()
    assert state.chain.sync_local() == (3, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=7, username="viewer")
    reader = Mock(wraps=state.chain.media_server_repository.local_page)
    monkeypatch.setattr(state.chain.media_server_repository, "local_page", reader)
    wide = Mock(side_effect=AssertionError("已发布合并页不能扫描全库卡片摘要"))
    monkeypatch.setattr(library.LocalLibrary, "_compact_browse", wide)
    monkeypatch.setattr(library.LocalLibrary, "_load", wide)

    def browse(offset: int = 0, **query):
        """每次重新从配置核对成员权限。"""
        view = state.chain.user_library(user, paged=True)
        return view.browse_items(start_index=offset, limit=1, sort_by="name", **query)

    page = browse(library_id="b", item_type="电影", keyword="电影", year=2024)
    work, = page.items
    assert work.title == "电影甲" and page.total_count == 1
    assert not browse(library_id="b", keyword="Alternate").total_count
    deep = browse(100, library_id="b")
    assert not deep.items and deep.total_count == 2 and not deep.has_more
    assert reader.call_count == 3
    assert reader.call_args.args[0].merged
    wide.assert_not_called()

    config[0]["users"] = [8]
    state.config.write_text(json.dumps(config))
    assert not browse(library_id="b", keyword="电影").total_count
    replacement, = browse(library_id="b", keyword="Alternate").items
    assert replacement.item_id == work.item_id and replacement.title == "Alternate"
    assert set(reader.call_args.args[0].revisions) == {"b"}
    wide.assert_not_called()

    config[0]["users"] = [7]
    state.config.write_text(json.dumps(config))
    state.shows.rename(state.shows.with_name("offline"))
    files.scan.cache_clear()
    surviving = browse(keyword="电影")
    assert [item.item_id for item in surviving.items] == [work.item_id]
    assert set(reader.call_args.args[0].revisions) == {"a"}
    wide.assert_not_called()


@pytest.mark.parametrize("merged", [False, True])
def test_indexed_names_follow_browse_positions(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                               merged: bool) -> None:
    """
    对照两种排序下的旧名称索引和实际卡片，验证拼音、重复首字母、选库与即时撤权。
    """
    state = standalone
    config = json.loads(state.config.read_text())
    for row in config:
        row.update(users=[7], merge_group="shared" if merged else "")
    state.config.write_text(json.dumps(config))
    for folder, title in ((state.root, "Alpha"), (state.root, "Ate"), (state.shows, "007"),
                          (state.shows, "重慶森林"), (state.shows, "Alternate")):
        (folder / f"{title}.mp4").touch()
    (state.shows / "Alternate.nfo").write_text("<movie><title>Alternate</title><tmdbid>91</tmdbid></movie>")
    state.chain.sync_local()
    user = TokenPayload(sub=7, username="viewer")
    legacy = library.LocalLibrary(user, history=False)
    queries = [library.media.MediaServerBrowseIndexQuery(server=library.SERVER, library_id=folder,
                                                         sort_order=order, keyword=keyword)
               for folder in (None, "b") for order in ("asc", "desc") for keyword in (None, "missing")]
    expected = [legacy.browse_index(query) for query in queries]
    unsupported = Mock(side_effect=AssertionError("持久化名称索引不得读取全库摘要或兼容首字母"))
    monkeypatch.setattr(library.LocalLibrary, "browse_names", unsupported)
    monkeypatch.setattr(state.chain.media_server_repository, "get_browse_initials", unsupported)
    for query, result in zip(queries, expected):
        with state.chain.member_scope(user, paged=True):
            assert state.chain.browse_index(query, account=7) == result
        assert len(result.entries) <= 27
    config[0]["users"] = []
    state.config.write_text(json.dumps(config))
    with state.chain.member_scope(user, paged=True):
        updated = state.chain.browse_index(queries[0], account=7)
    assert updated and updated != expected[0]
    unsupported.assert_not_called()


def test_merged_browse_distinguishes_stale_and_empty_page(standalone: SimpleNamespace) -> None:
    """
    归并查询在读页与统计使用同一快照。提交代变化时即使无匹配行也须回退。
    """
    from app.db.models.mediaserver import LocalIndexState

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    query = mediaserver.LocalPageQuery(
        revisions={}, item_types=set(), keyword="missing", year=None, sort="name", descending=False,
        offset=0, limit=1, merged=True,
    )
    with state.sessions.begin() as session:
        rows = session.query(LocalIndexState).all()
        query.revisions.update({row.library: row.fingerprint for row in rows})
        generations = [row.generation for row in rows]
        read = state.chain.media_server_repository._merged_entry_page
        assert read(session, query, generations) == ([], 0)
        rows[0].generation = "interleaved"
        session.flush()
        assert read(session, query, generations) is None


def test_compact_browse_fallback_matches_authorized_results(standalone: SimpleNamespace,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """
    在无 SQL 页时核对风格、观看状态、总数、名称位置、壁纸和跨分库合并，禁止装载无关卡片。
    """
    state = standalone
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    configuration = json.loads(state.config.read_text())
    for row in configuration:
        row.update(users=[7], merge_group="test_merge")
    state.config.write_text(json.dumps(configuration))
    (state.root / "Film.nfo").write_text("<movie><title>电影甲</title><tmdbid>91</tmdbid><genre>Drama</genre></movie>")
    (state.root / "Film-poster.jpg").touch()
    for number in range(32):
        (state.shows / f"Other{number:02d}.mp4").touch()
    (state.shows / "Film.mp4").touch()
    (state.shows / "Film.nfo").write_text("<movie><title>同作品其他版本</title><tmdbid>91</tmdbid></movie>")
    assert state.chain.sync_local() == (34, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=7, username="viewer")
    view = library.LocalLibrary(user)
    first = next(row for row in view.items.values() if row.title == "电影甲")
    view.mark_played(first.item_id, True)
    expected = library.LocalLibrary(user)
    query = dict(library_id="b", genre="Drama", played_filter="played", sort_by="name")
    expected_page = expected.browse(offset=0, limit=1, **query)
    assert expected_page.total_count == 1 and expected_page.items[0].title == "电影甲"
    names = library.media.MediaServerBrowseIndexQuery(server=library.SERVER, library_id="b", played_filter="unplayed")
    expected_names = expected.browse_names(names)
    folders = files.member_folders(user.sub)[1]
    for folder in folders:
        library._folder_index(folder).published(()).pages.summary()
    load = Mock(side_effect=AssertionError("浏览回退不应装载全库"))
    monkeypatch.setattr(library.LocalLibrary, "_load", load)
    read = Mock(wraps=library._CardPages._cache)
    monkeypatch.setattr(library._CardPages, "_cache", lambda *args: read(*args))
    view = library.LocalLibrary(user, deferred=True)
    assert view.browse_names(names) == expected_names
    assert read.call_count == 0
    assert view.browse_items(start_index=0, limit=1, **query) == expected_page
    assert read.call_count == 2
    assert library.LocalLibrary(user, history=False, deferred=True).wallpapers(1) == expected.wallpapers(1)
    load.assert_not_called()


@pytest.mark.parametrize("count", [12, 13, 16, 32])
def test_many_libraries_share_live_revisions(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                            count: int) -> None:
    """
    跨越最近访问缓存容量后，严格查重仍能确认全部分库，真正掉盘则暂缓补缺。

    :param standalone: 隔离的成员、宿主和数据库
    :param monkeypatch: 启用与托管服务相同的读取路径
    :param count: 包括两个合并来源在内的分库数
    """
    state = standalone
    folders = json.loads(state.config.read_text())
    folders[0]["merge_group"] = "movies"
    for number in range(2, count):
        root = state.config.parent / f"extra{number}"
        root.mkdir()
        (root / f"Movie{number}.mp4").touch()
        folders.append(dict(id=f"c{number}", name=f"其他{number}", root=str(root), users=[7]))
    folders[-1]["merge_group"] = "movies"
    (root / f"Movie{count - 1}.nfo").write_text("<movie><title>电影甲</title><tmdbid>91</tmdbid></movie>")
    state.config.write_text(json.dumps(folders))
    assert state.chain.sync_local() == (count - 1, 0)
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    for _ in range(2):
        with mediaserver.media_library_scope(background=True):
            exists, missing = state.download.get_no_exists_info(MetaVideo("连续剧乙 S01"), state.tv,
                                                                raise_on_query_failure=True)
            assert not exists and missing["tmdb:92"][1].episodes == [2]
            assert state.module.get_instance().exists(state.film).itemid
    viewer = TokenPayload(sub=7, username="viewer")
    assert state.chain.user_library(viewer, paged=True).browse_items(start_index=0, limit=5).total_count == count - 2
    folders[0]["users"] = folders[-1]["users"] = []
    state.config.write_text(json.dumps(folders))
    assert state.chain.user_library(viewer, paged=True).browse_items(start_index=0, limit=5).total_count == count - 3
    root.rename(root.with_name("offline"))
    with mediaserver.media_library_scope(background=True), pytest.raises(mediaserver.MediaServerQueryDeferred):
        state.module.get_instance().exists(state.tv)


def test_local_relation_publication_is_atomic(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    旧投影回填、跨目录版本、同名分级、拒绝过期发布及中途写入失败均保留一致的代号。

    :param standalone: 独立 SQLite 会话和完整业务链
    :param monkeypatch: 在文件版本写入时注入中断
    """
    from sqlalchemy import event

    from app.db.models.mediaserver import LocalDirectory, LocalIndexState, LocalMediaEntry, LocalMediaVersion

    state = standalone
    repository = state.chain.media_server_repository
    assert state.chain.sync_local() == (2, 0)
    with state.sessions.begin() as db:
        for model in (LocalIndexState, LocalDirectory, LocalMediaEntry, LocalMediaVersion):
            db.query(model).delete()
        engine = db.get_bind()
    assert state.chain.sync_local() == (0, 0)
    before = repository.local_generations()
    assert set(before) == {"a", "b"}
    second = state.root / "second"
    second.mkdir()
    (second / "Film.mp4").touch()
    (second / "Film.nfo").write_text("<movie><title>电影甲</title><tmdbid>91</tmdbid><mpaa>PG</mpaa></movie>")

    def interrupt(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        """
        强制在已更新代号且写入部分关系后回滚。
        """
        if statement.startswith("INSERT INTO localmediaversion"):
            raise OSError("interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(OSError, match="interrupted"):
            state.chain.sync_local("a")
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert repository.local_generations() == before
    with state.sessions() as db:
        assert db.query(LocalDirectory).filter_by(library="a").count() == 1
        assert db.query(LocalMediaVersion).filter_by(library="a").count() == 1
    assert state.chain.sync_local("a") == (1, 0)
    after = repository.local_generations()
    assert before["a"] != after["a"] and before["b"] == after["b"]
    with pytest.raises(ValueError, match="其他任务"):
        repository.replace_local([], None, {}, batches=[], expected=before)
    with state.sessions() as db:
        work = db.query(LocalMediaEntry).filter_by(library="a").one()
        assert work.provider_id == "91" and work.title == "电影甲"
        versions = db.query(LocalMediaVersion).filter_by(work_id=work.item_id).all()
        assert {v.relative_path: v.classification for v in versions} == {"Film.mp4": "", "second/Film.mp4": "pg"}
        assert db.query(LocalMediaEntry).filter_by(library="b", kind="Episode").count() == 2
        assert db.query(LocalMediaEntry).filter_by(library="b", kind="Season").one().parent_id
    _restart_library(state, monkeypatch)
    (second / "Film.mp4").unlink()
    assert state.chain.sync_local("a") == (1, 0)
    with state.sessions() as db:
        assert db.query(LocalMediaVersion).filter_by(library="a").one().relative_path == "Film.mp4"
    state.config.write_text("[]")
    state.chain.sync_local()
    assert not repository.local_generations()


@pytest.mark.parametrize("failure", ["manifest", "cards", "offline", "cache-down"])
def test_recover_local_db_without_rescan(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                         failure: str) -> None:
    """
    重启时从同代已提交目录恢复版本，存储离线不得从数据库泄露作品。

    :param standalone: 独立文件目录和 SQLite 数据库
    :param monkeypatch: 注入与启动组合根一致的恢复端口
    :param failure: 回执、卡片、存储或整个缓存不可用
    """
    from app.application import localrefresh

    state = standalone
    repository = state.chain.media_server_repository
    queue = localrefresh.LocalRefreshQueue(state.chain.refresh_local_paths, files.settings_present,
                                           state.chain.sync_local, restore=repository.local_snapshot)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    assert state.chain.sync_local() == (2, 0)
    folder = files.folders(8)[0]
    index = library._folder_index(folder)
    if failure == "cards":
        assert index._pages._cache(0, index._pages._blocks[0][0]).write(b"invalid")
    else:
        index._checkpoint._path.write_text("invalid")
    _restart_library(state, monkeypatch)
    if failure == "offline":
        state.shows.rename(state.shows.with_name("removed"))
    if failure == "cache-down":
        monkeypatch.setattr(library.IndexCache, "read", lambda _: None)
        monkeypatch.setattr(library.IndexCache, "write", lambda *_: False)
    listing = Mock(side_effect=AssertionError("不应重新枚举"))
    monkeypatch.setattr(files, "_read_directory", listing)
    monkeypatch.setattr(localrefresh, "ThreadHelper", Mock(side_effect=AssertionError("无需回扫")))
    view = state.chain.user_library(TokenPayload(sub=8), history=False)
    if failure == "offline":
        assert not view.items and view.libraries()[0].index_state == "offline"
    else:
        assert sorted(row.episode_number for row in view.items.values() if row.item_type == "Episode") == [1, 3]
        assert len(view.paths) == 2
        # 回读成功后只保留目录定位。整个缓存不可写时仍需保留已核验的清单供播放和字幕授权。
        assert (files.folder_tree(folder)._state._pending is not None) == (failure == "cache-down")
    listing.assert_not_called()


@pytest.mark.parametrize("sort", ["name", "date_created", "premiere_date", "rating"])
def test_local_entry_page_keeps_order_across_roots(standalone: SimpleNamespace, sort: str) -> None:
    """
    跨库先定位主键再读取详情，前后页和完整授权视图的排序、内容与数量保持一致。
    """
    state = standalone
    for root, stem in ((state.root, "Alpha"), (state.shows, "Omega")):
        (root / f"{stem}.mp4").touch()
    assert state.chain.sync_local() == (4, 0)
    viewer = TokenPayload(sub=7, super_user=True)
    repo = state.chain.media_server_repository
    result = repo.local_revisions(repo.local_generations())
    assert set(result) == {"a", "b"}
    for direction in ("asc", "desc"):
        full = library.LocalLibrary(viewer).browse(offset=0, limit=4, sort_by=sort, sort_order=direction)
        actual = state.chain.user_library(viewer, paged=True).browse_items(
            start_index=1, limit=2, sort_by=sort, sort_order=direction,
        )
        assert actual.total_count == full.total_count == 4
        assert [(row.item_id, row.title) for row in actual.items] == [
            (row.item_id, row.title) for row in full.items[1:3]
        ]


def test_mixed_page_reads_only_selected_series(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    混合列表直接还原当页电影和整剧，保留分季统计、观看记录及版本路径，不读相邻作品分块。
    """
    state = standalone
    (state.shows / "Series.S02E01.mp4").touch()
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=8, username="viewer", super_user=True)
    initial = state.chain.user_library(user)
    episode = next(item for item in initial.items.values() if item.item_type == "Episode")
    initial.mark_played(episode.item_id, True)
    full = state.chain.user_library(user)
    expected = full.browse(offset=0, limit=2, sort_by="name")
    blocks = Mock(side_effect=AssertionError("当页季集已齐全，不应解码分块"))
    monkeypatch.setattr(library._CardPages, "_cache", blocks)
    view = state.chain.user_library(user, paged=True)
    page = view.browse_items(start_index=0, limit=2, sort_by="name")
    assert page.model_dump() == expected.model_dump()
    show = next(item for item in page.items if item.item_type == "Series")
    assert (show.child_count, show.season_count, show.episode_count, show.unplayed_count) == (2, 2, 3, 2)
    assert view.require(episode.item_id).played and view.paths == full.paths
    assert view.history.previous == full.history.previous
    viewer = TokenPayload(sub=8, username="other")
    selected = state.chain.user_library(viewer, paged=True).browse_items(start_index=0, limit=2)
    assert selected.total_count == 1 and selected.items[0].unplayed_count == 3
    assert not state.chain.user_library(TokenPayload(sub=9), paged=True).browse_items(start_index=0, limit=2).items
    blocks.assert_not_called()


def test_browse_cards_uses_episode_ids_for_member_history(standalone: SimpleNamespace,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """
    统一浏览接口只取分集编号。混合页电影断点、整剧跨季统计和成员隔离与完整视图一致。

    :param standalone: 独立授权分库和数据库
    :param monkeypatch: 检查查询返回的列值以及实际读取历史的范围
    """
    from app.application import localwatch

    state = standalone
    (state.shows / "Series.S02E01.mp4").touch()
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=8, username="viewer", super_user=True)
    initial = state.chain.user_library(user)
    episodes = [item.item_id for item in initial.items.values() if item.item_type == "Episode"]
    film = next(item.item_id for item in initial.items.values() if item.item_type == "Movie")
    config = localwatch.get_configured_user_configuration()
    config.set("viewer", "LibraryWatch." + initial.history.previous[film][0],
               {"position": 200, "duration": 800, "updated": 1})
    initial.mark_played(episodes[0], True)
    expected = state.chain.user_library(user).browse(offset=0, limit=2, sort_by="name")
    fetch = TransactionalMediaServerRepository._entry_details
    selected = []

    def observe(*args):
        """
        在结果离开数据库驱动时检查分集大字段是否已被排除。

        :param args: 本次真实分页查询的参数
        :return: 未改动的数据库查询结果
        """
        rows = fetch(*args)
        selected.append({row.item_id: row.detail for row in rows if row.kind == "Episode"})
        return rows

    monkeypatch.setattr(TransactionalMediaServerRepository, "_entry_details", staticmethod(observe))
    monkeypatch.setattr(library._CardPages, "_cache", Mock(side_effect=AssertionError("不应恢复分块")))
    with state.chain.member_scope(user, paged=True):
        actual = state.chain.browse_items(library.SERVER, start_index=0, limit=2, sort_by="name")
        assert actual.model_dump() == expected.model_dump()
        assert selected == [dict.fromkeys(episodes)]
        assert next(row for row in actual.items if row.item_id == film).resume_position_ms == 200
        show = next(row for row in actual.items if row.item_type == "Series")
        assert (show.season_count, show.episode_count, show.unplayed_count, show.played) == (2, 3, 2, False)
        initial.mark_played(show.item_id, True)
        watched, = state.chain.browse_items(library.SERVER, library_id="b").items
        assert watched.played and watched.unplayed_count == 0
    with state.chain.member_scope(TokenPayload(sub=8, username="other"), paged=True):
        other, = state.chain.browse_items(library.SERVER).items
        assert not other.played and other.unplayed_count == 3
        assert not state.chain.browse_items(library.SERVER, library_id="a").items


@pytest.mark.parametrize("fault", ["missing", "season", "work", "parent", "foreign"])
def test_browse_cards_falls_back_on_invalid_episode_links(standalone: SimpleNamespace,
                                                          monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """
    当季详情损坏、分集缺失或归属不符时丢弃本页汇总，重新读取同代分块和观看记录。

    :param standalone: 两个独立授权分库
    :param monkeypatch: 观察同代分块回退
    :param fault: 仅修改关系表中指定的条目
    """
    from app.db.models.mediaserver import LocalMediaEntry

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=8, username="viewer")
    view = state.chain.user_library(user)
    view.mark_played(next(iter(view.paths)), True)
    expected = state.chain.user_library(user).browse(offset=0, limit=2)
    with state.sessions.begin() as db:
        row = db.query(LocalMediaEntry).filter_by(kind="Episode").first()
        if fault == "missing":
            db.delete(row)
        elif fault == "season":
            db.query(LocalMediaEntry).filter_by(kind="Season").one().detail = b"invalid"
        elif fault == "work":
            row.work_id = "unknown"
        elif fault == "foreign":
            row.item_id = db.query(LocalMediaEntry).filter_by(library="a").one().item_id
        else:
            row.parent_id = "unknown"
    restore = Mock(wraps=library.LocalLibrary._resolve_pages)
    monkeypatch.setattr(library.LocalLibrary, "_resolve_pages", staticmethod(restore))
    with state.chain.member_scope(user, paged=True):
        page = state.chain.browse_items(library.SERVER, limit=2)
    assert page.model_dump() == expected.model_dump()
    assert page.items[0].unplayed_count == 1
    restore.assert_called_once()


@pytest.mark.parametrize("fault", ["missing", "corrupt", "generation"])
def test_series_page_rejects_incomplete_details(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                               fault: str) -> None:
    """
    读取分页回执后若代号改变、子项缺失或详情损坏，仍从同代分块还原完整整剧。
    """
    from app.db.models.mediaserver import LocalIndexState, LocalMediaEntry

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    user = TokenPayload(sub=8)
    expected = state.chain.user_library(user).browse(offset=0, limit=2)
    fetch = TransactionalMediaServerRepository._entry_details

    def interrupt(session, *args):
        """
        在回执和卡片查询之间模拟发布代变更或存储记录不完整。
        """
        row = session.query(LocalMediaEntry).filter_by(kind="Episode").first()
        if fault == "generation":
            session.query(LocalIndexState).filter_by(library="b").one().generation = "changed"
            row.detail = b"invalid"
        elif fault == "corrupt":
            row.detail = b"invalid"
        else:
            session.delete(row)
        session.flush()
        return fetch(session, *args)

    monkeypatch.setattr(TransactionalMediaServerRepository, "_entry_details", staticmethod(interrupt))
    view = state.chain.user_library(user, paged=True)
    resolve = Mock(wraps=view._resolve_pages)
    details = Mock(wraps=view._detail_page)
    monkeypatch.setattr(view, "_resolve_pages", resolve)
    monkeypatch.setattr(view, "_detail_page", details)
    actual = view.browse_items(start_index=0, limit=2)
    assert actual.model_dump() == expected.model_dump()
    assert details.call_count == int(fault != "generation")
    resolve.assert_called_once()


def test_local_entry_page_recovers_bad_detail(standalone: SimpleNamespace) -> None:
    """
    关系表电影卡片损坏时从同代分块还原，越界页仍返回准确总数，成员撤权后立即不可见。
    """
    from app.db.models.mediaserver import LocalMediaEntry

    state = standalone
    assert state.chain.sync_local() == (2, 0)
    with state.sessions.begin() as db:
        db.query(LocalMediaEntry).filter_by(library="a").one().detail = b"broken"
    user = TokenPayload(sub=7)
    view = state.chain.user_library(user, paged=True)
    page = view.browse_items(start_index=0, limit=2)
    assert page.total_count == 1 and [row.title for row in page.items] == ["电影甲"]
    empty = state.chain.user_library(user, paged=True).browse_items(start_index=2, limit=2)
    assert not empty.items and empty.total_count == 1
    state.config.write_text("[]")
    assert not state.chain.user_library(user, paged=True).browse_items(start_index=0, limit=2).items


def test_favorites_only_hydrate_the_visible_page(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    收藏列表先用已授权定位表过滤，再为当页读卡片及历史。分级变化会立即影响分页。
    """
    from app.api.dependencies import locallibrary
    from app.api.endpoints import mediaserver as endpoints
    from app.application.mediaserverfavorite import MediaServerFavoriteRecord

    state = standalone
    monkeypatch.setattr(library, "_CARD_BLOCK", 1)
    for number in range(10):
        (state.root / f"Other{number:02}.mp4").touch()
    assert state.chain.sync_local() == (12, 0)
    alice = TokenPayload(sub=7, username="alice")
    visible = state.chain.user_library(alice, history=False)
    keys = {row.title: key for key, row in visible.items.items()}
    bob = state.chain.user_library(TokenPayload(sub=8), history=False)
    hidden = next(key for key, row in bob.items.items() if row.item_type == "Series")
    records = [MediaServerFavoriteRecord(7, "owner", library.SERVER, key, "snapshot", 0.0)
               for key in [hidden, keys["电影甲"], *(keys[f"Other{n:02}"] for n in range(10))]]
    service = Mock()
    service.list_favorites.return_value = records
    _restart_library(state, monkeypatch)
    monkeypatch.setattr(locallibrary, "MediaServerChain", lambda: state.chain)
    monkeypatch.setattr(library, "managed_local_scan", lambda: True)
    reads = Mock(wraps=library._CardPages._cache)
    watch = Mock(return_value={})
    monkeypatch.setattr(library._CardPages, "_cache", lambda *args: reads(*args))
    monkeypatch.setattr(library.WatchHistory, "read_many", watch)
    result, = endpoints.list_favorites(server=library.SERVER, count=1, page=1, userinfo=alice, favorite_service=service)
    assert result.item_id == keys["电影甲"] and result.favorite and reads.call_count == 1
    assert watch.call_count == 1 and set(watch.call_args.args[0]) == {keys["电影甲"]}
    config = json.loads(state.config.read_text())
    config[0]["allowed_ratings"] = {"7": []}
    state.config.write_text(json.dumps(config))
    assert not endpoints.list_favorites(server=library.SERVER, count=1, page=1, userinfo=alice, favorite_service=service)


def test_local_legacy_page_filters_while_relational_index_is_unavailable(standalone: SimpleNamespace) -> None:
    """
    旧投影仍可按媒体类型、年份和文字筛选。名称索引留给应用层回退路径。
    """
    from dataclasses import replace

    from app.application.mediaserver import LocalPageQuery
    from app.db.models.mediaserver import LocalIndexState

    assert standalone.chain.sync_local() == (2, 0)
    repository = standalone.chain.media_server_repository
    revisions = repository.local_revisions(repository.local_generations())
    query = LocalPageQuery(revisions, {MediaType.MOVIE.value}, "电影", "2024", "name", False, 0, 10)
    identifiers, count = repository.local_page(query)
    assert count == len(identifiers) == 1
    with standalone.sessions.begin() as session:
        session.query(LocalIndexState).delete()
    assert repository.local_page(query) == (identifiers, count)
    assert repository.local_page(replace(query, keyword="%")) == ([], 0)
    receive_names = Mock()
    assert repository.local_page(replace(query, receive_names=receive_names)) is None
    receive_names.assert_not_called()


def test_local_repository_rejects_interrupted_generation_and_handles_empty_candidates(standalone: SimpleNamespace) -> None:
    """
    模拟分页期间提交回执改变，拒收旧代卡片和首字母。空候选不需要数据库连接。
    """
    from dataclasses import replace

    from app.application.mediaserver import LocalCandidateQuery, LocalPageQuery

    assert standalone.chain.sync_local() == (2, 0)
    repository = standalone.chain.media_server_repository
    revisions = repository.local_revisions(repository.local_generations())
    query = LocalPageQuery(revisions, set(), "", None, "name", False, 0, 10)
    receive = Mock()
    with standalone.sessions() as session:
        assert repository._entry_page(session, replace(query, receive=receive), ["expired"] * 2, 2) is None
        assert repository._entry_page(session, replace(query, offset=5), ["expired"] * 2, 2) is None
        assert repository._entry_page(session, replace(query, receive_names=receive), ["expired"] * 2, 2) is None
    receive.assert_not_called()
    connection = Mock(side_effect=AssertionError("空候选不应访问数据库"))
    assert TransactionalMediaServerRepository(connection).local_candidates(LocalCandidateQuery(revisions, set(), set())) == {}
    connection.assert_not_called()


def test_scheduled_change_only_loads_changed_library(standalone: SimpleNamespace,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """
    只改一个独立库时，不加载其他库卡片。重用定位表不能覆盖旧代或跳过新集和移除库。
    """
    state = standalone
    assert state.chain.sync_local() == (2, 0)
    _restart_library(state, monkeypatch)
    repo = state.chain.media_server_repository
    previous = repo.local_generations()
    publish = Mock(wraps=repo.replace_local)
    monkeypatch.setattr(repo, "replace_local", publish)
    read = library._CardPages.groups
    loaded = []

    def record(pages, *args, **kwargs):
        """
        记录为增量比较实际恢复了哪些分库。
        """
        loaded.append(pages.root)
        return read(pages, *args, **kwargs)

    monkeypatch.setattr(library._CardPages, "groups", record)
    (state.shows / "Series.S01E02.mp4").touch()
    assert state.chain.sync_local(scheduled=True) == (1, 0)
    assert loaded == [state.shows]
    assert repo.local_generations()["a"] == previous["a"]
    batch, = publish.call_args.kwargs["batches"]
    assert batch.library == "b" and batch.base_fingerprint
    assert publish.call_args.args[1] == {"b"}
    with state.sessions() as db:
        assert db.query(MediaServerItem).filter_by(media_id="91").one().title == "电影甲"
        assert db.query(MediaServerItem).filter_by(media_id="92").one().seasoninfo == {"1": [1, 2, 3]}
    state.config.write_text(json.dumps([dict(id="b", name="收藏", root=str(state.shows), users=[8])]))
    assert state.chain.sync_local(scheduled=True) == (0, 1)
    assert set(repo.local_generations()) == {"b"}


@pytest.mark.parametrize("outcome", ["success", "stopped", "failed"])
def test_local_scan_returns_memory_after_scope(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                                outcome: str) -> None:
    """
    成功、停止和异常都先断开任务的媒体目录引用，再由扫描线程执行一次回收。
    """
    from app.application.localrefresh import LocalScanStopped

    scopes = []
    release = Mock(side_effect=lambda: scopes.append(mediaserver.current_library_scope()))
    monkeypatch.setattr("app.chain.mediaserver.release_task_memory", release)
    if outcome == "success":
        assert standalone.chain.sync_local() == (2, 0)
    else:
        error = LocalScanStopped() if outcome == "stopped" else OSError("failed")
        monkeypatch.setattr(standalone.chain, "_publish_local_snapshot", Mock(side_effect=error))
        if outcome == "stopped":
            assert standalone.chain.sync_local() is None
        else:
            with pytest.raises(OSError, match="failed"):
                standalone.chain.sync_local()
    assert scopes == [None]


@pytest.fixture
def worker_queue(standalone: SimpleNamespace, monkeypatch: pytest.MonkeyPatch):
    """
    为隔离数据库装配宿主实际使用的独立索引入口，不启动调度器。
    """
    from app.application import localrefresh
    from app.startup.composition.localindex import execute_local_index

    chain = standalone.chain
    queue = localrefresh.LocalRefreshQueue(chain.refresh_local_paths, files.settings_present, chain.sync_local,
                                           execute=execute_local_index, restore=chain.media_server_repository.local_snapshot)
    monkeypatch.setattr(localrefresh, "_queue", queue)
    yield queue
    queue.close()


def test_worker_publishes_after_exit(standalone: SimpleNamespace, worker_queue, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    完整、增量和定时刷新使用独立进程。在父进程提交时扫描器已经退出，旧代仍可读。
    """
    from app.adapters.system.workers import process as worker_process

    state = standalone
    chain = state.chain
    processes = []
    start = worker_process.subprocess.Popen

    def spawn(*args, **kwargs):
        """
        记录真实进程供写入前检查。
        """
        process = start(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker_process.subprocess, "Popen", spawn)
    monkeypatch.setattr(library.LocalCatalog, "prepare_batches", Mock(side_effect=AssertionError("主进程构建了卡片")))
    assert chain.sync_local(recheck_metadata=True) == (2, 0)
    folder = files.library_settings({}).folders[0]
    index = library._folder_index(folder)
    assert index._pages is None
    old, status = index.current(None)
    assert status is None and [row.title for row in old.items.values()] == ["电影甲"]
    repo = chain.media_server_repository
    previous = repo.local_generations()
    publish = repo.replace_local

    def check_commit(*args, **kwargs):
        """
        旧读者直至事务发布前仍可使用旧代。
        """
        assert processes[-1].returncode == 0
        assert index.current(None)[0].items == old.items
        return publish(*args, **kwargs)

    monkeypatch.setattr(repo, "replace_local", check_commit)
    target = state.root / "Film.nfo"
    target.write_text("<movie><title>新名字</title><tmdbid>91</tmdbid></movie>")
    chain.refresh_local_paths({target})
    assert worker_queue.status.state == "complete"
    assert [row.title for row in index.current(None)[0].items.values()] == ["新名字"]
    assert [row.title for row in old.items.values()] == ["电影甲"]
    assert repo.local_generations()["a"] != previous["a"]
    assert repo.local_generations()["b"] == previous["b"]
    assert chain.sync_local(scheduled=True) == (0, 0)
    assert len({process.pid for process in processes}) == 3
    assert all(process.returncode == 0 for process in processes)
    assert not list(state.config.parent.glob("index-*"))


@pytest.mark.parametrize("fault", ["stop", "exit", "config", "offline", "commit", "generation", "truncate"])
def test_worker_discards_incomplete_scan(standalone: SimpleNamespace, worker_queue,
                                        monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """
    中止、异常退出、配置或挂载变化、代号冲突和临时文件缺失均不得发布候选。
    """
    from sqlalchemy import event

    from app.adapters.system.workers import process as worker_process
    from app.db.models.mediaserver import LocalIndexState, LocalMediaEntry

    state = standalone
    chain = state.chain
    assert chain.sync_local() == (2, 0)
    folder = files.library_settings({}).folders[0]
    index = library._folder_index(folder)
    assert index.current(None)[0]
    previous = chain.media_server_repository.local_generations()
    (state.root / "Another.mp4").touch()
    processes = []
    start = worker_process.subprocess.Popen
    from app.adapters.system.workers import runner

    run = runner.run

    def spawn(*args, **kwargs):
        """
        通过真实进程模拟启动后立即异常退出或用户停止。
        """
        process = start(*args, **kwargs)
        processes.append(process)
        if fault == "exit":
            process.kill()
        if fault == "stop":
            worker_queue.stop_scan()
        return process

    def intervene(spec, request, **kwargs):
        """
        仅在子进程完成后注入冲突，避免测试依赖进度上报的精确时机。
        """
        result = run(spec, request, **kwargs)
        if fault == "config":
            state.config.write_text(state.config.read_text() + " ")
        elif fault == "offline":
            state.root.rename(state.root.with_name("removed"))
        elif fault == "generation":
            with state.sessions.begin() as db:
                db.query(LocalIndexState).filter_by(library="a").one().generation = "next"
            previous["a"] = "next"
        elif fault == "truncate":
            (Path(request["root"]) / "0.entries").write_bytes(b"")
        return result

    def stop_during_commit(_connection, _cursor, statement, _parameters, _context, _many):
        """
        已进入投影写入阶段才停止，验证工作单元会整体回滚。
        """
        if fault == "commit" and statement.startswith("INSERT INTO mediaserveritem"):
            worker_queue.stop_scan()

    monkeypatch.setattr(worker_process.subprocess, "Popen", spawn)
    monkeypatch.setattr(runner, "run", intervene)
    with state.sessions() as db:
        engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", stop_during_commit)
    try:
        if fault in ("stop", "commit"):
            assert chain.sync_local("a") is None
            assert worker_queue.status.state == "stopped"
        else:
            with pytest.raises((mediaserver.MediaServerQueryError, OSError, ValueError)):
                chain.sync_local("a")
            assert worker_queue.status.state == "failed"
    finally:
        event.remove(engine, "before_cursor_execute", stop_during_commit)
    assert processes and processes[0].returncode is not None
    assert chain.media_server_repository.local_generations() == previous
    assert not list(state.config.parent.glob("index-*"))
    with state.sessions() as db:
        assert db.query(LocalMediaEntry).filter_by(library="a").count() == 1
        assert db.query(MediaServerItem).filter_by(library="a").one().title == "电影甲"
    if fault != "offline":
        assert [row.title for row in index.current(None)[0].items.values()] == ["电影甲"]
        if fault not in ("stop", "exit"):
            assert not index.confirmed_pages(index._pages)


def test_worker_cloud_reader_and_offline_group(stored_library: SimpleNamespace, worker_queue) -> None:
    """
    网盘复用宿主会话，描述文件由独立进程解析。同组合并库掉线时两库都保留旧数据。
    """
    state = stored_library
    state.reader.get_file_stream_url = Mock(wraps=state.reader.get_file_stream_url)
    state.reader.open_file_stream = Mock(wraps=state.reader.open_file_stream)
    for storage in ("cloud-b", "cloud-c"):
        state.data[storage][state.root / "poster.jpg"] = bytes(200000)
        state.data[storage][state.root / "Film.strm"] = b"https://example.invalid/never-read"
    state.config.write_text(json.dumps([dict(id=key, name=key, root=str(state.root), storage=key,
                                            storage_type=kind, merge_group="group", users=[7])
                                       for key, kind in (("cloud-b", "u115"), ("cloud-c", "alipan"))]))
    assert state.chain.sync_local("cloud-b") == (3, 0)
    for fetch in (state.reader.get_file_stream_url, state.reader.open_file_stream):
        assert {call.args[0].name for call in fetch.call_args_list} == {"Film.nfo", "tvshow.nfo"}
    with state.sessions() as db:
        assert {row.title for row in db.query(MediaServerItem)} == {"cloud-b", "cloud-c", "Serie"}
    previous = state.chain.media_server_repository.local_generations()
    state.data["cloud-c"][state.root / "Added.mp4"] = b"video"
    state.offline.add("cloud-b")
    assert state.chain.sync_local("cloud-c") == (0, 0)
    assert "跳过 2 个分库" in worker_queue.status.message
    assert state.chain.media_server_repository.local_generations() == previous


def test_worker_prepares_smb_without_database(stored_library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    """
    独立入口只用传入的 SMB 实例准备候选。即使提供方输出普通日志也不会混入回执或写入数据库。
    """
    import runpy
    import sys
    from io import BytesIO

    from app.adapters.system import readonlystorage
    from app.adapters.system.workers.protocol import encode
    from app.application.storage import StorageHelper
    from app.modules.filemanager.storages import smb
    from app.startup.composition import localindex

    prepare = library.LocalCatalog.prepare_batches
    metadata = []

    def inspect_batches(*args, **kwargs):
        """
        扫描端在进入作品投影前已写完全部关系行，返回批次只携带清单和变更范围。
        """
        batches = prepare(*args, **kwargs)
        for number, batch in enumerate(batches):
            assert not batch.directories and not batch.entries and not batch.versions
            for key in ("directories", "versions", "entries"):
                rows = (tmp_path / f"{number}.{key}").read_bytes().splitlines()
                assert len(rows) == batch.manifest[key] > 0
            metadata.append(batch.manifest)
        return batches

    monkeypatch.setattr(library.LocalCatalog, "prepare_batches", inspect_batches)
    state = stored_library
    account = state.accounts[0]
    previous = StorageHelper.get_storagies()
    share = Mock(get_item_strict=lambda path: state.reader.get_file_item_strict(account.id, path),
                 list_strict=state.reader.list_files_strict, open_file_stream=state.reader.open_file_stream)
    monkeypatch.setattr(smb, "SMB", Mock(return_value=share))
    reader = localindex._ShareReader()
    assert reader.supports_file_stream(account.id)
    assert reader.get_file_stream_url(None) is None
    with pytest.raises(OSError):
        reader._share(None)
    # 不替换测试宿主的全局运行时工厂。检查子进程向每个端口提供的绑定。
    for owner, method in ((localindex, "configure_runtime_setting_provider"), (localindex, "configure_platform_cache"),
                          (localindex, "configure_storage_reader"), (localindex, "configure_recognition_runtime"),
                          (localindex.customization, "configure_customization_provider"),
                          (localindex.variant, "configure_content_variant_provider"),
                          (localindex.releasegroup, "configure_release_groups_provider"),
                          (localindex.words, "configure_custom_words_provider")):
        monkeypatch.setattr(owner, method, Mock())

    monkeypatch.setattr(readonlystorage, "_reader", lambda: reader)
    request = dict(root=str(tmp_path), settings=localindex._settings(), accounts=[account],
                   revision=files.library_settings({}).revision, library_id=state.folders[account.id].id,
                   incremental=False, recheck_metadata=True, paths=[], expected={}, committed={})
    output = tmp_path / "response"
    with output.open("wb") as pipe, monkeypatch.context() as streams:
        streams.setattr(sys, "stdout", pipe)
        streams.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(
            encode("test", "start", dict(name="localmedia.index", request=request))
        )))
        streams.setattr(sys, "path", list(sys.path))
        streams.setattr(sys, "argv", ["MoviePilot", "--worker"])
        with pytest.raises(SystemExit) as exit_status:
            runpy.run_path(str(Path(library.__file__).parents[2] / "main.py"), run_name="__main__")
        assert exit_status.value.code == 0
    assert localindex.configure_storage_reader.call_args.args[1]() == [account]
    assert localindex.configure_runtime_setting_provider.call_args.args[0]("CONFIG_PATH") == str(tmp_path)
    messages = [json.loads(line) for line in output.read_bytes().splitlines()]
    assert messages[0]["type"] == "hello" and messages[1]["data"]["value"] == 0
    candidate = localindex._candidate(tmp_path, messages[-1]["data"])
    assert {item.title for item in candidate.items} == {"nas-a", "Serie"}
    batch, = candidate.batches
    assert metadata == [batch.manifest]
    assert len(list(batch.entries)) == batch.manifest["entries"]
    assert len(list(batch.versions)) == batch.manifest["versions"]
    assert len(list(batch.directory_rows)) == batch.manifest["directories"]
    assert state.chain.media_server_repository.local_generations() == {}
    assert StorageHelper.get_storagies() == previous


def test_worker_proxy_checks_read_boundaries(stored_library: SimpleNamespace) -> None:
    """
    仅代理当前库的根、直接子目录与长度受限的 NFO。拒绝越界路径和读取影片。
    """
    from app.adapters.system import indexworker
    from app.adapters.system.workers.protocol import Channel

    state = stored_library
    directory = state.folders["cloud-b"].remote
    output = Mock(spec=Channel)
    output.request.side_effect = lambda query: indexworker.read_storage({"cloud-b": directory}, query)
    proxy = indexworker.ProxyDirectory(directory, "cloud-b", output)
    with pytest.raises(OSError):
        proxy.get(state.root.parent, directory=True)
    root = proxy.get(state.root, directory=True)
    items = {item.name: item for item in proxy.children(root)}
    assert proxy.read_small(items["Film.nfo"], 1024) == state.data["cloud-b"][state.root / "Film.nfo"]
    with pytest.raises(ValueError):
        proxy.read_small(items["Film.nfo"], 1)
    with pytest.raises(OSError):
        proxy.read_small(items["Film.mp4"], 1024)
    state.offline.add("cloud-b")
    with pytest.raises(OSError):
        proxy.children(items["TV"])
    with pytest.raises(ValueError):
        proxy.read_small(items["Film.nfo"].model_copy(update={"size": 2000000}), 1024)


@pytest.mark.parametrize("truncate", [False, True])
def test_worker_large_directory_transfer(stored_library: SimpleNamespace, tmp_path: Path,
                                         truncate: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    大目录按行交接，校验失败也删除中转文件，下一轮可以继续读取。
    """
    from app.adapters.system import indexworker
    from app.adapters.system.workers.protocol import Channel
    from app.schemas.file import FileItem

    directory = stored_library.folders["cloud-b"].remote
    children = [FileItem(name=str(number)) for number in range(300)]
    monkeypatch.setattr(directory, "children", lambda _: children)
    path = tmp_path / "children.jsonl"

    def respond(query):
        """
        仅传递摘要，验证读取前被截短的清单会被拒绝。
        """
        result = indexworker.read_storage({"cloud-b": directory}, query, tmp_path)
        assert set(result) == {"rows"} and path.exists()
        if truncate:
            path.write_bytes(b"")
        return result

    output = Mock(spec=Channel)
    output.request.side_effect = respond
    proxy = indexworker.ProxyDirectory(directory, "cloud-b", output, tmp_path)
    if truncate:
        with pytest.raises(OSError):
            proxy.children(FileItem())
    else:
        rows = proxy.iter_children(FileItem())
        assert next(rows) == children[0] and path.exists()
        rows.close()
        assert not path.exists()
        assert proxy.children(FileItem()) == children
    assert not path.exists()
