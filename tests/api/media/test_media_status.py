"""
批量卡片状态的顺序、权限、轻量投影及查询窗口边界。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_active_user_async
from app.api.dependencies.history import get_mediaserver_query_service
from app.api.dependencies.subscription import get_subscription_query_service
from app.api.endpoints import media
from app.application.mediaserver import MediaServerQueryService
from app.db.models.mediaserver import MediaServerItem
from app.db.oper.mediaserver import MediaServerOper
from app.db.session import async_session_scope
from app.schemas.mapping import MediaMapping, MediaMappingQuery
from app.schemas.media import MediaStatusQuery
from app.schemas.subscribe import Subscribe
from app.schemas.types import MediaSource, MediaType


@pytest.fixture
def mapping_port(monkeypatch):
    """
    隔离已有关系查询，不执行名称匹配、媒体详情请求或共享写入。
    """
    port = SimpleNamespace(async_query=AsyncMock(return_value=None))
    monkeypatch.setattr(media, "get_media_mapping_port", lambda: port)
    return port


@pytest.fixture
def services(mapping_port):
    """
    构造相互隔离的本地媒体库与订阅查询替身，避免访问数据库和外部服务。
    """
    return (
        SimpleNamespace(find_item=AsyncMock(return_value=SimpleNamespace(item_id="local-item", server="Emby-客厅"))),
        SimpleNamespace(
            list_by_media_identity=AsyncMock(return_value=[]),
            list_by_video_metadata=AsyncMock(return_value=[]),
            list_by_projected_identity=AsyncMock(return_value=[]),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_batch_status_keeps_owner_modes_identity_and_input_order(services, admin):
    """
    同媒体不同季只返回可见订阅模式，完整洗版不退化为普通洗版，且结果顺序对应输入。
    """
    library, subscriptions = services
    subscriptions.list_by_media_identity.return_value = [
        Subscribe(id=1, username="alice", type="电视剧", season=1, best_version=0),
        Subscribe(id=2, username="alice", type="电视剧", season=2, best_version=1, best_version_full=1),
        Subscribe(id=3, username="bob", type="电视剧", season=3, best_version=1),
        Subscribe(id=4, username=None, type="电视剧", season=4),
    ]
    items = [
        MediaStatusQuery(media_source="themoviedb", media_id="874", title="批量剧集", mtype="电视剧", season=season)
        for season in [3, 1]
    ]
    result = await media.media_status(items, library, subscriptions, SimpleNamespace(name="alice", is_superuser=admin))
    assert [item.subscribed for item in result] == [admin, True]
    expected = {1: "normal", 2: "best_version_full"}
    if admin:
        expected.update({3: "best_version", 4: "normal"})
    assert result[0].seasons == expected
    assert result[0].item_id == "local-item"
    assert result[0].server == "Emby-客厅"
    assert set(result[0].model_dump()) == {"item_id", "server", "subscribed", "seasons"}
    assert [call.kwargs["season"] for call in library.find_item.await_args_list] == [3, 1]
    assert subscriptions.list_by_media_identity.await_args.args[1] == "874"


@pytest.mark.asyncio
async def test_batch_status_preserves_video_metadata_fallback_and_music_entity(services, mapping_port):
    """
    影视保留跨来源标题年份回退，音乐只按实体身份查询且不调用影视媒体库。
    """
    library, subscriptions = services
    subscriptions.list_by_video_metadata.return_value = [Subscribe(id=7, username="alice", type="电影")]
    actor = SimpleNamespace(name="alice", is_superuser=False)
    movie, music = await media.media_status([
        MediaStatusQuery(media_source="douban", media_id="movie-874", title="电影", year="2026", mtype="电影"),
        MediaStatusQuery(media_source="musicbrainz", media_id="album-874", mtype="音乐", music_type="album"),
    ], library, subscriptions, actor)
    assert movie.subscribed is True
    assert music.subscribed is False and music.item_id is None
    assert movie.server == "Emby-客厅"
    assert music.server is None
    library.find_item.assert_awaited_once()
    subscriptions.list_by_video_metadata.assert_awaited_once()
    assert subscriptions.list_by_video_metadata.await_args.kwargs["year"] == "2026"
    assert subscriptions.list_by_media_identity.await_args.args[1:] == ("album-874", "album")
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_status_uses_known_anime_mapping_in_local_library(db, services, mapping_port):
    """
    三张续季卡片通过已有关系命中真实本地缓存，来源标题和年份不同也不影响入库勾。
    """
    _, subscriptions = services
    db.add(*[
        MediaServerItem(
            server="Emby-动画", library="anime", item_id=f"local-{tmdb_id}", item_type="电视剧",
            title=title, year="2022", media_source=MediaSource.TMDB, media_id=tmdb_id,
            seasoninfo={"2": [1]},
        )
        for tmdb_id, title in [("134667", "转生成为魔剑了"), ("230050", "归还者的魔法要特别")]
    ])
    subscriptions.list_by_projected_identity.return_value = [
        Subscribe(id=8, username="alice", type="电视剧", season=2),
    ]
    cards = [
        (MediaSource.AniList, "159042", "轉生就是劍 第二季", 134667),
        (MediaSource.Bangumi, "471844", "归还者的魔法要特别 第二季", 230050),
        (MediaSource.AniList, "172192", "重生者的魔法一定要特別 第二季", 230050),
    ]
    mapping_port.async_query.side_effect = [
        MediaMapping(media_source=source, media_id=media_id, type="tv", season=2,
                     tmdb_id=tmdb_id, tmdb_type="tv", tmdb_season=2)
        for source, media_id, _, tmdb_id in cards
    ]
    items = [
        MediaStatusQuery(media_source=source, media_id=media_id, title=title, year="2026", mtype="电视剧", season=2)
        for source, media_id, title, _ in cards
    ]
    items.append(MediaStatusQuery(media_source=MediaSource.TMDB, media_id="134667", mtype="电视剧", season=2))
    async with async_session_scope() as session:
        result = await media.media_status(
            items, MediaServerQueryService(MediaServerOper(session)), subscriptions,
            SimpleNamespace(name="alice", is_superuser=False),
        )
    assert [item.item_id for item in result] == ["local-134667", "local-230050", "local-230050", "local-134667"]
    assert all(item.server == "Emby-动画" and item.subscribed for item in result)
    assert [call.args[0] for call in mapping_port.async_query.await_args_list] == [
        MediaMappingQuery(media_source=source, media_id=media_id, type="tv", season=2)
        for source, media_id, _, _ in cards
    ]
    subscriptions.list_by_video_metadata.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_type", "target_type", "source_season", "target_season", "expected_season"),
    [
        ("tv", "tv", 1, 2, 2),
        ("tv", "tv", 2, 0, 0),
        ("tv", "tv", 2, None, 2),
        ("tv", "tv", None, 2, 2),
        ("tv", "tv", None, None, None),
        ("movie", "movie", None, None, None),
        ("tv", "movie", 2, None, None),
    ],
)
async def test_batch_status_mapping_uses_target_type_and_season(
    services, mapping_port, source_type, target_type, source_season, target_season, expected_season,
):
    """
    映射优先使用目标类型和季号，保留第零季；目标季未知时保留请求季约束。
    """
    library, subscriptions = services
    library.find_item.side_effect = [None, SimpleNamespace(item_id="mapped-item", server="Emby-映射")]
    mapping_port.async_query.return_value = MediaMapping(
        media_source=MediaSource.Bangumi, media_id="471844", type=source_type, season=source_season,
        tmdb_id=230050, tmdb_type=target_type, tmdb_season=target_season,
    )
    result = await media.media_status([
        MediaStatusQuery(media_source=MediaSource.Bangumi, media_id="471844", title="来源名称", year="2026",
                         mtype=MediaType.TV if source_type == "tv" else MediaType.MOVIE, season=source_season),
    ], library, subscriptions, SimpleNamespace(name="alice", is_superuser=False))
    assert result[0].item_id == "mapped-item" and result[0].server == "Emby-映射"
    assert library.find_item.await_args.kwargs == {
        "media_source": MediaSource.TMDB, "media_id": "230050",
        "mtype": MediaType.TV.value if target_type == "tv" else MediaType.MOVIE.value,
        "season": expected_season,
    }
    assert mapping_port.async_query.await_args.args == (
        MediaMappingQuery(media_source=MediaSource.Bangumi, media_id="471844", type=source_type, season=source_season),
    )


@pytest.mark.asyncio
async def test_batch_status_does_not_borrow_another_tmdb_season(db, services, mapping_port):
    """
    第二季映射不能借用仅有第一季的本地条目，也不能借用同名但不同 TMDB 身份的第二季。
    """
    _, subscriptions = services
    db.add(*[
        MediaServerItem(
            server="Emby-动画", library="anime", item_id=f"season-{season}", item_type="电视剧",
            title="本地剧名", year="2022", media_source=MediaSource.TMDB, media_id=media_id,
            seasoninfo={str(season): [1]},
        )
        for media_id, season in [("230050", 1), ("999999", 2)]
    ])
    mapping_port.async_query.return_value = MediaMapping(
        media_source=MediaSource.AniList, media_id="172192", type="tv", season=2,
        tmdb_id=230050, tmdb_type="tv", tmdb_season=2,
    )
    async with async_session_scope() as session:
        result = await media.media_status([
            MediaStatusQuery(media_source=MediaSource.AniList, media_id="172192", title="来源剧名 第二季",
                             year="2026", mtype="电视剧"),
        ], MediaServerQueryService(MediaServerOper(session)), subscriptions, SimpleNamespace(name="alice", is_superuser=False))
    assert result[0].item_id is None and result[0].server is None
    assert mapping_port.async_query.await_args.args[0].season == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["unconfigured", "unknown", "long-id", "negative-season"])
async def test_batch_status_unavailable_mapping_preserves_other_status(services, mapping_port, monkeypatch, fallback):
    """
    未装配、未命中或关系查询不支持的身份仍返回原有订阅状态，不使整个批次失败。
    """
    library, subscriptions = services
    library.find_item.return_value = None
    subscriptions.list_by_media_identity.return_value = [Subscribe(id=9, username="alice", type="电视剧", season=2)]
    if fallback == "unconfigured":
        monkeypatch.setattr(media, "get_media_mapping_port", lambda: None)
    result = await media.media_status([
        MediaStatusQuery(media_source=MediaSource.AniList, media_id="1" * 257 if fallback == "long-id" else "172192",
                         mtype="电视剧", season=-1 if fallback == "negative-season" else 2),
    ], library, subscriptions, SimpleNamespace(name="alice", is_superuser=False))
    assert result[0].item_id is None and result[0].server is None
    assert result[0].subscribed is (fallback != "negative-season")
    library.find_item.assert_awaited_once()
    assert mapping_port.async_query.await_count == (1 if fallback == "unknown" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"media_source": "themoviedb", "media_id": "230050", "mtype": "电视剧"},
    {"media_source": "musicbrainz", "media_id": "album-874", "mtype": "音乐"},
    {"title": "无身份电影", "mtype": "电影"},
    {"media_source": "anilist", "media_id": "172192"},
])
async def test_batch_status_skips_mapping_without_cross_source_video_identity(services, mapping_port, payload):
    """
    TMDB、音乐、缺少身份或未指定影视类型的卡片不新增关系查询。
    """
    library, subscriptions = services
    library.find_item.return_value = None
    result = await media.media_status(
        [MediaStatusQuery(**payload)], library, subscriptions, SimpleNamespace(name="alice", is_superuser=False),
    )
    assert result[0].item_id is None
    mapping_port.async_query.assert_not_awaited()


def test_batch_status_http_bounds_and_identity_validation(services):
    """
    HTTP 层限制一次最多五十张卡片，拒绝半对媒体身份并返回标准数据 envelope。
    """
    library, subscriptions = services
    app = FastAPI()
    app.include_router(media.router, prefix="/media")
    app.dependency_overrides[get_mediaserver_query_service] = lambda: library
    app.dependency_overrides[get_subscription_query_service] = lambda: subscriptions
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(name="alice", is_superuser=False)
    with TestClient(app) as client:
        for payload in [[], [{}] * 51, [{"media_source": "themoviedb"}], [{"media_source": "themoviedb", "media_id": "0"}]]:
            assert client.post("/media/status", json=payload).status_code == 422
        response = client.post("/media/status", json=[{"title": "电影", "mtype": "电影"}])
    assert response.status_code == 200
    assert response.json()["data"] == [{
        "item_id": "local-item", "server": "Emby-客厅", "subscribed": False, "seasons": {},
    }]
