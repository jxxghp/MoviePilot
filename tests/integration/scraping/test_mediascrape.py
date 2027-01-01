"""
验证媒体刮削的文件路径、元数据策略、图片别名和事件分发。
"""

from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

# 使用导入期替身隔离站点与配置依赖，因此导入位置受控。
# 测试先准备环境与依赖替身，再导入刮削模块。
# ruff: noqa: E402
from app.testing import stub_modules

# 仅在 import 期用假模块替换依赖，退出 with 后还原，避免污染后续测试的 sys.modules
_systemconfig_stub = MagicMock()
_systemconfig_stub.SystemConfigOper.return_value.get.return_value = None
with stub_modules(
    {
        "app.application.site.sites": MagicMock(),
        "app.db.oper.systemconfig": _systemconfig_stub,
    }
):
    from app.chain.scraping import ScrapingChain, ScrapingConfig, ScrapingOption
    from app.domain.context import MediaInfo
    from app.domain.metainfo import MetaInfo
    from app.runtime.events import Event
    from app.schemas.file import FileItem
    from app.schemas.mediaserver import RefreshMediaItem
    from app.schemas.system import ScrapingArtwork
    from app.schemas.types import (
        EventType,
        MediaSource,
        MediaType,
        ScrapingMetadata,
        ScrapingPolicy,
        ScrapingTarget,
        SystemConfigKey,
    )


@pytest.fixture
def _isolated_scraping_chain():
    """
    暂时移出已有刮削链单例，用例结束后恢复原实例，避免替身泄漏。

    :yields: 每个用例独立创建的刮削链
    """
    key = (ScrapingChain, (), frozenset())
    original = ScrapingChain._instances.pop(key, None)
    try:
        yield ScrapingChain()
    finally:
        ScrapingChain._instances.pop(key, None)
        if original is not None:
            ScrapingChain._instances[key] = original


@pytest.fixture
def path_context(_isolated_scraping_chain):
    """
    提供用于元数据路径推导的存储替身。

    :return: 当前测试组所需的刮削上下文
    """
    path_context = SimpleNamespace()
    path_context.media_chain = _isolated_scraping_chain
    path_context.media_chain.storagechain = MagicMock()

    return path_context


@pytest.fixture
def nfo_context(_isolated_scraping_chain):
    """
    提供元数据生成、保存和刮削策略的独立替身。

    :return: 当前测试组所需的刮削上下文
    """
    nfo_context = SimpleNamespace()
    nfo_context.media_chain = _isolated_scraping_chain
    nfo_context.media_chain.storagechain = MagicMock()
    nfo_context.media_chain.metadata_nfo = MagicMock(return_value="<nfo></nfo>")
    nfo_context.media_chain._save_file = MagicMock()
    nfo_context.media_chain.scraping_policies = MagicMock()

    nfo_context.fileitem = FileItem(path="/movies/Avatar (2009)", name="Avatar (2009)", type="dir", storage="local")
    nfo_context.meta = MetaInfo("Avatar (2009)")
    nfo_context.mediainfo = MediaInfo()

    return nfo_context


@pytest.fixture
def image_context(_isolated_scraping_chain):
    """
    提供图片生成与下载替身，并保留真实下载方法用于定向验证。

    :return: 当前测试组所需的刮削上下文
    """
    image_context = SimpleNamespace()
    image_context.media_chain = _isolated_scraping_chain
    image_context.original_download = image_context.media_chain._download_and_save_image
    image_context.media_chain.storagechain = MagicMock()
    image_context.media_chain.metadata_img = MagicMock()
    image_context.media_chain._download_and_save_image = MagicMock()
    image_context.media_chain.scraping_policies = MagicMock()

    return image_context


@pytest.fixture
def tv_context(_isolated_scraping_chain):
    """
    提供电视剧目录初始化所需的元数据和图片刮削替身。

    :return: 当前测试组所需的刮削上下文
    """
    tv_context = SimpleNamespace()
    tv_context.media_chain = _isolated_scraping_chain
    tv_context.media_chain.storagechain = MagicMock()
    tv_context.media_chain._scrape_nfo_generic = MagicMock()
    tv_context.media_chain._scrape_images_generic = MagicMock()

    return tv_context


@pytest.fixture
def event_context(_isolated_scraping_chain):
    """
    提供刮削事件分发所需的独立链与存储替身。

    :return: 当前测试组所需的刮削上下文
    """
    event_context = SimpleNamespace()
    event_context.media_chain = _isolated_scraping_chain
    event_context.media_chain.storagechain = MagicMock()

    return event_context


def test_movie_file_nfo_path(path_context) -> None:
    """
    电影文件的元数据使用同名文件并写入父目录。
    """
    fileitem = FileItem(path="/movies/avatar.mkv", name="avatar.mkv", type="file", storage="local")
    parent_item = FileItem(path="/movies", name="movies", type="dir", storage="local")
    path_context.media_chain.storagechain.get_parent_item.return_value = parent_item

    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem, item_type=ScrapingTarget.MOVIE, metadata_type=ScrapingMetadata.NFO
    )
    assert target_item == parent_item
    assert target_path == Path("/movies/avatar.nfo")


def test_scraping_config_does_not_share_policy_state_between_instances(path_context) -> None:
    """
    刮削配置实例之间不应共享已删除或覆盖过的策略。
    """
    first_config = ScrapingConfig({"movie_nfo": ScrapingPolicy.SKIP})
    second_config = ScrapingConfig({})

    assert ScrapingPolicy.SKIP == first_config.option(ScrapingTarget.MOVIE, ScrapingMetadata.NFO).policy
    assert ScrapingPolicy.MISSINGONLY == second_config.option(ScrapingTarget.MOVIE, ScrapingMetadata.NFO).policy


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, ScrapingPolicy.MISSINGONLY),
        (False, ScrapingPolicy.SKIP),
        ("skip", ScrapingPolicy.SKIP),
        ("missingOnly", ScrapingPolicy.MISSINGONLY),
        ("always", ScrapingPolicy.OVERWRITE),
        ("overwrite", ScrapingPolicy.OVERWRITE),
        ("upgrade", ScrapingPolicy.UPGRADE),
    ],
)
def test_scraping_config_compatibility(value, expected) -> None:
    """
    旧布尔、历史覆盖别名和原生端刮削策略均应按原意执行，省略歌词策略时保留质量升级。
    """
    config = ScrapingConfig({"movie_nfo": value})
    assert config.option("movie", "nfo").policy == expected
    assert config.option("music", "lyrics").is_upgrade
    assert config.option("episode", "thumb").policy == ScrapingPolicy.MISSINGONLY


def test_movie_dir_nfo_path(path_context) -> None:
    """
    电影目录的元数据使用目录名称。
    """
    fileitem = FileItem(path="/movies/Avatar (2009)", name="Avatar (2009)", type="dir", storage="local")

    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem, item_type=ScrapingTarget.MOVIE, metadata_type=ScrapingMetadata.NFO
    )
    assert target_item == fileitem
    assert target_path == Path("/movies/Avatar (2009)/Avatar (2009).nfo")


def test_tv_dir_nfo_path(path_context) -> None:
    """
    剧集目录的元数据使用 tvshow.nfo。
    """
    fileitem = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem, item_type=ScrapingTarget.TV, metadata_type=ScrapingMetadata.NFO
    )
    assert target_item == fileitem
    assert target_path == Path("/tv/Show/tvshow.nfo")


def test_season_dir_nfo_path(path_context) -> None:
    """
    季目录的元数据使用 season.nfo。
    """
    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem, item_type=ScrapingTarget.SEASON, metadata_type=ScrapingMetadata.NFO
    )
    assert target_item == fileitem
    assert target_path == Path("/tv/Show/Season 1/season.nfo")


def test_season_dir_poster_path(path_context) -> None:
    """
    季海报在季目录内使用统一的 poster.jpg 名称。
    """
    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem,
        item_type=ScrapingTarget.SEASON,
        metadata_type=ScrapingMetadata.POSTER,
        filename_hint="season01-poster.jpg",
    )
    assert target_item == fileitem
    assert target_path == Path("/tv/Show/Season 1/poster.jpg")


def test_season_dir_poster_paths_include_root_and_season_dir(path_context) -> None:
    """
    季海报应同时写剧集根目录和季目录，兼容不同媒体库。
    """
    parent_item = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    targets = path_context.media_chain._get_target_fileitems_and_paths(
        current_fileitem=fileitem,
        item_type=ScrapingTarget.SEASON,
        metadata_type=ScrapingMetadata.POSTER,
        filename_hint="season01-poster.jpg",
        parent_fileitem=parent_item,
    )
    assert targets == [
        (parent_item, Path("/tv/Show/season01-poster.jpg")),
        (fileitem, Path("/tv/Show/Season 1/poster.jpg")),
    ]


def test_season_dir_specials_poster_path(path_context) -> None:
    """
    特别篇海报在特别篇目录内使用 poster.jpg。
    """
    fileitem = FileItem(path="/tv/Show/Specials", name="Specials", type="dir", storage="local")
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem,
        item_type=ScrapingTarget.SEASON,
        metadata_type=ScrapingMetadata.POSTER,
        filename_hint="season-specials-poster.jpg",
    )
    assert target_item == fileitem
    assert target_path == Path("/tv/Show/Specials/poster.jpg")


@pytest.mark.parametrize("write_root", [True, False])
@pytest.mark.parametrize("season_name", ["season01", "season-specials"])
@pytest.mark.parametrize("image_type", ["poster", "banner", "thumb", "backdrop", "landscape"])
def test_season_image_root_switch(path_context, write_root, season_name, image_type) -> None:
    """
    根目录开关覆盖普通季、特别篇及各类季图片，保留季目录文件名和扩展名。
    """
    chain = path_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_season_image_to_root=write_root)
    parent = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    season = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    chain.storagechain.get_parent_item.return_value = parent
    filename = f"{season_name}-{image_type}.png"

    targets = chain._get_target_fileitems_and_paths(
        current_fileitem=season,
        item_type=ScrapingTarget.SEASON,
        metadata_type=ScrapingMetadata(image_type),
        filename_hint=filename,
    )

    expected = [(season, Path(season.path) / f"{image_type}.png")]
    if write_root:
        expected.insert(0, (parent, Path(parent.path) / filename))
        chain.storagechain.get_parent_item.assert_called_once_with(season)
    else:
        chain.storagechain.get_parent_item.assert_not_called()
    assert targets == expected


def test_movie_file_image_path_uses_parent_dir(path_context) -> None:
    """
    直接刮削电影文件时，图片应保存到父目录。
    """
    fileitem = FileItem(path="/movies/Avatar/Avatar.mkv", name="Avatar.mkv", type="file", storage="local")
    parent_item = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem,
        item_type=ScrapingTarget.MOVIE,
        metadata_type=ScrapingMetadata.POSTER,
        filename_hint="poster.jpg",
        parent_fileitem=parent_item,
    )
    assert target_item == parent_item
    assert target_path == Path("/movies/Avatar/poster.jpg")


def test_episode_file_nfo_path(path_context) -> None:
    """
    单集元数据与视频同名并写入父目录。
    """
    fileitem = FileItem(path="/tv/Show/Season 1/S01E01.mp4", name="S01E01.mp4", type="file", storage="local")
    parent_item = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    path_context.media_chain.storagechain.get_parent_item.return_value = parent_item
    target_item, target_path = path_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem, item_type=ScrapingTarget.EPISODE, metadata_type=ScrapingMetadata.NFO
    )
    assert target_item == parent_item
    assert target_path == Path("/tv/Show/Season 1/S01E01.nfo")


def test_scrape_nfo_off(nfo_context) -> None:
    """
    跳过策略不生成或保存元数据。
    """
    nfo_context.media_chain.scraping_policies.option.return_value = ScrapingOption("movie", "nfo", ScrapingPolicy.SKIP)
    nfo_context.media_chain._scrape_nfo_generic(
        nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
    )
    nfo_context.media_chain.metadata_nfo.assert_not_called()
    nfo_context.media_chain._save_file.assert_not_called()


def test_scrape_nfo_on_exists_skip(nfo_context) -> None:
    """
    仅补缺策略保留已有元数据文件。
    """
    nfo_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "nfo", ScrapingPolicy.MISSINGONLY
    )
    # 模拟已有元数据文件。
    nfo_context.media_chain.storagechain.get_file_item.return_value = FileItem(
        path="/movies/Avatar (2009)/Avatar (2009).nfo", name="Avatar (2009).nfo", type="file", storage="local"
    )

    nfo_context.media_chain._scrape_nfo_generic(
        nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
    )
    nfo_context.media_chain.metadata_nfo.assert_not_called()
    nfo_context.media_chain._save_file.assert_not_called()


def test_scrape_nfo_on_not_exists_scrape(nfo_context) -> None:
    """
    仅补缺策略在元数据文件不存在时生成并保存。
    """
    nfo_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "nfo", ScrapingPolicy.MISSINGONLY
    )
    # 模拟元数据文件缺失。
    nfo_context.media_chain.storagechain.get_file_item.return_value = None

    nfo_context.media_chain._scrape_nfo_generic(
        nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
    )
    nfo_context.media_chain.metadata_nfo.assert_called_once()
    nfo_context.media_chain._save_file.assert_called_once()


def test_scrape_nfo_overwrite_exists_scrape(nfo_context) -> None:
    """
    覆盖策略重新生成并保存已有元数据。
    """
    nfo_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "nfo", ScrapingPolicy.OVERWRITE
    )
    # 模拟已有元数据文件。
    nfo_context.media_chain.storagechain.get_file_item.return_value = FileItem(
        path="/movies/Avatar (2009)/Avatar (2009).nfo", name="Avatar (2009).nfo", type="file", storage="local"
    )

    nfo_context.media_chain._scrape_nfo_generic(
        nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
    )
    nfo_context.media_chain.metadata_nfo.assert_called_once()
    nfo_context.media_chain._save_file.assert_called_once()


def test_scrape_nfo_success_records_refresh(nfo_context, monkeypatch) -> None:
    """
    成功保存 NFO 后，在批次结束时提交对应媒体条目的刷新请求。
    """
    chain = nfo_context.media_chain
    chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "nfo", ScrapingPolicy.MISSINGONLY
    )
    chain.storagechain.get_file_item.return_value = None
    nfo_context.mediainfo = MediaInfo(title="Avatar", year="2009")
    submit = MagicMock()
    monkeypatch.setattr(chain, "_submit_mediaserver_refresh", submit)

    with chain._nfo_refresh_batch():
        chain._scrape_nfo_generic(
            nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
        )

    submit.assert_called_once()
    assert submit.call_args.args[0] == [
        RefreshMediaItem(
            title="Avatar",
            year="2009",
            type=MediaType.MOVIE,
            target_path=Path("/movies/Avatar (2009)"),
        )
    ]


def test_scrape_episode_nfo_records_season_episode(nfo_context, monkeypatch) -> None:
    """
    单集 NFO 成功保存后，刷新项携带季集号供媒体服务器兜底定位。
    """
    chain = nfo_context.media_chain
    chain.scraping_policies.option.return_value = ScrapingOption(
        "episode", "nfo", ScrapingPolicy.MISSINGONLY
    )
    chain.storagechain.get_file_item.return_value = None
    nfo_context.mediainfo = MediaInfo(title="Show", year="2026")
    fileitem = FileItem(
        path="/tv/Show/Season 1/S01E01.mkv", name="S01E01.mkv", type="file", storage="local"
    )
    parent = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    submit = MagicMock()
    monkeypatch.setattr(chain, "_submit_mediaserver_refresh", submit)

    with chain._nfo_refresh_batch():
        chain._scrape_nfo_generic(
            fileitem,
            MetaInfo("Show S01E01"),
            nfo_context.mediainfo,
            ScrapingTarget.EPISODE,
            parent_fileitem=parent,
            season_number=1,
            episode_number=1,
        )

    submit.assert_called_once()
    assert submit.call_args.args[0] == [
        RefreshMediaItem(
            title="Show",
            year="2026",
            type=MediaType.TV,
            season=1,
            episode=1,
            target_path=Path("/tv/Show/Season 1/S01E01.mkv"),
        )
    ]


def test_scrape_nfo_save_failure_skips_refresh(nfo_context, monkeypatch) -> None:
    """
    NFO 保存失败时不提交媒体服务器刷新请求。
    """
    chain = nfo_context.media_chain
    chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "nfo", ScrapingPolicy.MISSINGONLY
    )
    chain.storagechain.get_file_item.return_value = None
    chain._save_file.side_effect = OSError("write failed")
    nfo_context.mediainfo = MediaInfo(title="Avatar", year="2009")
    submit = MagicMock()
    monkeypatch.setattr(chain, "_submit_mediaserver_refresh", submit)

    with chain._nfo_refresh_batch():
        with pytest.raises(OSError):
            chain._scrape_nfo_generic(
                nfo_context.fileitem, nfo_context.meta, nfo_context.mediainfo, ScrapingTarget.MOVIE
            )

    submit.assert_not_called()


@pytest.mark.parametrize("season", [None, 0, 1])
def test_image_sources_reload_and_dispatch_once(path_context, monkeypatch, season) -> None:
    """
    从系统配置热加载来源后走真实模块分发，每个模块每次仅查询一次，主图与季图独立选择。
    """
    from app.modules.fanart import FanartModule
    from app.modules.themoviedb import TheMovieDbModule

    chain = path_context.media_chain
    media = MediaInfo(type=MediaType.TV, tmdb_id=42)
    prefix = {None: "", 0: "season-specials-", 1: "season01-"}[season]
    fanart = object.__new__(FanartModule)
    tmdb = object.__new__(TheMovieDbModule)
    poster = f"{prefix}poster.jpg"
    banner = f"{prefix}banner.jpg"
    fanart.metadata_img = MagicMock(return_value={poster: "fanart", banner: "banner"})
    tmdb.metadata_img = MagicMock(return_value={poster: "tmdb"})
    monkeypatch.setattr(chain.modulemanager, "get_running_modules", lambda method: [tmdb, fanart])
    assert chain.metadata_img(media, season) == {poster: "fanart", banner: "banner"}
    key = "tv_poster" if season is None else "season_poster"
    stored = {SystemConfigKey.ScrapingArtwork: {"sources": {key: "themoviedb"}}}
    if season is not None:
        stored[SystemConfigKey.ScrapingArtwork].update({
            "names": {"season_poster": ["cover"]}, "season_locations": {"season_poster": ["root"]},
        })
    monkeypatch.setattr("app.chain.scraping.get_configured_system_config", lambda: stored)
    chain.on_config_changed()
    if season is not None:
        directory = FileItem(path="/tv/Show/Season", type="dir", storage="local")
        root = FileItem(path="/tv/Show", type="dir", storage="local")
        assert chain._get_target_fileitems_and_paths(
            directory, ScrapingTarget.SEASON, ScrapingMetadata.POSTER, poster, root, names=["cover"],
        ) == [(root, Path(root.path) / poster)]
    assert chain.metadata_img(media, season) == {poster: "tmdb", banner: "banner"}
    assert fanart.metadata_img.call_count == tmdb.metadata_img.call_count == 2
    tmdb.metadata_img.return_value = {}
    assert chain.metadata_img(media, season) == {poster: "fanart", banner: "banner"}


def test_episode_still_does_not_inherit_season_poster_source(path_context, monkeypatch) -> None:
    """
    特别篇单集只获取剧照，季海报来源不影响单集，Fanart 无分集候选时继续分发。
    """
    from app.modules.fanart import FanartModule
    from app.modules.themoviedb import TheMovieDbModule

    chain = path_context.media_chain
    chain.artwork = ScrapingArtwork(sources={"tv_poster": "themoviedb", "season_poster": "themoviedb"})
    media = MediaInfo(type=MediaType.TV, tmdb_id=42, scrape_source="themoviedb")
    fanart = object.__new__(FanartModule)
    tmdb = object.__new__(TheMovieDbModule)
    tmdb.scraper = MagicMock()
    tmdb.scraper.get_metadata_img.return_value = {"episode-thumb.jpg": "still"}
    monkeypatch.setattr(chain.modulemanager, "get_running_modules", lambda method: [tmdb, fanart])

    assert chain.metadata_img(media, season=0, episode=1) == {"episode-thumb.jpg": "still"}
    tmdb.scraper.get_metadata_img.assert_called_once_with(mediainfo=media, season=0, episode=1)


@pytest.mark.parametrize("original", [False, True])
def test_tmdb_preference_uses_source_images_not_display_cache(path_context, monkeypatch, original) -> None:
    """
    真实分发复用匹配的 TMDB 详情，优先项从原来源取图，原语言图扩展名变化时仍只取一张。
    """
    from app.modules.fanart import FanartModule
    from app.modules.themoviedb import TheMovieDbModule
    from app.modules.themoviedb.scraper import TmdbScraper
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "TMDB_SCRAP_ORIGINAL_IMAGE", original)
    chain = path_context.media_chain
    chain.artwork = ScrapingArtwork(sources={"movie_poster": "themoviedb", "movie_logo": "themoviedb"})
    media = MediaInfo(type=MediaType.MOVIE, tmdb_id=42, scrape_source="themoviedb")
    media.tmdb_info = {
        "id": 42, "media_type": "movie", "poster_path": "/local.jpg",
        "images": {"logos": [{"file_path": "/local.svg", "iso_639_1": "zh"}]},
    }
    media.poster_path = "https://artwork.invalid/display.jpg"
    media.logo_path = "https://artwork.invalid/display.png"
    media.backdrop_path = "https://artwork.invalid/display-wide.jpg"
    fanart = object.__new__(FanartModule)
    fanart.metadata_img = lambda mediainfo, season, episode: {
        "poster.png": "fa-poster", "logo.png": "fa-logo", "banner.jpg": "fa-banner",
    }
    tmdb = object.__new__(TheMovieDbModule)
    tmdb.scraper = TmdbScraper()
    tmdb.scraper._meta_tmdb = MagicMock()
    original_client = MagicMock()
    original_client.get_info.return_value = {"poster_path": "/original.png"}
    monkeypatch.setattr(tmdb.scraper, "original_tmdb", lambda _media: original_client)
    monkeypatch.setattr(chain.modulemanager, "get_running_modules", lambda method: [tmdb, fanart])

    images = chain.metadata_img(media)
    poster = "poster.png" if original else "poster.jpg"
    assert set(images) == {poster, "logo.svg", "banner.jpg", "backdrop.jpg"}
    assert images[poster].endswith("/original.png" if original else "/local.jpg")
    assert images["logo.svg"].endswith("/local.svg")
    assert images["banner.jpg"] == "fa-banner"
    assert media.logo_path.endswith("/display.png") and media.poster_path.endswith("/display.jpg")
    assert not tmdb.scraper._meta_tmdb.mock_calls


@pytest.mark.parametrize("target,media_type", [("movie", MediaType.MOVIE), ("tv", MediaType.TV)])
def test_main_image_preferences_respect_source_without_extra_queries(path_context, monkeypatch, target, media_type) -> None:
    """
    真实分发按来源选择现有候选，筛选复用详情和单次 Fanart 查询，独立背景与季图保持原策略。
    """
    from app.modules.fanart import FanartModule
    from app.modules.themoviedb import TheMovieDbModule
    from app.modules.themoviedb.scraper import TmdbScraper
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "TMDB_SCRAP_ORIGINAL_IMAGE", False)
    monkeypatch.setattr(settings, "TMDB_LOCALE", "zh-CN")
    monkeypatch.setattr(settings, "FANART_ENABLE", True)
    monkeypatch.setattr(settings, "FANART_LANG", "zh,en")
    monkeypatch.setattr(settings, "SCRAP_4K_BACKGROUND", True)
    chain = path_context.media_chain
    media = MediaInfo(type=media_type, tmdb_id=42, scrape_source="themoviedb")
    media.poster_path = "https://artwork.invalid/display.jpg"
    media.backdrop_path = "https://artwork.invalid/display-wide.jpg"
    media.tmdb_info = {
        "id": 42, "media_type": target, "poster_path": "/default.jpg", "backdrop_path": "/wide.jpg",
        "images": {
            "posters": [
                {"file_path": "/en.jpg", "width": 2000, "height": 3000, "iso_639_1": "en", "vote_average": 9},
                {"file_path": "/zh.png", "width": 2000, "height": 3000, "iso_639_1": "zh"},
                {"file_path": "/small.jpg", "width": 1000, "height": 1500, "iso_639_1": "zh", "vote_average": 10},
            ],
            "backdrops": [{"file_path": "/large.jpg", "width": 3840, "height": 2160, "iso_639_1": None}],
        },
    }
    tmdb = object.__new__(TheMovieDbModule)
    tmdb.scraper = TmdbScraper()
    tmdb.scraper._meta_tmdb = MagicMock()
    fanart = object.__new__(FanartModule)
    wide = [
        {"url": "https://artwork.invalid/zh.jpg", "lang": "zh", "width": 3840, "height": 2160, "season": 1},
        {"url": "https://artwork.invalid/clean.jpg", "lang": "00", "width": "3840", "height": "2160", "season": 1},
    ]
    request = MagicMock(return_value={
        "movieposter": [{"url": "https://artwork.invalid/fa.jpg"}], "showbackground": wide,
        "show4kbackground": wide, "seasonposter": wide,
    })
    monkeypatch.setattr(fanart, "_FanartModule__request_fanart", request)
    monkeypatch.setattr(chain.modulemanager, "get_running_modules", lambda method: [tmdb, fanart])
    chain.artwork = ScrapingArtwork.model_validate({
        "sources": {f"{target}_poster": "themoviedb", f"{target}_backdrop": "fanart"},
        "preferences": {"poster_resolution": "high", "backdrop_resolution": "4k", "textless_backdrop": True},
    })
    images = chain.metadata_img(media)
    assert set(images) == {"poster.png", "fanart.jpg", "background.jpg", "season01-poster.jpg"}
    assert images["poster.png"].endswith("/zh.png")
    assert images["fanart.jpg"].endswith("/clean.jpg")
    assert images["background.jpg"].endswith("/zh.jpg")
    assert images["season01-poster.jpg"].endswith("/zh.jpg")
    assert media.poster_path.endswith("/display.jpg")
    assert not tmdb.scraper._meta_tmdb.mock_calls
    request.assert_called_once()


def test_plugin_image_source_keeps_its_own_result(path_context, monkeypatch) -> None:
    """
    自定义媒体来源仍由插件优先提供，不被内置图片偏好覆盖。
    """
    chain = path_context.media_chain
    chain.artwork = ScrapingArtwork(sources={"movie_poster": "themoviedb"})
    monkeypatch.setattr(MediaSource, "_value2member_map_", MediaSource._value2member_map_.copy())
    media = MediaInfo(type=MediaType.MOVIE, media_source=MediaSource("plugin_demo"), media_id="1")
    chain.run_module = MagicMock(return_value={"poster.jpg": "plugin"})
    assert chain.metadata_img(media) == {"poster.jpg": "plugin"}
    chain.run_module.assert_called_once_with("metadata_img", mediainfo=media, season=None, episode=None)


@pytest.mark.parametrize("aliases", [False, True])
def test_scrape_image_custom_names_and_backgrounds(image_context, aliases) -> None:
    """
    显式名称独立于别名开关，普通背景按目标去重，跳过优先于全局覆盖。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_image_alias=aliases, scrap_4k_background=True)
    chain.scraping_policies = ScrapingConfig({"movie_clearart": "skip"})
    chain.artwork = ScrapingArtwork(names={
        "movie_backdrop": ["backdrop"], "movie_logo": ["clearlogo"],
        "movie_thumb": ["landscape"], "movie_disc": ["cdart"],
    })
    chain.metadata_img.return_value = {
        "fanart.jpg": "fa", "backdrop.png": "tmdb", "background.jpg": "4k", "logo.png": "logo",
        "thumb.jpg": "thumb", "disc.png": "disc", "clearart.png": "art",
    }
    directory = FileItem(path="/movies/Test", type="dir", storage="local")
    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.MOVIE, overwrite=True)
    calls = chain._download_and_save_image.call_args_list
    assert [(call.kwargs["url"], call.kwargs["path"].name) for call in calls] == [
        ("fa", "backdrop.jpg"), ("4k", "background.jpg"), ("logo", "clearlogo.png"),
        ("thumb", "landscape.jpg"), ("disc", "cdart.png"),
    ]
    copies = [path.name for call in calls for _, path in call.kwargs.get("reuse_targets", [])]
    assert copies == []


@pytest.mark.parametrize("aliases", [False, True])
def test_explicit_names_follow_video_and_fill_each_missing_stem(image_context, aliases) -> None:
    """
    显式名称按视频主体展开并逐个补缺，兼容别名开关不影响同一地址的下载计划。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_image_alias=aliases, scrap_4k_background=True)
    chain.scraping_policies = ScrapingConfig({"movie_banner": "skip"})
    chain.artwork = ScrapingArtwork(names={
        "movie_poster": ["poster", "video", "video-poster", "folder"],
        "movie_backdrop": ["backdrop", "fanart", "video-fanart"], "movie_thumb": ["source"],
        "movie_logo": ["video-clearlogo"], "movie_clearart": ["video-clearart"],
        "movie_disc": ["cdart", "video-disc"], "movie_banner": ["video-banner"],
    })
    chain.metadata_img.return_value = {
        "poster.jpg": "poster", "fanart.jpg": "wide", "backdrop.png": "other", "movie4kbackground.jpg": "4k",
        "thumb.jpg": "thumb", "logo.png": "logo", "clearart.png": "art", "disc.png": "disc", "banner.jpg": "banner",
    }
    parent = FileItem(path="/movies/Test", type="dir", storage="local")
    movie = FileItem(path="/movies/Test/Film.2025.mkv", type="file", storage="local")
    chain.storagechain.get_file_item.return_value = None
    chain.storagechain.list_files.return_value = [
        FileItem(type="file", name=name) for name in ("POSTER.png", "fanart.JPEG", "LANDSCAPE.jpg", "background.jpg")
    ]
    chain._scrape_images_generic(movie, MediaInfo(), ScrapingTarget.MOVIE, parent_fileitem=parent)
    calls = chain._download_and_save_image.call_args_list
    assert [call.kwargs["url"] for call in calls] == ["poster", "wide", "thumb", "logo", "art", "disc"]
    assert [[call.kwargs["path"].name, *[path.name for _, path in call.kwargs.get("reuse_targets", [])]]
            for call in calls] == [
        ["Film.2025.jpg", "Film.2025-poster.jpg", "folder.jpg"], ["backdrop.jpg", "Film.2025-fanart.jpg"],
        ["thumb.jpg"], ["Film.2025-clearlogo.png"], ["Film.2025-clearart.png"], ["cdart.png", "Film.2025-disc.png"],
    ]
    chain.storagechain.list_files.assert_called_once_with(parent, recursion=False)


@pytest.mark.parametrize("bluray", [False, True])
def test_movie_directory_video_names_reuse_listing(image_context, bluray) -> None:
    """
    非递归初始化目录也为各视频版本写入同名图，蓝光原盘使用完整目录名。
    """
    chain = image_context.media_chain
    chain.scraping_policies = ScrapingConfig({"movie_nfo": "skip"})
    chain.artwork = ScrapingArtwork(names={"movie_poster": ["cover", "video-poster"]})
    chain.metadata_img.return_value = {"poster.jpg": "poster"}
    directory = FileItem(path="/movies/Title.2025", type="dir", storage="local")
    chain.storagechain.list_files.return_value = [
        FileItem(type="file", path=f"/movies/Title.2025/{name}") for name in ("Cut.A.mkv", "Cut.B.MP4", "Film.nfo")
    ]
    chain.storagechain.contains_bluray_subdirectories.return_value = bluray
    chain.storagechain.get_file_item.return_value = FileItem(type="file")
    chain._handle_movie_directory(directory, MetaInfo("Film"), MediaInfo(), True, True, False)
    stems = ["Title.2025"] if bluray else ["Cut.A", "Cut.B"]
    chain._download_and_save_image.assert_called_once_with(
        fileitem=directory, path=Path("/movies/Title.2025/cover.jpg"), url="poster",
        reuse_targets=[(directory, Path(f"/movies/Title.2025/{stem}-poster.jpg")) for stem in stems],
    )
    chain.storagechain.list_files.assert_called_once_with(fileitem=directory)


@pytest.mark.parametrize("target,slot,filename,expected", [
    (ScrapingTarget.TV, "tv_poster", "poster.jpg", ["folder", "cover"]),
    (ScrapingTarget.SEASON, "season_poster", "season-specials-poster.jpg", ["folder", "cover"]),
    (ScrapingTarget.EPISODE, "episode_thumb", "episode-thumb.jpg", ["video", "video-thumb"]),
])
def test_tv_explicit_names_keep_original_directories(image_context, target, slot, filename, expected) -> None:
    """
    整剧、季和单集分别展开目标，特别篇根目录副本始终只写原来的季前缀名。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_season_image_to_root=True)
    chain.scraping_policies = ScrapingConfig({})
    chain.artwork = ScrapingArtwork(names={slot: expected})
    chain.metadata_img.return_value = {filename: "image"}
    chain.storagechain.get_file_item.return_value = None
    root = FileItem(path="/tv/Show", type="dir", storage="local")
    season = FileItem(path="/tv/Show/Specials", type="dir", storage="local")
    episode = FileItem(path="/tv/Show/Specials/Show.S00E01.mkv", type="file", storage="local")
    media, parent, paths = {
        ScrapingTarget.TV: (root, None, ["folder.jpg", "cover.jpg"]),
        ScrapingTarget.SEASON: (season, root, [filename, "Specials/folder.jpg", "Specials/cover.jpg"]),
        ScrapingTarget.EPISODE: (episode, season, ["Specials/Show.S00E01.jpg", "Specials/Show.S00E01-thumb.jpg"]),
    }[target]
    chain._scrape_images_generic(media, MediaInfo(), target, parent_fileitem=parent)
    chain._download_and_save_image.assert_called_once()
    call = chain._download_and_save_image.call_args.kwargs
    targets = [(call["fileitem"], call["path"]), *call["reuse_targets"]]
    assert [path for _, path in targets] == [Path(root.path) / name for name in paths]
    assert all(Path(item.path) == path.parent for item, path in targets)


def test_season_thumbnail_names_preserve_source_write_policy(image_context) -> None:
    """
    缩略图名称同时应用于两个目录，写入由原始图片类型控制，特别篇前缀一致。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_image_alias=False, scrap_season_image_to_root=True)
    chain.scraping_policies = ScrapingConfig({"season_thumb": "overwrite", "season_landscape": "skip"})
    chain.artwork = ScrapingArtwork(names={"season_thumb": ["landscape"]})
    chain.metadata_img.return_value = {"season-specials-thumb.jpg": "image"}
    directory = FileItem(path="/tv/Show/Specials", type="dir", storage="local")
    root = FileItem(path="/tv/Show", type="dir", storage="local")
    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.SEASON, parent_fileitem=root, season_number=0)
    chain._download_and_save_image.assert_called_once_with(
        fileitem=root, path=Path("/tv/Show/season-specials-landscape.jpg"), url="image",
        reuse_targets=[(directory, Path("/tv/Show/Specials/landscape.jpg"))],
    )


@pytest.mark.parametrize("write_root", [True, False])
@pytest.mark.parametrize("locations", [["season"], ["root"], ["season", "root"]])
@pytest.mark.parametrize("season_number,prefix", [(1, "season01-"), (0, "season-specials-")])
@pytest.mark.parametrize("kind,names", [
    ("poster", ["folder", "cover"]), ("banner", ["banner"]),
    ("thumb", ["thumb", "landscape"]), ("backdrop", ["backdrop", "fanart"]),
])
def test_season_locations_and_names_override_global_default(
        image_context, write_root, locations, season_number, prefix, kind, names,
) -> None:
    """
    四类季图的位置逐项覆盖全局开关，两目录展开所选名称，海报根目录固定 poster。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_season_image_to_root=write_root)
    key = f"season_{kind}"
    chain.artwork = ScrapingArtwork(names={key: names}, season_locations={key: locations})
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.return_value = None
    directory = FileItem(path="/tv/Show/Season", type="dir", storage="local")
    root = FileItem(path="/tv/Show", type="dir", storage="local")
    chain.metadata_img.return_value = {f"{prefix}{kind}.png": "image"}

    chain._scrape_images_generic(
        directory, MediaInfo(), ScrapingTarget.SEASON, parent_fileitem=root, season_number=season_number,
    )

    root_names = ["poster"] if kind == "poster" else names
    expected = [(root, Path(root.path) / f"{prefix}{name}.png") for name in root_names] if "root" in locations else []
    if "season" in locations:
        expected.extend((directory, Path(directory.path) / f"{name}.png") for name in names)
    chain._download_and_save_image.assert_called_once()
    call = chain._download_and_save_image.call_args.kwargs
    assert [(call["fileitem"], call["path"]), *call.get("reuse_targets", [])] == expected
    assert {call.kwargs["path"].parent for call in chain.storagechain.get_file_item.call_args_list} == {
        path.parent for _, path in expected
    }


@pytest.mark.parametrize("season_number,prefix", [(0, "season-specials-"), (12, "season12-")])
def test_season_root_uses_context_for_unprefixed_provider_image(path_context, season_number, prefix) -> None:
    """
    插件返回无前缀季图时使用当前季号，根目录查询失败时保留已选择的季目录目标。
    """
    chain = path_context.media_chain
    directory = FileItem(path="/tv/Show/Season", type="dir", storage="local")
    root = FileItem(path="/tv/Show", type="dir", storage="local")
    chain.artwork = ScrapingArtwork(season_locations={"season_backdrop": ["root"]})
    chain.storagechain.get_parent_item.return_value = root
    assert chain._get_target_fileitems_and_paths(
        directory, ScrapingTarget.SEASON, ScrapingMetadata.BACKDROP, "fanart.jpg",
        names=["backdrop", "fanart"], season_number=season_number,
    ) == [(root, Path(root.path) / f"{prefix}{name}.jpg") for name in ["backdrop", "fanart"]]
    chain.storagechain.get_parent_item.return_value = None
    assert chain._get_target_fileitems_and_paths(
        directory, ScrapingTarget.SEASON, ScrapingMetadata.BACKDROP, "fanart.jpg", season_number=season_number,
    ) == []
    chain.artwork = ScrapingArtwork(season_locations={"season_backdrop": ["season", "root"]})
    assert chain._get_target_fileitems_and_paths(
        directory, ScrapingTarget.SEASON, ScrapingMetadata.BACKDROP, "fanart.jpg", season_number=season_number,
    ) == [(directory, Path(directory.path) / "backdrop.jpg")]


@pytest.mark.parametrize("aliases", [True, False])
@pytest.mark.parametrize("root_exists,season_exists", [(False, False), (True, False), (False, True), (True, True)])
def test_season_explicit_names_fill_each_directory_and_stem(
        image_context, aliases, root_exists, season_exists,
) -> None:
    """
    仅补缺逐目录逐名称匹配已有图片，忽略扩展名和大小写，一处存在不遮蔽另一处。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_image_alias=aliases)
    chain.artwork = ScrapingArtwork(
        names={"season_thumb": ["thumb", "landscape"]}, season_locations={"season_thumb": ["season", "root"]},
    )
    chain.scraping_policies = ScrapingConfig({})
    chain.metadata_img.return_value = {"season01-landscape.jpg": "image"}
    root = FileItem(path="/tv/Show", type="dir", storage="local")
    directory = FileItem(path="/tv/Show/Season", type="dir", storage="local")
    chain.storagechain.get_file_item.return_value = None
    existing = {root.path: ["SEASON01-THUMB.PNG"] if root_exists else [],
                directory.path: ["LANDSCAPE.JPEG"] if season_exists else []}
    chain.storagechain.list_files.side_effect = lambda item, recursion: [
        FileItem(type="file", name=name) for name in existing[item.path]
    ]

    chain._scrape_images_generic(
        directory, MediaInfo(), ScrapingTarget.SEASON, parent_fileitem=root, season_number=1,
    )

    expected = []
    if not root_exists:
        expected.append(Path(root.path) / "season01-thumb.jpg")
    expected.append(Path(root.path) / "season01-landscape.jpg")
    expected.append(Path(directory.path) / "thumb.jpg")
    if not season_exists:
        expected.append(Path(directory.path) / "landscape.jpg")
    chain._download_and_save_image.assert_called_once()
    call = chain._download_and_save_image.call_args.kwargs
    assert [call["path"], *[path for _, path in call.get("reuse_targets", [])]] == expected
    assert chain.storagechain.list_files.call_count == 2


def test_scrape_images_mapping(image_context) -> None:
    """
    图片类型映射及背景图别名均生成对应下载目标。
    """
    fileitem = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    mediainfo = MediaInfo()
    image_context.media_chain.metadata_img.return_value = {
        "poster.jpg": "http://poster",
        "fanart.jpg": "http://fanart",
        "logo.png": "http://logo",
    }
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "poster", ScrapingPolicy.OVERWRITE
    )
    image_context.media_chain.storagechain.get_file_item.return_value = None

    image_context.media_chain._scrape_images_generic(fileitem, mediainfo, ScrapingTarget.MOVIE)

    # 图片类型映射触发下载，别名目标复用同一个下载调用。
    calls = image_context.media_chain._download_and_save_image.call_args_list
    urls = [call.kwargs["url"] for call in calls]
    paths = [call.kwargs["path"] for call in calls]
    assert "http://poster" in urls
    assert "http://fanart" in urls
    assert "http://logo" in urls
    # fanart.jpg 同时生成 backdrop.jpg 别名。
    assert Path("/movies/Avatar/fanart.jpg") in paths
    fanart_call = next(call for call in calls if call.kwargs["url"] == "http://fanart")
    assert fanart_call.kwargs["reuse_targets"] == [
        (fileitem, Path("/movies/Avatar/backdrop.jpg"))
    ]


def test_scrape_images_season_filter(image_context) -> None:
    """
    只下载指定季的海报，并兼容剧集根目录和季目录。
    """
    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    mediainfo = MediaInfo()
    image_context.media_chain.metadata_img.return_value = {
        "season01-poster.jpg": "http://season01",
        "season02-poster.jpg": "http://season02",
    }
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "season", "poster", ScrapingPolicy.OVERWRITE
    )
    image_context.media_chain.storagechain.get_file_item.return_value = None

    image_context.media_chain._scrape_images_generic(fileitem, mediainfo, ScrapingTarget.SEASON, season_number=1)

    calls = image_context.media_chain._download_and_save_image.call_args_list
    assert len(calls) == 1
    assert calls[0].kwargs["url"] == "http://season01"
    assert calls[0].kwargs["path"] == Path("/tv/Show/season01-poster.jpg")
    assert calls[0].kwargs["reuse_targets"] == [
        (fileitem, Path("/tv/Show/Season 1/poster.jpg"))
    ]


@pytest.mark.parametrize("write_root", [True, False])
@pytest.mark.parametrize("root_exists,season_exists", [(False, False), (True, False), (False, True), (True, True)])
def test_season_image_missing_only_checks_each_target(image_context, write_root, root_exists, season_exists) -> None:
    """
    仅缺失策略逐个补全启用的保存位置，关闭根目录写入时不再查询或下载根目录图片。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_season_image_to_root=write_root)
    season = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    parent = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    root_path = Path("/tv/Show/season01-poster.jpg")
    season_path = Path("/tv/Show/Season 1/poster.jpg")
    existing = {root_path: root_exists, season_path: season_exists}
    chain.metadata_img.return_value = {"season01-poster.jpg": "http://season01"}
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.side_effect = lambda *, storage, path: (
        FileItem(path=str(path), name=path.name, storage=storage, type="file") if existing[path] else None
    )

    chain._scrape_images_generic(
        season, MediaInfo(), ScrapingTarget.SEASON, parent_fileitem=parent, season_number=1
    )

    selected = [root_path, season_path] if write_root else [season_path]
    assert [call.kwargs["path"] for call in chain.storagechain.get_file_item.call_args_list] == selected
    actual_targets = []
    for call in chain._download_and_save_image.call_args_list:
        actual_targets.append(call.kwargs["path"])
        actual_targets.extend(path for _, path in call.kwargs.get("reuse_targets", []))
    assert actual_targets == [path for path in selected if not existing[path]]


@pytest.mark.parametrize("season_number,filename", [(1, "season01-thumb.jpg"), (0, "season-specials-thumb.jpg")])
@pytest.mark.parametrize("policy", [ScrapingPolicy.SKIP, ScrapingPolicy.OVERWRITE])
def test_season_image_root_disabled_preserves_policy_and_aliases(image_context, season_number, filename, policy) -> None:
    """
    关闭根目录后仍遵循跳过和覆盖策略，特别篇与普通季均只在季目录扩展图片别名。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_season_image_to_root=False)
    season = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    chain.metadata_img.return_value = {filename: "http://thumb"}
    chain.scraping_policies = ScrapingConfig({"season_thumb": policy})
    chain.storagechain.get_file_item.return_value = FileItem(path="/tv/Show/Season 1/thumb.jpg", type="file")

    chain._scrape_images_generic(season, MediaInfo(), ScrapingTarget.SEASON, season_number=season_number)

    paths = []
    for call in chain._download_and_save_image.call_args_list:
        paths.append(call.kwargs["path"])
        paths.extend(path for _, path in call.kwargs.get("reuse_targets", []))
    assert paths == ([] if policy == ScrapingPolicy.SKIP else [
        Path("/tv/Show/Season 1/thumb.jpg"),
        Path("/tv/Show/Season 1/landscape.jpg"),
    ])


def test_scrape_movie_file_images_when_initialized_directly(image_context) -> None:
    """
    直接初始化刮削电影文件时，应生成同级 poster/backdrop 及别名。
    """
    fileitem = FileItem(path="/movies/Avatar/Avatar.mkv", name="Avatar.mkv", type="file", storage="local")
    parent_item = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    mediainfo = MediaInfo()
    image_context.media_chain.metadata_img.return_value = {
        "poster.jpg": "http://poster",
        "backdrop.jpg": "http://backdrop",
    }
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "poster", ScrapingPolicy.OVERWRITE
    )
    image_context.media_chain.storagechain.get_file_item.return_value = None

    image_context.media_chain._scrape_images_generic(
        fileitem,
        mediainfo,
        ScrapingTarget.MOVIE,
        parent_fileitem=parent_item,
    )

    paths = [call.kwargs["path"] for call in image_context.media_chain._download_and_save_image.call_args_list]
    # 海报不生成别名，背景图生成 fanart 别名。
    assert Path("/movies/Avatar/poster.jpg") in paths
    assert Path("/movies/Avatar/backdrop.jpg") in paths
    backdrop_call = next(
        call
        for call in image_context.media_chain._download_and_save_image.call_args_list
        if call.kwargs["path"] == Path("/movies/Avatar/backdrop.jpg")
    )
    assert backdrop_call.kwargs["reuse_targets"] == [
        (parent_item, Path("/movies/Avatar/fanart.jpg"))
    ]


def test_scrape_episode_thumb_image_path(image_context) -> None:
    """
    单集缩略图按集名称写入指定父目录。
    """
    fileitem = FileItem(path="/tv/Show/Season 1/S01E01.mp4", name="S01E01.mp4", type="file", storage="local")
    parent_item = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    mediainfo = MediaInfo()
    image_context.media_chain.metadata_img.return_value = {"thumb.jpg": "http://episode-thumb"}
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "episode", "thumb", ScrapingPolicy.OVERWRITE
    )
    image_context.media_chain.storagechain.get_file_item.return_value = None

    image_context.media_chain._scrape_images_generic(
        fileitem, mediainfo, ScrapingTarget.EPISODE, parent_fileitem=parent_item, season_number=1, episode_number=1
    )

    image_context.media_chain.metadata_img.assert_called_once_with(mediainfo=mediainfo, season=1, episode=1)
    image_context.media_chain._download_and_save_image.assert_called_once_with(
        fileitem=parent_item, path=Path("/tv/Show/Season 1/S01E01.jpg"), url="http://episode-thumb"
    )


def test_scrape_episode_thumb_image_path_via_parent_lookup(image_context) -> None:
    """
    未传父目录时通过存储接口查找单集缩略图保存位置。
    """
    fileitem = FileItem(path="/tv/Show/Season 1/S01E01.mp4", name="S01E01.mp4", type="file", storage="local")
    parent_item = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    mediainfo = MediaInfo()
    image_context.media_chain.metadata_img.return_value = {"thumb.jpg": "http://episode-thumb"}
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "episode", "thumb", ScrapingPolicy.OVERWRITE
    )
    image_context.media_chain.storagechain.get_parent_item.return_value = parent_item
    image_context.media_chain.storagechain.get_file_item.return_value = None

    image_context.media_chain._scrape_images_generic(
        fileitem, mediainfo, ScrapingTarget.EPISODE, season_number=1, episode_number=1
    )

    image_context.media_chain.storagechain.get_parent_item.assert_called_once_with(fileitem)
    image_context.media_chain._download_and_save_image.assert_called_once_with(
        fileitem=parent_item, path=Path("/tv/Show/Season 1/S01E01.jpg"), url="http://episode-thumb"
    )


def test_expand_with_aliases_backdrop(image_context) -> None:
    """
    背景图同时生成 fanart 图片别名。
    """
    parent_item = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    targets = [(parent_item, Path("/movies/Avatar/backdrop.jpg"))]
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "movie", "backdrop", ScrapingPolicy.OVERWRITE
    )

    expanded = image_context.media_chain._expand_with_aliases(targets, ScrapingTarget.MOVIE)
    paths = [t[1] for t in expanded]
    assert Path("/movies/Avatar/backdrop.jpg") in paths
    assert Path("/movies/Avatar/fanart.jpg") in paths


def test_expand_with_aliases_thumb(image_context) -> None:
    """
    缩略图同时生成 landscape 图片别名。
    """
    parent_item = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    targets = [(parent_item, Path("/tv/Show/thumb.jpg"))]
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "tv", "thumb", ScrapingPolicy.OVERWRITE
    )

    expanded = image_context.media_chain._expand_with_aliases(targets, ScrapingTarget.TV)
    paths = [t[1] for t in expanded]
    assert Path("/tv/Show/thumb.jpg") in paths
    assert Path("/tv/Show/landscape.jpg") in paths


def test_expand_with_aliases_skips_season_prefix(image_context) -> None:
    """
    带季编号前缀的图片不生成别名。
    """
    parent_item = FileItem(path="/tv/Show", name="Show", type="dir", storage="local")
    targets = [(parent_item, Path("/tv/Show/season01-thumb.jpg"))]
    image_context.media_chain.scraping_policies.option.return_value = ScrapingOption(
        "season", "thumb", ScrapingPolicy.OVERWRITE
    )

    expanded = image_context.media_chain._expand_with_aliases(targets, ScrapingTarget.SEASON)
    assert len(expanded) == 1


def test_expand_with_aliases_respects_skip_policy(image_context) -> None:
    """
    别名对应的元数据策略为跳过时，不新增别名目标。
    """
    parent_item = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    targets = [(parent_item, Path("/movies/Avatar/backdrop.jpg"))]
    # 下方策略替身将背景图设为跳过，以验证不生成 fanart 别名。

    def option_side_effect(item_type, metadata_type):
        """
        模拟背景图跳过策略，验证别名同样受策略约束。
        """
        if metadata_type == ScrapingMetadata.BACKDROP:
            return ScrapingOption("movie", "backdrop", ScrapingPolicy.SKIP)
        return ScrapingOption("movie", "backdrop", ScrapingPolicy.OVERWRITE)

    image_context.media_chain.scraping_policies.option.side_effect = option_side_effect

    expanded = image_context.media_chain._expand_with_aliases(targets, ScrapingTarget.MOVIE)
    # fanart 映射为背景图类型，跳过策略阻止生成别名。
    assert len(expanded) == 1


@pytest.mark.parametrize("stem", ["backdrop", "fanart", "thumb", "landscape"])
def test_image_alias_switch_preserves_only_source_target(image_context, stem) -> None:
    """
    关闭别名后保留本体文件，避免跳过背景图或缩略图本身。
    """
    chain = image_context.media_chain
    chain.runtime_config = replace(chain.runtime_config, scrap_image_alias=False)
    directory = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    targets = [(directory, Path(f"/movies/Avatar/{stem}.jpg"))]

    assert chain._expand_with_aliases(targets, ScrapingTarget.MOVIE) == targets


@pytest.mark.parametrize("image_name,metadata_type", [
    ("poster.jpg", ScrapingMetadata.POSTER),
    ("clearlogo.PNG", ScrapingMetadata.LOGO),
    ("show4kbackground.jpeg", ScrapingMetadata.BACKDROP),
    ("season01-poster.jpg", ScrapingMetadata.POSTER),
    ("season-specials-thumb.jpg", ScrapingMetadata.THUMB),
    ("unregistered-poster.jpg", None),
    ("background-copy.jpg", None),
    ("logo.backup.png", None),
])
def test_image_type_matching_is_exact(image_context, image_name, metadata_type) -> None:
    """
    只识别精确类型及已登记的季前缀，未知名称不能因包含关键字而写入媒体目录。
    """
    actual_type, _ = image_context.media_chain._get_image_metadata_type(image_name, ScrapingTarget.MOVIE)
    assert actual_type is metadata_type


@pytest.mark.parametrize("image_name", ["episode-thumb.jpg", "S01E01.jpg", "S01E01-thumb.jpg"])
def test_episode_thumbnail_special_names_are_preserved(image_context, image_name) -> None:
    """
    精确类型匹配保留来源的 episode-thumb 和单集媒体同名缩略图约定。
    """
    fileitem = FileItem(path="/tv/Show/S01E01.mkv", name="S01E01.mkv", type="file", storage="local")
    actual_type, _ = image_context.media_chain._get_image_metadata_type(
        image_name, ScrapingTarget.EPISODE, fileitem
    )
    assert actual_type is ScrapingMetadata.THUMB


@pytest.mark.parametrize("existing_name", ["poster.JPG", "poster.jpeg", "POSTER.PNG", "poster.webp"])
def test_missing_only_recognizes_other_extensions_and_case(image_context, existing_name) -> None:
    """
    已有同类型图片时仅缺失策略不因后缀、大小写或远程 URL 变化重复下载。
    """
    chain = image_context.media_chain
    directory = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    chain.metadata_img.return_value = {"poster.JPEG": "http://poster"}
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.return_value = None
    chain.storagechain.list_files.return_value = [
        FileItem(path=f"/movies/Avatar/{existing_name}", name=existing_name, type="file", storage="local")
    ]

    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.MOVIE)

    chain._download_and_save_image.assert_not_called()
    chain.storagechain.list_files.assert_called_once_with(directory, recursion=False)


@pytest.mark.parametrize("metadata_name,existing_name", [
    ("backdrop", "fanart.PNG"),
    ("thumb", "LANDSCAPE.jpeg"),
    ("logo", "clearlogo.PNG"),
    ("background", "backdrop.jpg"),
    ("backdrop", "show4kbackground.jpeg"),
])
def test_missing_only_recognizes_same_type_aliases(image_context, metadata_name, existing_name) -> None:
    """
    同一图片类型的其它合法名称也满足补缺条件，避免跨别名反复获取图片。
    """
    chain = image_context.media_chain
    directory = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    chain.metadata_img.return_value = {f"{metadata_name}.jpg": "http://artwork"}
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.return_value = None
    chain.storagechain.list_files.return_value = [
        FileItem(path=f"/movies/Avatar/{existing_name}", name=existing_name, type="file", storage="local")
    ]

    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.MOVIE)

    chain._download_and_save_image.assert_not_called()


def test_unrelated_file_suffix_does_not_satisfy_missing_image(image_context) -> None:
    """
    同名文本和目录不应被错误视作已经刮削的图片。
    """
    chain = image_context.media_chain
    directory = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    chain.metadata_img.return_value = {"poster.jpeg": "http://poster"}
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.return_value = FileItem(name="poster.jpg", type="dir", storage="local")
    chain.storagechain.list_files.return_value = [
        FileItem(name="poster.txt", type="file", storage="local"),
        FileItem(name="poster.png", type="dir", storage="local"),
    ]

    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.MOVIE)

    chain._download_and_save_image.assert_called_once_with(
        fileitem=directory, path=Path("/movies/Avatar/poster.jpg"), url="http://poster"
    )


def test_same_url_targets_share_one_download_plan(image_context) -> None:
    """
    不同来源名称中的相同 URL 也只下载一次，并合并重复别名目标。
    """
    chain = image_context.media_chain
    directory = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    chain.metadata_img.return_value = {"backdrop.jpeg": "http://shared", "fanart.JPG": "http://shared"}
    chain.scraping_policies = ScrapingConfig({})
    chain.storagechain.get_file_item.return_value = None
    chain.storagechain.list_files.return_value = []

    chain._scrape_images_generic(directory, MediaInfo(), ScrapingTarget.MOVIE)

    chain._download_and_save_image.assert_called_once_with(
        fileitem=directory,
        path=Path("/movies/Avatar/backdrop.jpg"),
        url="http://shared",
        reuse_targets=[(directory, Path("/movies/Avatar/fanart.jpg"))],
    )


def test_season_backdrop_path(image_context) -> None:
    """
    季背景图保存到季目录。
    """
    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    target_item, target_path = image_context.media_chain._get_target_fileitem_and_path(
        current_fileitem=fileitem,
        item_type=ScrapingTarget.SEASON,
        metadata_type=ScrapingMetadata.BACKDROP,
        filename_hint="season01-backdrop.jpg",
    )
    assert target_item == fileitem
    assert target_path == Path("/tv/Show/Season 1/backdrop.jpg")


@pytest.mark.parametrize("hardlink", [True, False])
@pytest.mark.parametrize("image_format,expected_suffix", [("JPEG", ".jpg"), ("PNG", ".png"), ("WEBP", ".png")])
@patch("app.chain.scraping._scraping_http_snapshot")
def test_download_and_save_image_reuses_one_download(
        mock_http, image_context, tmp_path, hardlink, image_format, expected_suffix,
) -> None:
    """
    别名仅请求一次远端，支持时共享 inode，不支持时从同一下载副本上传并清理临时文件。
    """
    chain = image_context.media_chain
    chain._download_and_save_image = image_context.original_download
    fileitem = FileItem(path=str(tmp_path), name=tmp_path.name, type="dir", storage="local")
    content_buffer = BytesIO()
    Image.new("RGB", (2, 2), color="blue").save(content_buffer, format=image_format)
    content = content_buffer.getvalue()
    stream = mock_http.return_value.stream.return_value.__enter__.return_value
    stream.status_code = 200
    stream.iter_content.return_value = [content[:20], b"", content[20:]]
    uploaded_paths = []

    def upload(*, fileitem, path, new_name):
        """
        模拟会消费本地源文件的存储上传，并保留真实目标文件用于内容检查。
        """
        uploaded_paths.append(path)
        destination = Path(fileitem.path) / new_name
        destination.write_bytes(path.read_bytes())
        path.unlink()
        return FileItem(path=str(destination), name=new_name, type="file", storage="local")

    def link(source_item, target_path):
        """
        使用临时目录中的真实硬链接，或模拟跨设备失败。
        """
        if not hardlink:
            raise OSError("cross-device link")
        target_path.hardlink_to(source_item.path)
        return True

    chain.storagechain.upload_file.side_effect = upload
    chain.storagechain.link_file.side_effect = link
    chain._download_and_save_image(
        fileitem,
        tmp_path / "backdrop.jpg",
        "https://artwork.invalid/image.jpeg",
        [(fileitem, tmp_path / "fanart.jpg")],
    )

    mock_http.return_value.stream.assert_called_once()
    first = tmp_path / f"backdrop{expected_suffix}"
    alias = tmp_path / f"fanart{expected_suffix}"
    assert first.read_bytes() == alias.read_bytes()
    if image_format != "WEBP":
        assert first.read_bytes() == content
    with Image.open(first) as image:
        assert image.format == ("JPEG" if expected_suffix == ".jpg" else "PNG")
    assert (first.stat().st_ino == alias.stat().st_ino) is hardlink
    assert chain.storagechain.upload_file.call_count == (1 if hardlink else 2)
    assert all(not path.exists() for path in uploaded_paths)


@patch("app.chain.scraping._scraping_http_snapshot")
def test_download_and_save_image_preserves_svg_suffix_and_bytes(
        mock_http, image_context, tmp_path,
) -> None:
    """
    SVG logo 下载后使用实际格式后缀落盘，并保留矢量原始字节。
    """
    chain = image_context.media_chain
    chain._download_and_save_image = image_context.original_download
    fileitem = FileItem(path=str(tmp_path), name=tmp_path.name, type="dir", storage="local")
    content = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>'
    stream = mock_http.return_value.stream.return_value.__enter__.return_value
    stream.status_code = 200
    stream.iter_content.return_value = [content]

    def upload(*, fileitem, path, new_name):
        """
        将上传临时文件写到测试目标，并模拟存储适配器消费临时文件。
        """
        destination = Path(fileitem.path) / new_name
        destination.write_bytes(path.read_bytes())
        path.unlink()
        return FileItem(path=str(destination), name=new_name, type="file", storage="local")

    chain.storagechain.upload_file.side_effect = upload
    chain._download_and_save_image(
        fileitem,
        tmp_path / "logo.jpg",
        "https://artwork.invalid/logo.svg",
    )

    saved_logo = tmp_path / "logo.svg"
    assert saved_logo.read_bytes() == content
    chain.storagechain.upload_file.assert_called_once()


@patch("app.chain.scraping._scraping_http_snapshot")
def test_image_download_failure_cleans_temp_files(mock_http, image_context, tmp_path) -> None:
    """
    错误响应内容不会上传，下载临时文件在格式验证失败后仍会清理。
    """
    chain = image_context.media_chain
    chain._download_and_save_image = image_context.original_download
    cleanup = MagicMock(wraps=chain._cleanup_temp_file)
    chain._cleanup_temp_file = cleanup
    stream = mock_http.return_value.stream.return_value.__enter__.return_value
    stream.status_code = 200
    stream.iter_content.return_value = [b"not an image"]
    fileitem = FileItem(path=str(tmp_path), name=tmp_path.name, type="dir", storage="local")

    chain._download_and_save_image(fileitem, tmp_path / "poster.jpg", "https://artwork.invalid/error")

    chain.storagechain.upload_file.assert_not_called()
    cleaned_paths = [call.args[0] for call in cleanup.call_args_list if call.args[0]]
    assert cleaned_paths
    assert all(not path.exists() for path in cleaned_paths)


def test_image_reuse_never_links_across_storages(image_context) -> None:
    """
    不同存储中的相同路径不能作为硬链接目标，必须由上传边界接收本地副本。
    """
    source = FileItem(path="/movies/backdrop.jpg", name="backdrop.jpg", type="file", storage="local")
    target = FileItem(path="/movies", name="movies", type="dir", storage="smb")

    assert not image_context.media_chain._reuse_image_file(source, target, Path("/movies/fanart.jpg"))
    image_context.media_chain.storagechain.link_file.assert_not_called()


@patch("app.chain.scraping.NamedTemporaryFile")
@patch("app.chain.scraping.Path.chmod")
def test_save_file_uses_python310_compatible_tempfile(mock_chmod, mock_temp_file, image_context) -> None:
    """
    保存刮削文件时不应使用 Python 3.12 才支持的 delete_on_close 参数。
    """
    image_context.media_chain = ScrapingChain()
    image_context.media_chain.storagechain = MagicMock()
    image_context.media_chain._cleanup_temp_file = MagicMock()

    fileitem = FileItem(path="/movies/Avatar", name="Avatar", type="dir", storage="local")
    target_path = Path("/movies/Avatar/movie.nfo")

    tmp_mock = MagicMock()
    tmp_mock.name = "/tmp/mockfile"
    mock_temp_file.return_value.__enter__.return_value = tmp_mock
    image_context.media_chain.storagechain.upload_file.return_value = fileitem

    image_context.media_chain._save_file(fileitem, target_path, "<nfo></nfo>")

    mock_temp_file.assert_called_once_with(delete=False, suffix=".nfo")
    tmp_mock.write.assert_called_once_with(b"<nfo></nfo>")
    mock_chmod.assert_called()
    image_context.media_chain.storagechain.upload_file.assert_called_once()
    image_context.media_chain._cleanup_temp_file.assert_called_once_with(Path("/tmp/mockfile"))


def test_initialize_tv_directory_specials(tv_context) -> None:
    # 显式指定特别篇目录名称，避免依赖环境配置。
    """
    将配置的特别篇目录名识别为第零季并初始化元数据与图片。
    """
    tv_context.media_chain.runtime_config = replace(
        tv_context.media_chain.runtime_config,
        season_zero_names=("Specials", "SPs"),
    )

    fileitem = FileItem(path="/tv/Show/Specials", name="Specials", type="dir", storage="local")
    meta = MetaInfo("Show")
    mediainfo = MediaInfo(type=MediaType.TV)
    filepath = Path(fileitem.path)

    tv_context.media_chain._initialize_tv_directory_metadata(
        fileitem=fileitem,
        filepath=filepath,
        meta=meta,
        mediainfo=mediainfo,
        parent=None,
        overwrite=False,
    )

    tv_context.media_chain._scrape_nfo_generic.assert_called_once_with(
        current_fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.SEASON,
        overwrite=False,
        season_number=0,
    )
    tv_context.media_chain._scrape_images_generic.assert_called_once_with(
        current_fileitem=fileitem,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.SEASON,
        parent_fileitem=None,
        overwrite=False,
        season_number=0,
    )


def test_initialize_tv_directory_season(tv_context) -> None:
    """
    将普通季目录名识别为对应季编号。
    """
    tv_context.media_chain.runtime_config = replace(
        tv_context.media_chain.runtime_config,
        season_zero_names=("Specials", "SPs"),
    )

    fileitem = FileItem(path="/tv/Show/Season 1", name="Season 1", type="dir", storage="local")
    meta = MetaInfo("Show")
    mediainfo = MediaInfo(type=MediaType.TV)
    filepath = Path(fileitem.path)

    tv_context.media_chain._initialize_tv_directory_metadata(
        fileitem=fileitem,
        filepath=filepath,
        meta=meta,
        mediainfo=mediainfo,
        parent=None,
        overwrite=False,
    )

    tv_context.media_chain._scrape_nfo_generic.assert_called_once_with(
        current_fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.SEASON,
        overwrite=False,
        season_number=1,
    )


@pytest.mark.parametrize(
    ("season_name", "season_number"),
    [("Season 5 (2026)", 5), ("S05 (2026)", 5), ("Season 12 (2024)", 12)],
)
def test_initialize_tv_directory_season_with_year(tv_context, season_name, season_number) -> None:
    """
    季目录名带年份时仍识别为对应季，不误判为剧集根目录。
    """
    tv_context.media_chain.runtime_config = replace(
        tv_context.media_chain.runtime_config,
        season_zero_names=("Specials", "SPs"),
    )

    fileitem = FileItem(path=f"/tv/Show/{season_name}", name=season_name, type="dir", storage="local")
    meta = MetaInfo("Show")
    mediainfo = MediaInfo(type=MediaType.TV)
    filepath = Path(fileitem.path)

    tv_context.media_chain._initialize_tv_directory_metadata(
        fileitem=fileitem,
        filepath=filepath,
        meta=meta,
        mediainfo=mediainfo,
        parent=None,
        overwrite=False,
    )

    tv_context.media_chain._scrape_nfo_generic.assert_called_once_with(
        current_fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.SEASON,
        overwrite=False,
        season_number=season_number,
    )
    tv_context.media_chain._scrape_images_generic.assert_called_once_with(
        current_fileitem=fileitem,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.SEASON,
        parent_fileitem=None,
        overwrite=False,
        season_number=season_number,
    )


def test_initialize_tv_directory_root_with_year(tv_context) -> None:
    """
    剧集根目录名带年份时仍按剧集根目录刮削，不误判为季目录。
    """
    tv_context.media_chain.runtime_config = replace(
        tv_context.media_chain.runtime_config,
        season_zero_names=("Specials", "SPs"),
    )

    fileitem = FileItem(
        path="/tv/克拉克森的农场 (2021)",
        name="克拉克森的农场 (2021)",
        type="dir",
        storage="local",
    )
    meta = MetaInfo("克拉克森的农场 (2021)")
    mediainfo = MediaInfo(type=MediaType.TV)
    filepath = Path(fileitem.path)

    tv_context.media_chain._initialize_tv_directory_metadata(
        fileitem=fileitem,
        filepath=filepath,
        meta=meta,
        mediainfo=mediainfo,
        parent=None,
        overwrite=False,
    )

    tv_context.media_chain._scrape_nfo_generic.assert_called_once_with(
        current_fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.TV,
        overwrite=False,
    )
    tv_context.media_chain._scrape_images_generic.assert_called_once_with(
        current_fileitem=fileitem,
        mediainfo=mediainfo,
        item_type=ScrapingTarget.TV,
        overwrite=False,
    )


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_file(mock_scrape_metadata, event_context) -> None:
    """
    文件刮削事件携带父目录和覆盖开关调用刮削入口。
    """
    fileitem = FileItem(path="/movies/movie.mkv", name="movie.mkv", type="file", storage="local")
    parent_item = FileItem(path="/movies", name="movies", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem
    event_context.media_chain.storagechain.get_parent_item.return_value = parent_item

    mediainfo = MediaInfo()
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={"fileitem": fileitem, "mediainfo": mediainfo, "overwrite": True},
    )

    event_context.media_chain.scrape_metadata_event(event)

    mock_scrape_metadata.assert_called_once_with(
        fileitem=fileitem, mediainfo=mediainfo, init_folder=True, parent=parent_item, overwrite=True
    )


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_dir_bluray(mock_scrape_metadata, event_context) -> None:
    """
    蓝光目录事件以原盘为整体刮削，不递归内部文件。
    """
    fileitem = FileItem(path="/movies/bluray_movie", name="bluray_movie", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem
    event_context.media_chain.storagechain.is_bluray_folder.return_value = True

    mediainfo = MediaInfo()
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={
            "fileitem": fileitem,
            "file_list": ["/movies/bluray_movie/BDMV/index.bdmv"],
            "mediainfo": mediainfo,
            "overwrite": False,
        },
    )

    event_context.media_chain.scrape_metadata_event(event)

    mock_scrape_metadata.assert_called_once_with(
        fileitem=fileitem, mediainfo=mediainfo, init_folder=True, recursive=False, overwrite=False
    )


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_dir_with_filelist(mock_scrape_metadata, event_context) -> None:
    """
    限定文件列表的事件依次覆盖剧集根目录、季目录和单集。
    """
    fileitem = FileItem(path="/tv/show", name="show", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem
    event_context.media_chain.storagechain.is_bluray_folder.return_value = False

    def side_effect_get_file_item(storage, path):
        """
        用路径构造文件替身，按扩展名区分目录与媒体文件。
        """
        path_str = str(path)
        return FileItem(
            path=path_str, name=Path(path_str).name, type="dir" if "." not in path_str else "file", storage="local"
        )

    event_context.media_chain.storagechain.get_file_item.side_effect = side_effect_get_file_item

    mediainfo = MediaInfo()
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={
            "fileitem": fileitem,
            "file_list": ["/tv/show/Season 1/S01E01.mp4"],
            "mediainfo": mediainfo,
            "overwrite": True,
        },
    )

    event_context.media_chain.scrape_metadata_event(event)

    calls = mock_scrape_metadata.call_args_list
    assert len(calls) == 3

    paths = [call.kwargs["fileitem"].path for call in calls]
    assert "/tv/show" in paths
    assert "/tv/show/Season 1" in paths
    assert "/tv/show/Season 1/S01E01.mp4" in paths


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_dir_full(mock_scrape_metadata, event_context) -> None:
    """
    完整目录事件保留已有识别信息并启用目录初始化。
    """
    fileitem = FileItem(path="/movies/movie", name="movie", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem

    mediainfo = MediaInfo()
    meta = MetaInfo("movie")
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={"fileitem": fileitem, "meta": meta, "mediainfo": mediainfo, "overwrite": True},
    )

    event_context.media_chain.scrape_metadata_event(event)

    mock_scrape_metadata.assert_called_once_with(
        fileitem=fileitem, meta=meta, mediainfo=mediainfo, init_folder=True, overwrite=True
    )


@patch("app.chain.scraping.ScrapingChain._handle_movie_scraping")
@patch("app.chain.media.MediaChain.recognize_by_meta")
def test_scrape_metadata_movie(mock_recognize, mock_handle_movie, event_context) -> None:
    """
    已有电影媒体信息时直接分发电影刮削，不重复识别。
    """
    fileitem = FileItem(path="/movies/movie.mkv", name="movie.mkv", type="file", storage="local")
    meta = MetaInfo("Movie")
    mediainfo = MediaInfo(type=MediaType.MOVIE)

    event_context.media_chain.scrape_metadata(
        fileitem=fileitem, meta=meta, mediainfo=mediainfo, init_folder=True, overwrite=False, recursive=True
    )

    mock_recognize.assert_not_called()
    mock_handle_movie.assert_called_once_with(
        fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        init_folder=True,
        parent=None,
        overwrite=False,
        recursive=True,
    )


@patch("app.chain.scraping.ScrapingChain._handle_tv_scraping")
@patch("app.chain.media.MediaChain.recognize_by_meta")
def test_scrape_metadata_tv(mock_recognize, mock_handle_tv, event_context) -> None:
    """
    电视剧媒体信息分发到剧集刮削处理器。
    """
    fileitem = FileItem(path="/tv/show", name="show", type="dir", storage="local")
    meta = MetaInfo("Show")
    mediainfo = MediaInfo(type=MediaType.TV)

    event_context.media_chain.scrape_metadata(
        fileitem=fileitem, meta=meta, mediainfo=mediainfo, init_folder=True, overwrite=False, recursive=True
    )

    mock_handle_tv.assert_called_once_with(
        fileitem=fileitem,
        meta=meta,
        mediainfo=mediainfo,
        init_folder=True,
        parent=None,
        overwrite=False,
        recursive=True,
    )


@pytest.mark.parametrize("episode", [0, 1, None])
def test_tv_file_scraping_preserves_zero_episode(monkeypatch, tv_context, episode) -> None:
    """
    文件刮削入口允许第零集参与识别和 NFO、图片生成，仅缺失集号时跳过。
    """
    episode_text = "" if episode is None else f".S01E{episode:02d}"
    fileitem = FileItem(
        path=f"/tv/Test.Show{episode_text}.mkv",
        name=f"Test.Show{episode_text}.mkv",
        type="file",
        storage="local",
    )
    mediainfo = MediaInfo(type=MediaType.TV, media_source=MediaSource.TMDB, media_id="12345", tmdb_id=12345)
    recognize = MagicMock(return_value=MediaInfo(type=MediaType.TV, tmdb_id=12345))
    monkeypatch.setattr("app.chain.scraping.MediaChain", lambda: SimpleNamespace(recognize_media=recognize))

    tv_context.media_chain.scrape_metadata(fileitem=fileitem, mediainfo=mediainfo)

    if episode is None:
        recognize.assert_not_called()
        tv_context.media_chain._scrape_nfo_generic.assert_not_called()
        tv_context.media_chain._scrape_images_generic.assert_not_called()
        return
    recognize.assert_called_once()
    assert recognize.call_args.kwargs["meta"].begin_episode == episode
    tv_context.media_chain._scrape_nfo_generic.assert_called_once()
    assert tv_context.media_chain._scrape_nfo_generic.call_args.kwargs["episode_number"] == episode
    tv_context.media_chain._scrape_images_generic.assert_called_once()
    assert tv_context.media_chain._scrape_images_generic.call_args.kwargs["episode_number"] == episode


@patch("app.chain.scraping.ScrapingChain._handle_movie_scraping")
@patch("app.chain.media.MediaChain.recognize_by_meta")
def test_scrape_metadata_recognize_fallback(mock_recognize, mock_handle_movie, event_context) -> None:
    """
    缺少媒体信息时先识别文件，再传递识别结果。
    """
    fileitem = FileItem(path="/movies/movie.mkv", name="movie.mkv", type="file", storage="local")
    mediainfo = MediaInfo(type=MediaType.MOVIE)
    mock_recognize.return_value = mediainfo

    event_context.media_chain.scrape_metadata(fileitem=fileitem, init_folder=True, overwrite=False, recursive=True)

    mock_recognize.assert_called_once()
    mock_handle_movie.assert_called_once()
    args, kwargs = mock_handle_movie.call_args
    assert kwargs["mediainfo"] == mediainfo
    assert kwargs["meta"].name == "Movie"


@patch("app.chain.scraping.ScrapingChain._handle_movie_scraping")
@patch("app.chain.scraping.ScrapingChain._handle_tv_scraping")
def test_scrape_metadata_invalid_extension(mock_handle_tv, mock_handle_movie, event_context) -> None:
    """
    非媒体扩展名不进入电影或剧集刮削。
    """
    fileitem = FileItem(path="/movies/movie.txt", name="movie.txt", type="file", storage="local")

    event_context.media_chain.scrape_metadata(fileitem=fileitem)

    mock_handle_movie.assert_not_called()
    mock_handle_tv.assert_not_called()


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_dir_with_multiple_files(mock_scrape_metadata, event_context) -> None:
    """
    多文件目录事件刮削根目录及每个指定媒体文件。
    """
    fileitem = FileItem(path="/movies/collection", name="collection", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem
    event_context.media_chain.storagechain.is_bluray_folder.return_value = False

    def side_effect_get_file_item(storage, path):
        """
        用路径构造文件替身，按扩展名区分目录与媒体文件。
        """
        path_str = str(path)
        return FileItem(
            path=path_str, name=Path(path_str).name, type="dir" if "." not in path_str else "file", storage="local"
        )

    event_context.media_chain.storagechain.get_file_item.side_effect = side_effect_get_file_item

    mediainfo = MediaInfo()
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={
            "fileitem": fileitem,
            "file_list": [
                "/movies/collection/movie1.mp4",
                "/movies/collection/movie2.mkv",
                "/movies/collection/movie3.avi",
            ],
            "mediainfo": mediainfo,
            "overwrite": True,
        },
    )

    event_context.media_chain.scrape_metadata_event(event)

    calls = mock_scrape_metadata.call_args_list
    # 先刮削目录，再处理每个指定媒体文件。
    assert len(calls) == 4

    paths = [call.kwargs["fileitem"].path for call in calls]
    assert "/movies/collection" in paths
    assert "/movies/collection/movie1.mp4" in paths
    assert "/movies/collection/movie2.mkv" in paths
    assert "/movies/collection/movie3.avi" in paths


@patch("app.chain.scraping.ScrapingChain.scrape_metadata")
def test_scrape_metadata_event_dir_with_tv_multi_seasons_episodes(mock_scrape_metadata, event_context) -> None:
    """
    多季事件只各处理一次根目录、季目录与单集文件。
    """
    fileitem = FileItem(path="/tv/MultiSeasonShow", name="MultiSeasonShow", type="dir", storage="local")

    event_context.media_chain.storagechain.get_item.return_value = fileitem
    event_context.media_chain.storagechain.is_bluray_folder.return_value = False

    def side_effect_get_file_item(storage, path):
        """
        用路径构造文件替身，按扩展名区分目录与媒体文件。
        """
        path_str = str(path)
        return FileItem(
            path=path_str, name=Path(path_str).name, type="dir" if "." not in path_str else "file", storage="local"
        )

    event_context.media_chain.storagechain.get_file_item.side_effect = side_effect_get_file_item

    mediainfo = MediaInfo()
    event = Event(
        event_type=EventType.MetadataScrape,
        event_data={
            "fileitem": fileitem,
            "file_list": [
                "/tv/MultiSeasonShow/Season 1/S01E01.mp4",
                "/tv/MultiSeasonShow/Season 1/S01E02.mp4",
                "/tv/MultiSeasonShow/Season 2/S02E01.mkv",
                "/tv/MultiSeasonShow/Season 2/S02E02.mkv",
                "/tv/MultiSeasonShow/Specials/S00E01.mp4",
            ],
            "mediainfo": mediainfo,
            "overwrite": False,
        },
    )

    event_context.media_chain.scrape_metadata_event(event)

    calls = mock_scrape_metadata.call_args_list
    # 共处理一个根目录、三个季目录和五个单集文件。
    assert len(calls) == 9

    paths = [call.kwargs["fileitem"].path for call in calls]
    assert "/tv/MultiSeasonShow" in paths
    assert "/tv/MultiSeasonShow/Season 1" in paths
    assert "/tv/MultiSeasonShow/Season 2" in paths
    assert "/tv/MultiSeasonShow/Specials" in paths
    assert "/tv/MultiSeasonShow/Season 1/S01E01.mp4" in paths
    assert "/tv/MultiSeasonShow/Season 1/S01E02.mp4" in paths
    assert "/tv/MultiSeasonShow/Season 2/S02E01.mkv" in paths
    assert "/tv/MultiSeasonShow/Season 2/S02E02.mkv" in paths
    assert "/tv/MultiSeasonShow/Specials/S00E01.mp4" in paths


@patch("app.chain.media.MediaChain.recognize_by_meta")
def test_scrape_metadata_recognize_fail(mock_recognize, event_context) -> None:
    """
    媒体识别失败时记录警告并停止刮削。
    """
    fileitem = FileItem(path="/movies/movie.mkv", name="movie.mkv", type="file", storage="local")
    mock_recognize.return_value = None

    with patch("app.chain.scraping.logger.warn") as mock_logger:
        event_context.media_chain.scrape_metadata(fileitem=fileitem)
        mock_logger.assert_called_with(f"{Path(fileitem.path)} 无法识别文件媒体信息！")


def test_large_webp_file_alpha_and_invalid_candidate(tmp_path):
    """
    大图像素与透明度保持一致，损坏输入不能覆盖源或遗留转换中的文件。
    """
    from PIL import Image

    from app.adapters.system.artwork import convert_webp
    from app.chain.scraping import ScrapingChain

    path = tmp_path / "source.webp"
    with Image.new("RGBA", (1100, 1000), (100, 25, 200, 80)) as image:
        image.save(path, "WEBP", lossless=True)
    raw = path.read_bytes()
    assert ScrapingChain._normalize_artwork_file(path, convert_webp) == ".png"
    with Image.open(path) as image:
        assert image.size == (1100, 1000) and image.getpixel((0, 0)) == (100, 25, 200, 80)
    path.write_bytes(raw[:len(raw) // 2])
    with pytest.raises(ValueError):
        ScrapingChain._normalize_artwork_file(path, convert_webp)
    assert path.read_bytes() == raw[:len(raw) // 2] and list(tmp_path.iterdir()) == [path]


def test_animated_webp_uses_original_decoder(tmp_path):
    """
    动画交给原有多帧解码器，探测后保留文件读取位置。
    """
    from io import BytesIO

    from PIL import Image

    from app.adapters.system.artwork import convert_webp

    path = tmp_path / "animated.webp"
    with Image.new("RGB", (1024, 1024), "red") as first, Image.new("RGB", first.size, "blue") as second:
        first.save(path, "WEBP", save_all=True, append_images=[second], duration=100)
    with path.open("rb") as source:
        assert convert_webp(source, BytesIO()) is False
        assert source.tell() == 0
