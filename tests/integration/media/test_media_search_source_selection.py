"""
验证媒体搜索的数据源下传、来源解析和旧格式兼容。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.web.security.access import verify_token
from app.api.dependencies.auth import get_auth_service
from app.api.endpoints import media as media_endpoints
from app.api.endpoints.media import search
from app.chain.base import ChainBase
from app.modules.douban import DoubanModule
from app.modules.themoviedb import TheMovieDbModule
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource, MediaType


def _allow_media_search_viewer(app: FastAPI) -> None:
    """
    注入具备发现权限的普通网页用户，真实经过搜索操作权限校验。
    """
    app.dependency_overrides[verify_token] = lambda: TokenPayload(sub=1)
    app.dependency_overrides[get_auth_service] = lambda: Mock(get_user_by_id=Mock(return_value=SimpleNamespace(
        is_active=True,
        is_superuser=False,
        authorization_id=None,
        permissions={"discovery": True},
    )))


@pytest.mark.parametrize(
    ("search_type", "method_name", "source"),
    [
        ("collection", "async_search_collections", MediaSource.TMDB),
        ("person", "async_search_persons", MediaSource.Douban),
        ("person", "async_search_persons", MediaSource.MusicBrainz),
    ],
)
def test_media_search_endpoint_forwards_source(
    search_type: str, method_name: str, source: MediaSource
) -> None:
    """
    媒体搜索接口应将合集和人物的数据源下传到处理链。
    """
    chain = Mock()
    search_method = AsyncMock(return_value=[])
    setattr(chain, method_name, search_method)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        result = asyncio.run(
            search(
                title="测试",
                type=search_type,
                media_source=source.value,
                _=Mock(),
            )
        )

    assert result == []
    search_method.assert_awaited_once_with(
        name="测试", media_source=(source,)
    )


def test_media_search_endpoint_forwards_multi_source() -> None:
    """
    媒体搜索接口应将逗号分隔来源解析为规范来源元组。
    """
    chain = Mock()
    chain.async_search = AsyncMock(return_value=(Mock(), []))

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        result = asyncio.run(
            search(
                title="测试",
                type="media",
                media_source="themoviedb,douban",
                _=Mock(),
            )
        )

    assert result == []
    chain.async_search.assert_awaited_once_with(
        title="测试",
        media_source=(MediaSource.TMDB, MediaSource.Douban),
    )


@pytest.mark.anyio
async def test_media_search_route_accepts_comma_separated_music_sources() -> None:
    """
    真实路由在旧逗号格式兼容边界后应把每项转换为 MediaSource。
    """
    chain = Mock()
    chain.async_search_music = AsyncMock(return_value=[])
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params={
                    "title": "周杰伦",
                    "type": "music",
                    "count": 30,
                    "music_type": "album",
                    "media_source": "musicbrainz,theaudiodb,doubanmusic",
                },
            )

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "", "data": []}
    chain.async_search_music.assert_awaited_once_with(
        query="周杰伦",
        limit=30,
        music_types=("album",),
        media_source=(
            MediaSource.MusicBrainz,
            MediaSource.TheAudioDB,
            MediaSource.DoubanMusic,
        ),
    )


@pytest.mark.anyio
async def test_media_search_route_limits_untyped_music_search_to_recordings_and_albums() -> None:
    """
    未指定音乐实体时，音乐搜索接口只应返回单曲和专辑候选。
    """
    chain = Mock()
    chain.async_search_music = AsyncMock(return_value=[])
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params={"title": "周杰伦", "type": "music", "count": 30, "media_source": "musicbrainz"},
            )

    assert response.status_code == 200
    chain.async_search_music.assert_awaited_once_with(
        query="周杰伦",
        limit=30,
        music_types=("recording", "album"),
        media_source=(MediaSource.MusicBrainz,),
    )


@pytest.mark.anyio
async def test_person_search_keeps_musicbrainz_in_the_person_branch() -> None:
    """
    演员/艺术家搜索选择 MusicBrainz 时不得被来源类型误分流到音乐列表。
    """
    chain = Mock()
    chain.async_search_persons = AsyncMock(return_value=[])
    chain.async_search_music = AsyncMock(return_value=[])
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params={"title": "周杰伦", "type": "person", "media_source": "musicbrainz"},
            )

    assert response.status_code == 200
    chain.async_search_persons.assert_awaited_once_with(
        name="周杰伦",
        media_source=(MediaSource.MusicBrainz,),
    )
    chain.async_search_music.assert_not_awaited()


@pytest.mark.anyio
async def test_media_search_route_accepts_repeated_enum_sources() -> None:
    """
    新客户端可用重复查询参数传入多个媒体来源枚举。
    """
    chain = Mock()
    chain.async_search = AsyncMock(return_value=(Mock(), []))
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params=[
                    ("title", "测试"),
                    ("media_source", MediaSource.TMDB.value),
                    ("media_source", MediaSource.Douban.value),
                ],
            )

    assert response.status_code == 200
    chain.async_search.assert_awaited_once_with(
        title="测试",
        media_source=(MediaSource.TMDB, MediaSource.Douban),
    )


@pytest.mark.anyio
async def test_media_search_route_deduplicates_repeated_sources() -> None:
    """
    重复来源参数应按首次出现顺序去重，避免同一模块重复搜索。
    """
    chain = Mock()
    chain.async_search = AsyncMock(return_value=(Mock(), []))
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params=[
                    ("title", "测试"),
                    ("media_source", MediaSource.Douban.value),
                    ("media_source", MediaSource.TMDB.value),
                    ("media_source", MediaSource.Douban.value),
                ],
            )

    assert response.status_code == 200
    chain.async_search.assert_awaited_once_with(
        title="测试",
        media_source=(MediaSource.Douban, MediaSource.TMDB),
    )


@pytest.mark.anyio
async def test_media_search_route_forwards_plugin_source() -> None:
    """
    真实搜索路由应把插件扩展来源传入完整模块调度。
    """
    chain = Mock()
    chain.async_search = AsyncMock(return_value=(Mock(), []))
    app = FastAPI()
    app.include_router(media_endpoints.router, prefix="/api/v1/media")
    _allow_media_search_viewer(app)

    with patch("app.api.endpoints.media.MediaChain", return_value=chain):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                "/api/v1/media/search",
                params={"title": "测试", "media_source": "plugin-source"},
            )

    assert response.status_code == 200
    chain.async_search.assert_awaited_once_with(
        title="测试",
        media_source=(MediaSource("plugin-source"),),
    )


@pytest.mark.parametrize(
    ("method_name", "module_method_name"),
    [
        ("async_search_persons", "async_search_persons"),
        ("async_search_collections", "async_search_collections"),
    ],
)
def test_chain_forwards_source_to_modules(
    method_name: str, module_method_name: str
) -> None:
    """
    处理链应将人物和合集的请求级数据源传递给媒体模块。
    """
    chain = Mock(spec=ChainBase)
    chain.async_run_module = AsyncMock(return_value=[])

    result = asyncio.run(
        getattr(ChainBase, method_name)(
            chain,
            name="测试",
            media_source=MediaSource.TMDB,
        )
    )

    assert result == []
    chain.async_run_module.assert_awaited_once_with(
        module_method_name,
        name="测试",
        media_source=MediaSource.TMDB,
    )


def test_tmdb_person_search_respects_explicit_source(monkeypatch) -> None:
    """
    TMDB人物搜索应拒绝其他来源，并允许显式选择覆盖系统默认来源。
    """
    monkeypatch.setattr("app.modules.themoviedb.settings.SEARCH_SOURCE", "douban")
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.async_search_persons = AsyncMock(return_value=[])

    skipped = asyncio.run(
        module.async_search_persons(name="测试", media_source=MediaSource.Douban)
    )
    result = asyncio.run(
        module.async_search_persons(name="测试", media_source=MediaSource.TMDB)
    )

    assert skipped is None
    assert result == []
    module.tmdb.async_search_persons.assert_awaited_once_with("测试")


def test_douban_person_search_respects_explicit_source(monkeypatch) -> None:
    """
    豆瓣人物搜索应拒绝其他来源，并允许显式选择覆盖系统默认来源。
    """
    monkeypatch.setattr(
        "app.modules.douban.settings.SEARCH_SOURCE", "themoviedb"
    )
    module = DoubanModule()
    module.doubanapi = Mock()
    module.doubanapi.async_person_search = AsyncMock(return_value={})

    skipped = asyncio.run(
        module.async_search_persons(name="测试", media_source=MediaSource.TMDB)
    )
    result = asyncio.run(
        module.async_search_persons(name="测试", media_source=MediaSource.Douban)
    )

    assert skipped is None
    assert result == []
    module.doubanapi.async_person_search.assert_awaited_once_with(keyword="测试")


def test_tmdb_collection_search_rejects_unsupported_source() -> None:
    """
    TMDB合集搜索不应处理非TMDB来源请求。
    """
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.async_search_collections = AsyncMock(return_value=[])

    result = asyncio.run(
        module.async_search_collections(name="测试", media_source=MediaSource.Douban)
    )

    assert result is None
    module.tmdb.async_search_collections.assert_not_awaited()


def test_tmdb_collection_search_supports_multi_source_request() -> None:
    """
    TMDB合集搜索应支持请求级多数据源枚举元组。
    """
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.async_search_collections = AsyncMock(return_value=[])

    result = asyncio.run(
        module.async_search_collections(
            name="测试",
            media_source=(MediaSource.TMDB, MediaSource.Douban),
        )
    )

    assert result == []
    module.tmdb.async_search_collections.assert_awaited_once_with("测试")


def test_tmdb_media_search_supports_multi_source_request(monkeypatch) -> None:
    """
    TMDB媒体搜索应支持请求级多数据源枚举元组。
    """
    monkeypatch.setattr("app.modules.themoviedb.settings.SEARCH_SOURCE", "douban")
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.search_multiis = Mock(return_value=[])
    meta = Mock()
    meta.name = "测试"
    meta.type = MediaType.UNKNOWN
    meta.year = None

    skipped = module.search_medias(meta=meta, media_source=MediaSource.Douban)
    result = module.search_medias(
        meta=meta,
        media_source=(MediaSource.TMDB, MediaSource.Douban),
    )

    assert skipped is None
    assert result == []
    module.tmdb.search_multiis.assert_called_once_with("测试")


def test_douban_media_search_supports_multi_source_request(monkeypatch) -> None:
    """
    豆瓣媒体搜索应支持请求级多数据源枚举元组。
    """
    monkeypatch.setattr("app.modules.douban.settings.SEARCH_SOURCE", "themoviedb")
    module = DoubanModule()
    module.doubanapi = Mock()
    module.doubanapi.async_search = AsyncMock(return_value={"items": []})
    meta = Mock()
    meta.name = "测试"

    result = asyncio.run(
        module.async_search_medias(
            meta=meta,
            media_source=(MediaSource.TMDB, MediaSource.Douban),
        )
    )

    assert result == []
    module.doubanapi.async_search.assert_awaited_once_with("测试")


def test_multi_source_request_keeps_missing_module_skipped(monkeypatch) -> None:
    """
    请求级多数据源未包含的模块应跳过，避免无关模块参与搜索。
    """
    monkeypatch.setattr("app.modules.douban.settings.SEARCH_SOURCE", "themoviedb")
    module = DoubanModule()
    module.doubanapi = Mock()
    module.doubanapi.async_search = AsyncMock(return_value={"items": []})
    meta = Mock()
    meta.name = "测试"

    skipped = asyncio.run(
        module.async_search_medias(meta=meta, media_source=MediaSource.TMDB)
    )

    assert skipped is None
    module.doubanapi.async_search.assert_not_awaited()
