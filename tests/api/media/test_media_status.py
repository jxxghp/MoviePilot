"""
批量卡片状态的顺序、权限、轻量投影及查询窗口边界。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.api.dependencies.auth import get_current_active_user_async
from app.api.dependencies.history import get_media_status_service
from app.api.endpoints import media
from app.application.subscription.cards import LibraryCandidate, MediaStatusService
from app.db.adapters.subscription import SessionSubscriptionRepository
from app.db.models.mediaserver import MediaServerItem
from app.db.models.subscribe import Subscribe
from app.db.oper.mediaserver import MediaServerOper
from app.db.session import async_session_scope
from app.schemas.mapping import MediaMapping
from app.schemas.media import MediaStatusQuery
from app.schemas.types import MediaSource, MediaType


@pytest.fixture(autouse=True)
def mapping_port(monkeypatch):
    """
    隔离已有关系查询，不执行名称匹配、媒体详情请求或共享写入。
    """
    port = SimpleNamespace(cached_mappings=Mock(return_value=()), async_query=AsyncMock(return_value=None))
    monkeypatch.setattr(media, "get_media_mapping_port", lambda: port)
    return port


async def _read(items, actor=None):
    """
    以真实的请求级会话执行卡片查询，默认使用不带稳定账号身份的旧主体。
    """
    async with async_session_scope() as session:
        service = MediaStatusService(MediaServerOper(session), SessionSubscriptionRepository(session))
        return await media.media_status(items, service, actor or SimpleNamespace(name="alice", is_superuser=False, permissions={"library": True}))


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_batch_status_keeps_owner_modes_identity_and_input_order(db, admin):
    """
    同媒体不同季只返回可见订阅模式，完整洗版不退化为普通洗版，且结果顺序对应输入。
    """
    identity = {"media_source": "themoviedb", "media_id": "874"}
    db.add(
        MediaServerItem(**identity, server="Emby-客厅", item_id="local-item", item_type="电视剧",
                        seasoninfo={"1": [1], "3": [1]}),
        *[Subscribe(**identity, name="批量剧集", type="电视剧", username=user, season=season,
                    best_version=int(season in (2, 3)), best_version_full=int(season == 2))
          for season, user in enumerate(["alice", "alice", "bob", None], 1)],
    )
    items = [MediaStatusQuery(**identity, title="批量剧集", mtype="电视剧", season=season) for season in [3, 1]]
    result = await _read(items, SimpleNamespace(name="alice", is_superuser=admin, permissions={"library": True}))
    assert [item.subscribed for item in result] == [admin, True]
    expected = {1: "normal", 2: "best_version_full"}
    if admin:
        expected.update({3: "best_version", 4: "normal"})
    assert result[0].seasons == expected
    assert result[0].item_id == "local-item"
    assert result[0].server == "Emby-客厅"
    assert set(result[0].model_dump()) == {"item_id", "server", "subscribed", "seasons"}

    # 同一部作品的订阅仍可见，撤销媒体库权限不能再返回服务器或可播放条目标识。
    restricted = await _read(items, SimpleNamespace(name="alice", is_superuser=False, permissions={"subscribe": True}))
    assert restricted[1].subscribed
    assert all(row.item_id is None and row.server is None for row in restricted)


@pytest.mark.asyncio
async def test_batch_status_deduplicates_equivalent_items(monkeypatch):
    """
    空季与未传季只解析一次，返回顺序和数量不变。
    """
    from app.application.subscription import cards

    parse = Mock(wraps=cards.MetaInfo)
    monkeypatch.setattr(cards, "MetaInfo", parse)
    item = MediaStatusQuery(media_source="themoviedb", media_id="874", title="批量剧集", mtype="电视剧")
    result = await _read([item, item.model_copy(update={"season": None})])
    assert len(result) == 2 and result[0] == result[1]
    parse.assert_called_once_with("批量剧集")


@pytest.mark.asyncio
async def test_batch_status_preserves_video_metadata_fallback_and_music_entity(db, mapping_port):
    """
    影视按标题、年份和类型回退，音乐只按实体身份查询，缺省实体的老订阅仅匹配单曲。
    """
    db.add(
        Subscribe(name="流浪地球", year="2019", type="电影", username="alice",
                  media_source="themoviedb", media_id="421"),
        Subscribe(name="音乐", type="音乐", username="alice", media_source="musicbrainz", media_id="song"),
        MediaServerItem(server="音乐库", item_id="music", item_type="音乐", media_source="musicbrainz", media_id="song"),
    )
    movie = MediaStatusQuery(media_source="douban", media_id="874", title="流浪地球", year="2019", mtype="电影")
    music = MediaStatusQuery(media_source="musicbrainz", media_id="song", mtype="音乐", music_type="album")
    result = await _read([
        movie, movie.model_copy(update={"year": "2026"}), movie.model_copy(update={"mtype": MediaType.TV}),
        music, music.model_copy(update={"music_type": "recording"}),
    ])
    assert [row.subscribed for row in result] == [True, False, False, False, True]
    assert all(row.server is None and row.item_id is None for row in result)
    mapping_port.cached_mappings.assert_called_once_with({("douban", "874")})
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_status_uses_known_anime_mapping_in_local_library(db, mapping_port):
    """
    三张续季卡片通过本机已有关系命中真实本地缓存，来源标题和年份不同也不影响入库勾。
    """
    db.add(*[
        MediaServerItem(
            server="Emby-动画", library="anime", item_id=f"local-{tmdb_id}", item_type="电视剧",
            title=title, year="2022", media_source=MediaSource.TMDB, media_id=tmdb_id,
            seasoninfo={"2": [1]},
        )
        for tmdb_id, title in [("134667", "转生成为魔剑了"), ("230050", "归还者的魔法要特别")]
    ])
    db.add(*[
        Subscribe(name="旧标题", type="电视剧", username="alice", season=2,
                  media_source=MediaSource.TMDB, media_id=media_id, best_version=1)
        for media_id in ("134667", "230050")
    ])
    cards = [
        (MediaSource.AniList, "159042", "轉生就是劍 第二季", 134667),
        (MediaSource.Bangumi, "471844", "归还者的魔法要特别 第二季", 230050),
        (MediaSource.AniList, "172192", "重生者的魔法一定要特別 第二季", 230050),
    ]
    mapping_port.cached_mappings.return_value = tuple(
        MediaMapping(media_source=source, media_id=media_id, type="tv", season=2,
                     tmdb_id=tmdb_id, tmdb_type="tv", tmdb_season=2)
        for source, media_id, _, tmdb_id in cards
    )
    items = [
        MediaStatusQuery(media_source=source, media_id=media_id, title=title, year="2026", mtype="电视剧", season=2)
        for source, media_id, title, _ in cards
    ]
    items.append(MediaStatusQuery(media_source=MediaSource.TMDB, media_id="134667", mtype="电视剧", season=2))
    result = await _read(items)
    assert [item.item_id for item in result] == ["local-134667", "local-230050", "local-230050", "local-134667"]
    assert all(item.server == "Emby-动画" and item.subscribed and item.seasons == {2: "best_version"} for item in result)
    mapping_port.cached_mappings.assert_called_once()
    mapping_port.async_query.assert_not_awaited()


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
    db, mapping_port, source_type, target_type, source_season, target_season, expected_season,
):
    """
    映射优先使用目标类型和季号，保留第零季；目标季未知时保留请求季约束。
    """
    db.add(MediaServerItem(
        server="Emby-映射", item_id="mapped-item", media_source=MediaSource.TMDB, media_id="230050",
        item_type=MediaType.TV.value if target_type == "tv" else MediaType.MOVIE.value,
        seasoninfo={str(expected_season): [1]} if expected_season is not None else {},
    ))
    mapping_port.cached_mappings.return_value = (MediaMapping(
        media_source=MediaSource.Bangumi, media_id="471844", type=source_type, season=source_season,
        tmdb_id=230050, tmdb_type=target_type, tmdb_season=target_season,
    ),)
    result = await _read([
        MediaStatusQuery(media_source=MediaSource.Bangumi, media_id="471844", title="来源名称", year="2026",
                         mtype=MediaType.TV if source_type == "tv" else MediaType.MOVIE, season=source_season),
    ])
    assert result[0].item_id == "mapped-item" and result[0].server == "Emby-映射"
    mapping_port.cached_mappings.assert_called_once_with({("bangumi", "471844")})
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_status_whole_show_mapping_matches_specific_season(db, mapping_port):
    """
    来源季为 None 的整剧级关系按契约对任意具体季生效，季卡片应命中目标季入库与订阅。
    """
    db.add(MediaServerItem(
        server="Emby-映射", item_id="mapped-s2", media_source=MediaSource.TMDB, media_id="230050",
        item_type=MediaType.TV.value, seasoninfo={"2": [1]},
    ))
    db.add(Subscribe(
        name="归还者的魔法要特别", type="电视剧", username="alice", season=2,
        media_source=MediaSource.TMDB, media_id="230050", best_version=1,
    ))
    mapping_port.cached_mappings.return_value = (MediaMapping(
        media_source=MediaSource.Bangumi, media_id="471844", type="tv", season=None,
        tmdb_id=230050, tmdb_type="tv", tmdb_season=2,
    ),)
    result = await _read([
        MediaStatusQuery(media_source=MediaSource.Bangumi, media_id="471844",
                         title="归还者的魔法要特别 第二季", year="2026",
                         mtype=MediaType.TV, season=2),
    ])
    assert result[0].item_id == "mapped-s2" and result[0].server == "Emby-映射"
    assert result[0].subscribed is True and result[0].seasons == {2: "best_version"}
    mapping_port.cached_mappings.assert_called_once_with({("bangumi", "471844")})
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_status_exact_season_mapping_takes_precedence_over_wildcard(db, mapping_port):
    """
    同一来源同时存在具体季关系与整剧级关系时，具体季关系优先，不被通配行覆盖。
    """
    db.add(MediaServerItem(
        server="Emby-映射", item_id="wildcard-target", media_source=MediaSource.TMDB, media_id="230050",
        item_type=MediaType.TV.value, seasoninfo={"2": [1]},
    ))
    mapping_port.cached_mappings.return_value = (
        MediaMapping(
            media_source=MediaSource.Bangumi, media_id="471844", type="tv", season=2,
            tmdb_id=999999, tmdb_type="tv", tmdb_season=2,
        ),
        MediaMapping(
            media_source=MediaSource.Bangumi, media_id="471844", type="tv", season=None,
            tmdb_id=230050, tmdb_type="tv", tmdb_season=2,
        ),
    )
    result = await _read([
        MediaStatusQuery(media_source=MediaSource.Bangumi, media_id="471844",
                         title="来源名称", year="2026", mtype=MediaType.TV, season=2),
    ])
    # 精确季关系指向 999999 且本地无该条目，不应回退到通配行的 230050。
    assert result[0].item_id is None and result[0].server is None


@pytest.mark.asyncio
async def test_batch_status_does_not_borrow_another_tmdb_season(db, mapping_port):
    """
    第二季映射不能借用仅有第一季的本地条目，也不能借用同名但不同 TMDB 身份的第二季。
    """
    db.add(*[
        MediaServerItem(
            server="Emby-动画", library="anime", item_id=f"season-{season}", item_type="电视剧",
            title="本地剧名", year="2022", media_source=MediaSource.TMDB, media_id=media_id,
            seasoninfo={str(season): [1]},
        )
        for media_id, season in [("230050", 1), ("999999", 2)]
    ])
    mapping_port.cached_mappings.return_value = (MediaMapping(
        media_source=MediaSource.AniList, media_id="172192", type="tv", season=2,
        tmdb_id=230050, tmdb_type="tv", tmdb_season=2,
    ),)
    result = await _read([
        MediaStatusQuery(media_source=MediaSource.AniList, media_id="172192", title="来源剧名 第二季",
                         year="2026", mtype="电视剧"),
    ])
    assert result[0].item_id is None and result[0].server is None
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["unconfigured", "unknown", "long-id", "negative-season"])
async def test_batch_status_unavailable_mapping_preserves_other_status(db, mapping_port, monkeypatch, fallback):
    """
    未装配、未命中或关系查询不支持的身份仍返回原有订阅状态，不使整个批次失败。
    """
    media_id = "1" * 257 if fallback == "long-id" else "172192"
    db.add(Subscribe(media_source=MediaSource.AniList, media_id=media_id, name="已有订阅",
                     username="alice", type="电视剧", season=2))
    if fallback == "unconfigured":
        monkeypatch.setattr(media, "get_media_mapping_port", lambda: None)
    result = await _read([
        MediaStatusQuery(media_source=MediaSource.AniList, media_id=media_id,
                         mtype="电视剧", season=-1 if fallback == "negative-season" else 2),
    ])
    assert result[0].item_id is None and result[0].server is None
    assert result[0].subscribed is (fallback != "negative-season")
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"media_source": "themoviedb", "media_id": "230050", "mtype": "电视剧"},
    {"media_source": "musicbrainz", "media_id": "album-874", "mtype": "音乐"},
    {"title": "无身份电影", "mtype": "电影"},
    {"media_source": "anilist", "media_id": "172192"},
])
async def test_batch_status_skips_mapping_without_cross_source_video_identity(mapping_port, payload):
    """
    TMDB、音乐、缺少身份或未指定影视类型的卡片不新增关系查询。
    """
    result = await _read([MediaStatusQuery(**payload)])
    assert result[0].item_id is None
    mapping_port.async_query.assert_not_awaited()
    if payload.get("media_source") != "themoviedb":
        mapping_port.cached_mappings.assert_not_called()


def test_batch_status_http_bounds_and_identity_validation():
    """
    HTTP 层限制一次最多五十张卡片，拒绝半对媒体身份并返回标准数据 envelope。
    """
    library = SimpleNamespace(async_card_items=AsyncMock(return_value=[
        LibraryCandidate(None, None, "流浪地球", "2019", "电影", "Emby-客厅", "local-item", frozenset()),
    ]))
    subscriptions = SimpleNamespace(async_card_subscriptions=AsyncMock(return_value=[]))
    app = FastAPI()
    app.include_router(media.router, prefix="/media")
    app.dependency_overrides[get_media_status_service] = lambda: MediaStatusService(library, subscriptions)
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(name="alice", is_superuser=False, permissions={"library": True})
    with TestClient(app) as client:
        for payload in [[], [{}] * 51, [{"media_source": "themoviedb"}], [{"media_source": "themoviedb", "media_id": "0"}]]:
            assert client.post("/media/status", json=payload).status_code == 422
        response = client.post("/media/status", json=[{"title": "流浪地球", "mtype": "电影"}])
    assert response.status_code == 200
    assert response.json()["data"] == [{
        "item_id": "local-item", "server": "Emby-客厅", "subscribed": False, "seasons": {},
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 50])
async def test_batch_status_reads_two_local_sets(count, mapping_port):
    """
    缺少缓存的不同作品共享一次媒体库和一次订阅读取，既不逐项访问数据库，也不发出中心查询。
    """
    items = [
        MediaStatusQuery(media_source="douban", media_id=str(900000 + i), title=f"本地卡片{chr(0x4e00 + i)}",
                         year="2030", mtype="电影")
        for i in range(count)
    ]
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        """
        记录语句而不收集绑定的用户数据。
        """
        statements.append(statement.lower())

    async with async_session_scope() as session:
        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            repository = SessionSubscriptionRepository(session)
            result = await media.media_status(
                items, MediaStatusService(MediaServerOper(session), repository),
                SimpleNamespace(name="alice", is_superuser=False, permissions={"library": True}),
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture)
    assert len(result) == count and all(not row.subscribed and not row.item_id for row in result)
    assert len(statements) == 2
    assert all("downloaded_tracks" not in sql and "mediaserveritem.path" not in sql for sql in statements)
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_visibility_uses_account_identity_for_all_match_paths(db, mapping_port):
    """
    账号改名仍可见本人的订阅；同名旧账号不能通过主身份、跨源或标题回退泄露状态。
    """
    owner = "a" * 32
    other = "b" * 32
    db.add(
        Subscribe(name="改名前的剧", username="old", owner_identity=owner, season=0, type="电视剧",
                  media_source="themoviedb", media_id="301"),
        Subscribe(name="他人的剧", username="alice", owner_identity=other, season=1, type="电视剧",
                  media_source="themoviedb", media_id="301"),
        Subscribe(name="流浪地球", username="alice", owner_identity=other, year="2019", type="电影",
                  media_source="douban", media_id="302"),
        Subscribe(name="未认领", username="alice", type="电影", media_source="douban", media_id="303"),
    )
    mapping_port.cached_mappings.return_value = (MediaMapping(
        media_source="douban", media_id="302", type="movie", tmdb_id=42, tmdb_type="movie",
    ),)
    actor = SimpleNamespace(name="alice", is_superuser=False, notification_identity=owner)
    items = [
        MediaStatusQuery(media_source="themoviedb", media_id="301", mtype="电视剧", season=0),
        MediaStatusQuery(media_source="themoviedb", media_id="301", mtype="电视剧", season=1),
        MediaStatusQuery(media_source="douban", media_id="302", mtype="电影"),
        MediaStatusQuery(media_source="themoviedb", media_id="42", mtype="电影"),
        MediaStatusQuery(title="流浪地球", year="2019", mtype="电影"),
        MediaStatusQuery(media_source="douban", media_id="303", mtype="电影"),
    ]
    rows = await _read(items, actor)
    assert [row.subscribed for row in rows] == [True, False, False, False, False, False]
    assert rows[0].seasons == rows[1].seasons == {0: "normal"}
    actor.notification_identity = ""
    assert all(not row.subscribed and not row.seasons for row in await _read(items, actor))
    actor.is_superuser = True
    assert all(row.subscribed for row in await _read(items, actor))


@pytest.mark.asyncio
async def test_batch_keeps_source_type_year_and_server_pairing(db):
    """
    同数字 ID 的来源、类型相互独立，同名同年不同作品拒绝歧义回退，同剧多库返回含目标季的服务器。
    """
    db.add(
        *[MediaServerItem(server=server, item_id=item_id, media_source="themoviedb", media_id=media_id,
                          title="流浪地球", year="2019", item_type="电视剧", seasoninfo={str(season): [1]})
          for server, item_id, media_id, season in [
              ("A", "one", "701", 1), ("B", "two", "701", 2), ("C", "other", "702", 2),
          ]],
        Subscribe(name="另一个标题", type="电视剧", username="alice", season=1, media_source="themoviedb", media_id="701"),
    )
    tv = MediaStatusQuery(media_source="themoviedb", media_id="701", mtype="电视剧")
    by_title = MediaStatusQuery(title="流浪地球", year="2019", mtype="电视剧", season=2)
    rows = await _read([
        tv, tv.model_copy(update={"season": 2}), tv.model_copy(update={"mtype": MediaType.MOVIE}),
        tv.model_copy(update={"media_source": MediaSource.Douban}),
        by_title.model_copy(update={"media_source": MediaSource.AniList, "media_id": "888"}),
        by_title, by_title.model_copy(update={"year": "2020"}),
    ])
    assert [(row.server, row.item_id) for row in rows] == [
        ("A", "one"), ("B", "two"), (None, None), (None, None), (None, None), ("B", "two"), (None, None),
    ]
    assert [row.subscribed for row in rows] == [True, False, False, False, False, False, False]


@pytest.mark.asyncio
async def test_cold_status_never_converts_and_warm_status_respects_groups_and_seasons(db, mapping_port, monkeypatch):
    """
    直接调用真实依赖组装的卡片服务。冷缓存、两种非 TMDB 来源共享关系及缺失季都不发起外部转换。
    """
    db.add(
        Subscribe(name="旧标题", type="电视剧", username="alice", season=2, media_source="bangumi", media_id="810"),
        Subscribe(name="剧集组", type="电视剧", username="alice", season=3,
                  media_source="bangumi", media_id="811", episode_group="alternate"),
    )
    items = [MediaStatusQuery(media_source="anilist", media_id="900", mtype="电视剧", season=season)
             for season in (1, 2, 3)]
    convert = AsyncMock(side_effect=AssertionError("卡片不能执行外部转换"))
    monkeypatch.setattr(media.MediaChain, "async_convert_media_identity", convert)
    runtime = SimpleNamespace(
        history=SimpleNamespace(media_server_repository=MediaServerOper),
        subscription=SimpleNamespace(repository=SessionSubscriptionRepository),
    )
    actor = SimpleNamespace(name="alice", is_superuser=False, permissions={"library": True})
    async with async_session_scope() as session:
        service = get_media_status_service(session, runtime)
        cold = await media.media_status(items, service, actor)
        assert all(not row.subscribed and not row.seasons for row in cold)
        mapping_port.cached_mappings.return_value = tuple(
            MediaMapping(media_source=source, media_id=media_id, type="tv", season=season,
                         tmdb_id=901, tmdb_type="tv", tmdb_season=season)
            for source, media_id, season in [
                ("anilist", "900", 1), ("anilist", "900", 2), ("anilist", "900", 3),
                ("bangumi", "810", 2), ("bangumi", "811", 3),
            ]
        )
        warm = await media.media_status(items, service, actor)
    assert [row.subscribed for row in warm] == [False, True, False]
    assert warm[1].seasons == {2: "normal"}
    convert.assert_not_awaited()
    mapping_port.async_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_external_server_is_skipped_and_falls_back_to_local_library(db, monkeypatch):
    """
    禁用 Emby 后即使数据库仍残留旧同步记录，状态与存在查询也必须跳过已禁用服务器并回退到本地媒体库。
    """
    from app.api.endpoints import mediaserver as mediaserver_endpoint
    from app.application.mediaserver import MediaServerQueryService
    from app.schemas.mediaserver import LOCAL_MEDIA_SERVER
    from app.schemas.system import MediaServerConf
    from app.schemas.token import TokenPayload

    db.add(
        MediaServerItem(
            server="Emby", item_id="emby-999", media_source="themoviedb", media_id="999",
            title="饥饿游戏：收获日出", year="2026", item_type="电影",
        ),
        MediaServerItem(
            server="Plex", item_id="plex-888", media_source="themoviedb", media_id="888",
            title="另一部电影", year="2026", item_type="电影",
        ),
    )

    local_movie = LibraryCandidate(
        "themoviedb", "999", "饥饿游戏：收获日出", "2026", "电影",
        LOCAL_MEDIA_SERVER, "local-999", frozenset(),
    )

    async def fake_local_candidates(_token, ids, _titles):
        """
        模拟当前成员本地媒体库已收录 999。
        """
        return [local_movie] if "999" in ids else []

    monkeypatch.setattr(media, "member_candidates", fake_local_candidates)
    monkeypatch.setattr(mediaserver_endpoint, "member_candidates", fake_local_candidates)
    monkeypatch.setattr(
        "app.application.mediaserver.get_mediaserver_configs",
        lambda include_disabled=False: [
            MediaServerConf(name="Emby", type="emby", enabled=False),
        ] if include_disabled else [],
    )

    actor = SimpleNamespace(id=7, name="alice", is_superuser=False, permissions={"library": True})
    query_items = [
        MediaStatusQuery(media_source="themoviedb", media_id="999", title="饥饿游戏：收获日出", year="2026", mtype="电影"),
        MediaStatusQuery(media_source="themoviedb", media_id="888", title="另一部电影", year="2026", mtype="电影"),
    ]
    rows = await _read(query_items, actor)
    assert (rows[0].server, rows[0].item_id) == (LOCAL_MEDIA_SERVER, "local-999")
    assert (rows[1].server, rows[1].item_id) == (None, None)

    async with async_session_scope() as session:
        query_service = MediaServerQueryService(MediaServerOper(session))
        resp = await mediaserver_endpoint.exists_local(
            title="饥饿游戏：收获日出",
            year="2026",
            mtype="电影",
            media_source=MediaSource.TMDB,
            media_id="999",
            season=None,
            service=query_service,
            _=TokenPayload(sub=7, username="alice"),
        )
    assert resp.success is True
    assert resp.data == {"item": {"id": "local-999", "server": LOCAL_MEDIA_SERVER}}

    # 启用 Plex、保持 Emby 禁用时：999 仍回退本地，888 命中 Plex，不能命中已禁用的 Emby。
    monkeypatch.setattr(
        "app.application.mediaserver.get_mediaserver_configs",
        lambda include_disabled=False: [
            MediaServerConf(name="Emby", type="emby", enabled=False),
            MediaServerConf(name="Plex", type="plex", enabled=True),
        ] if include_disabled else [MediaServerConf(name="Plex", type="plex", enabled=True)],
    )
    rows_with_plex = await _read(query_items, actor)
    assert (rows_with_plex[0].server, rows_with_plex[0].item_id) == (LOCAL_MEDIA_SERVER, "local-999")
    assert (rows_with_plex[1].server, rows_with_plex[1].item_id) == ("Plex", "plex-888")

    async with async_session_scope() as session:
        query_service = MediaServerQueryService(MediaServerOper(session))
        resp_plex = await mediaserver_endpoint.exists_local(
            title="另一部电影",
            year="2026",
            mtype="电影",
            media_source=MediaSource.TMDB,
            media_id="888",
            season=None,
            service=query_service,
            _=TokenPayload(sub=7, username="alice"),
        )
    assert resp_plex.success is True
    assert resp_plex.data == {"item": {"id": "plex-888", "server": "Plex"}}

    # 清空外部服务器（MediaServers 为 None 或 []）时仍须过滤旧外部缓存且清理不误删本地媒体库投影
    class _ClearedConfig:
        def get(self, key):
            return None

        def all(self):
            return {"MediaServers": None}

    monkeypatch.setattr("app.application.mediaserver.get_mediaserver_configs", lambda include_disabled=False: [])
    monkeypatch.setattr("app.application.mediaserver.get_configured_system_config", lambda: _ClearedConfig())
    rows_cleared = await _read(query_items, actor)
    assert (rows_cleared[0].server, rows_cleared[0].item_id) == (LOCAL_MEDIA_SERVER, "local-999")
    assert (rows_cleared[1].server, rows_cleared[1].item_id) == (None, None)

    db.add(
        MediaServerItem(
            server=LOCAL_MEDIA_SERVER, item_id="local-proj-1", media_source="themoviedb", media_id="999",
            title="饥饿游戏：收获日出", year="2026", item_type="电影",
        )
    )
    deleted = MediaServerOper().delete_excluded_servers([])
    assert deleted == 2
    assert MediaServerOper().exists(
        media_source=MediaSource.TMDB, media_id="999", mtype="电影", server=LOCAL_MEDIA_SERVER
    ) is not None
