"""
验证 API 将 Agent 英文类型与原生中文类型传入相同业务分支。
"""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.adapters.web.security.access import verify_token
from app.api.dependencies.auth import get_auth_service
from app.api.endpoints import douban, media, mediaserver, search, site, subscribe, tmdb, transfer
from app.runtime.config import settings
from app.schemas.file import FileItem
from app.schemas.subscribe import Subscribe
from app.schemas.token import TokenPayload
from app.schemas.transfer import ManualTransferItem
from app.schemas.types import MediaSource, MediaType
from app.schemas.workflow import MediaInfo


def _allow_shared_subscription_viewer(app: FastAPI) -> None:
    """
    注入具备订阅权限的普通网页用户，用于校验共享订阅公开响应。
    """
    app.dependency_overrides[verify_token] = lambda: TokenPayload(sub=1)
    app.dependency_overrides[get_auth_service] = lambda: Mock(get_user_by_id=Mock(return_value=SimpleNamespace(
        is_active=True,
        is_superuser=False,
        authorization_id=None,
        permissions={"subscribe": True},
    )))

MEDIA_TYPES = [
    ("movie", MediaType.MOVIE),
    ("tv", MediaType.TV),
    ("music", MediaType.MUSIC),
    ("电影", MediaType.MOVIE),
    ("电视剧", MediaType.TV),
    ("音乐", MediaType.MUSIC),
    (" MOVIE ", MediaType.MOVIE),
    (" TV ", MediaType.TV),
    (" MUSIC ", MediaType.MUSIC),
]
METADATA_ENDPOINTS = [
    (douban, "DoubanChain", "douban_credits", "credits", "doubanid"),
    (douban, "DoubanChain", "douban_recommend", "recommend", "doubanid"),
    (tmdb, "TmdbChain", "tmdb_similar", "similar", "tmdbid"),
    (tmdb, "TmdbChain", "tmdb_recommend", "recommend", "tmdbid"),
    (tmdb, "TmdbChain", "tmdb_credits", "credits", "tmdbid"),
]


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES)
@pytest.mark.parametrize("module,chain_name,endpoint,operation,id_key", METADATA_ENDPOINTS)
def test_metadata_endpoints_route_media_types(
    monkeypatch, type_name, expected, module, chain_name, endpoint, operation, id_key,
) -> None:
    """
    影视英文和中文类型选择相同方法，音乐类型保持空列表。
    """
    movie_call = AsyncMock(return_value=[])
    tv_call = AsyncMock(return_value=[])
    chain = SimpleNamespace(**{
        f"async_movie_{operation}": movie_call,
        f"async_tv_{operation}": tv_call,
    })
    monkeypatch.setattr(module, chain_name, lambda: chain)

    result = asyncio.run(getattr(module, endpoint)(
        **{id_key: "123" if id_key == "doubanid" else 123},
        type_name=type_name,
    ))

    assert result == []
    assert movie_call.await_count == int(expected == MediaType.MOVIE)
    assert tv_call.await_count == int(expected == MediaType.TV)


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES)
def test_media_detail_forwards_normalized_type(monkeypatch, type_name, expected) -> None:
    """
    详情入口应将三类中英文类型都转换成枚举再交给识别链。
    """
    recognize = AsyncMock(return_value=None)
    monkeypatch.setattr(media, "MediaChain", lambda: SimpleNamespace(
        async_recognize_media=recognize,
    ))

    asyncio.run(media.detail(
        media_id="123", media_source=MediaSource.TMDB, type_name=type_name,
    ))

    recognize.assert_awaited_once_with(
        media_source=MediaSource.TMDB, media_id="123", mtype=expected,
    )


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES)
def test_create_subscription_forwards_normalized_type(monkeypatch, type_name, expected) -> None:
    """
    新增订阅应兼容 Agent 类型，并向订阅链传入准确枚举。
    """
    add = AsyncMock(return_value=(1, ""))
    monkeypatch.setattr(subscribe, "SubscribeChain", lambda: SimpleNamespace(async_add=add))

    result = asyncio.run(subscribe.create_subscribe(
        subscribe_in=Subscribe(name="测试媒体", type=type_name),
        current_user=SimpleNamespace(name="admin", is_superuser=True),
    ))

    assert result.success is True
    assert add.await_args.kwargs["mtype"] is expected


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES)
def test_popular_subscriptions_normalize_record_type(monkeypatch, type_name, expected) -> None:
    """
    共享订阅记录使用英文类型时，公开响应仍输出原生中文类型。
    """
    statistic = AsyncMock(return_value=[{
        "name": "测试媒体", "type": type_name, "count": 1,
    }])
    monkeypatch.setattr(
        subscribe.MoviePilotServerHelper, "async_get_subscribe_statistic", statistic,
    )

    result = asyncio.run(subscribe.popular_subscribes(stype="all"))

    assert len(result) == 1
    assert result[0]["type"] == expected.value


def test_popular_subscriptions_preserves_optional_fields_and_filters_invalid_records(monkeypatch) -> None:
    """
    热门订阅应转换可选字段，并跳过类型或人数无效的记录。
    """
    statistic = AsyncMock(return_value=[
        {
            "name": "测试媒体",
            "type": "tv",
            "count": "2",
            "media_source": "tmdb",
            "media_id": 123,
            "season": "2",
            "year": "2024",
            "description": "简介",
            "vote": "8.5",
            "poster": "/poster",
            "backdrop": "/backdrop",
        },
        {"name": "无类型", "count": 3},
        {"name": "无人数", "type": "movie", "count": ""},
    ])
    monkeypatch.setattr(
        subscribe.MoviePilotServerHelper, "async_get_subscribe_statistic", statistic,
    )

    result = asyncio.run(subscribe.popular_subscribes(stype="all"))

    assert len(result) == 2
    assert result[0]["type"] == MediaType.TV.value
    assert result[0]["media_id"] == "123"
    assert result[0]["season"] == 2
    assert result[0]["year"] == "2024"
    assert result[0]["vote_average"] == 8.5
    assert result[1]["type"] == MediaType.MOVIE.value


@pytest.mark.parametrize("year,expected", [
    ("2023", "2023"), (2023, "2023"), (2023.0, "2023"),
    ("2023.0", "2023"), (" 2023 ", "2023"), (None, None), ("", None), (" ", None),
])
def test_popular_subscriptions_validates_year_in_http_response(monkeypatch, year, expected) -> None:
    """
    真实响应路由应把共享年份输出为字符串或空值，避免响应校验导致 500。
    """
    statistic = AsyncMock(return_value=[{
        "name": "测试媒体", "type": "movie", "count": 1, "year": year,
    }])
    monkeypatch.setattr(
        subscribe.MoviePilotServerHelper, "async_get_subscribe_statistic", statistic,
    )
    app = FastAPI()
    _allow_shared_subscription_viewer(app)
    app.include_router(subscribe.router, prefix="/api/v1/subscribe")

    with TestClient(app) as client:
        response = client.get("/api/v1/subscribe/popular", params={"stype": "电影", "count": 5})

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"][0]["year"] == expected


@pytest.mark.parametrize("route,method,poster_field,backdrop_field", [
    ("popular", "async_get_subscribe_statistic", "poster_path", "backdrop_path"),
    ("shares", "async_get_subscribe_shares", "poster", "backdrop"),
])
@pytest.mark.parametrize("host", ["image.tmdb.org", "images.tmdb.org"])
def test_shared_subscriptions_localize_images_without_mutating_upstream_cache(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    method: str,
    poster_field: str,
    backdrop_field: str,
    host: str,
) -> None:
    """
    热门与分享订阅的 HTTP 响应应用当前图片域名，且不改写共享接口缓存。
    """
    records = [{
        "name": "测试电影", "type": "电影", "count": 3,
        "poster": f"https://{host}/t/p/w500/poster.jpg?lang=zh%2DCN",
        "backdrop": f"https://{host}/t/p/original/backdrop.jpg#preview",
    }, {
        "name": "其他来源", "type": "电影", "count": 1,
        "poster": "https://img.doubanio.com/view/photo.jpg",
        "backdrop": None,
    }]
    original = deepcopy(records)
    monkeypatch.setattr(subscribe.MoviePilotServerHelper, method, AsyncMock(return_value=records))
    app = FastAPI()
    _allow_shared_subscription_viewer(app)
    app.include_router(subscribe.router, prefix="/api/v1/subscribe")

    with TestClient(app) as client:
        for domain in ("image.tmdb.org", "tmdb.example:8443", "new-tmdb.example"):
            monkeypatch.setattr(settings, "TMDB_IMAGE_DOMAIN", domain)
            response = client.get(f"/api/v1/subscribe/{route}", params={"stype": "电影"})

            assert response.status_code == 200
            payload = response.json()
            assert payload["success"] is True
            items = payload["data"]
            assert items[0][poster_field] == f"https://{domain}/t/p/w500/poster.jpg?lang=zh%2DCN"
            assert items[0][backdrop_field] == f"https://{domain}/t/p/original/backdrop.jpg#preview"
            assert items[1][poster_field] == records[1]["poster"]
            assert items[1][backdrop_field] is None
            assert records == original


def test_share_subscribe_rejects_incomplete_payload() -> None:
    """
    分享订阅缺少必要字段时应直接返回参数错误。
    """
    from app.api.endpoints.subscribe import subscribe_share
    from app.schemas.subscribe import SubscribeShare

    response = asyncio.run(
        subscribe_share(
            sub=SubscribeShare(subscribe_id=7, share_title=None, share_comment="", share_user="alice"),
            mutation=Mock(),
            current_user=SimpleNamespace(name="alice", is_superuser=False),
        )
    )

    assert not response.success
    assert response.message == "订阅分享参数不完整"


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES + [(None, MediaType.UNKNOWN)])
def test_library_missing_forwards_meta_type(monkeypatch, type_name, expected) -> None:
    """
    缺失查询应向下载链传入解析后的类型，空值沿用标题推断。
    """
    missing = Mock(return_value=(True, {}))
    monkeypatch.setattr(mediaserver, "DownloadChain", lambda: SimpleNamespace(
        get_no_exists_info=missing,
    ))

    assert mediaserver.not_exists(media_in=MediaInfo(title="测试电影", type=type_name)) == []
    assert missing.call_args.kwargs["meta"].type is expected
    assert missing.call_args.kwargs["mediainfo"].type is (
        expected if type_name is not None else None
    )


@pytest.mark.parametrize("type_name,expected", MEDIA_TYPES + [
    (None, None), ("", None), ("自动", None), ("auto", None), ("none", None),
])
def test_manual_transfer_forwards_normalized_type(monkeypatch, type_name, expected) -> None:
    """
    手动整理兼容中英文类型，并保留未指定和自动识别语义。
    """
    execute = Mock(return_value=(True, ""))
    monkeypatch.setattr(transfer, "TransferChain", lambda: SimpleNamespace(manual_transfer=execute))

    result = transfer.manual_transfer(
        transer_item=ManualTransferItem(
            fileitem=FileItem(storage="local", path="/downloads/test.mkv", type="file"),
            type_name=type_name,
        ),
        background=True,
        history_query=Mock(),
    )

    assert result.success is True
    assert execute.call_args.kwargs["mtype"] is expected


def test_manual_transfer_rejects_invalid_type_before_execution(monkeypatch) -> None:
    """
    非法媒体类型应保持失败响应，不能启动实际整理。
    """
    chain_factory = Mock()
    monkeypatch.setattr(transfer, "TransferChain", chain_factory)

    result = transfer.manual_transfer(
        transer_item=ManualTransferItem(
            fileitem=FileItem(storage="local", path="/downloads/test.mkv", type="file"),
            type_name="unsupported",
        ),
        background=True,
        history_query=Mock(),
    )

    assert result.success is False
    assert result.message == "不支持的媒体类型：unsupported"
    chain_factory.assert_not_called()


@pytest.mark.parametrize("endpoint,operation", [
    ("tmdb_similar", "similar"),
    ("tmdb_recommend", "recommend"),
    ("tmdb_credits", "credits"),
])
def test_tmdb_endpoints_reject_invalid_type_name(monkeypatch, endpoint, operation) -> None:
    """
    非法 type_name 应返回 400 参数错误，而不是触发未捕获的 ValueError。
    """
    chain = SimpleNamespace(**{
        f"async_movie_{operation}": AsyncMock(return_value=[]),
        f"async_tv_{operation}": AsyncMock(return_value=[]),
    })
    monkeypatch.setattr(tmdb, "TmdbChain", lambda: chain)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(getattr(tmdb, endpoint)(tmdbid=123, type_name="unsupported"))

    assert exc_info.value.status_code == 400


@pytest.mark.parametrize("endpoint,operation", [
    ("douban_credits", "credits"),
    ("douban_recommend", "recommend"),
    ("douban_interests", "interests"),
    ("douban_reviews", "reviews"),
])
def test_douban_endpoints_reject_invalid_type_name(monkeypatch, endpoint, operation) -> None:
    """
    豆瓣关联内容端点对非法 type_name 应返回 400 而非 500。
    """
    chain = SimpleNamespace(**{
        f"async_movie_{operation}": AsyncMock(return_value=[]),
        f"async_tv_{operation}": AsyncMock(return_value=[]),
    })
    monkeypatch.setattr(douban, "DoubanChain", lambda: chain)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(getattr(douban, endpoint)(doubanid="123", type_name="unsupported"))

    assert exc_info.value.status_code == 400


def test_media_detail_rejects_invalid_type_name(monkeypatch) -> None:
    """
    详情入口对非法 type_name 应返回 400，且不进入识别链。
    """
    recognize = AsyncMock(return_value=None)
    monkeypatch.setattr(media, "MediaChain", lambda: SimpleNamespace(
        async_recognize_media=recognize,
    ))

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(media.detail(
            media_id="123", media_source=MediaSource.TMDB, type_name="unsupported",
        ))

    assert exc_info.value.status_code == 400
    recognize.assert_not_called()


def test_search_parse_media_type_rejects_invalid() -> None:
    """
    搜索端点共享的媒体类型解析对非法取值应返回 400。
    """
    assert search._parse_media_type(None) is None
    assert search._parse_media_type("") is None

    with pytest.raises(HTTPException) as exc_info:
        search._parse_media_type("unsupported")

    assert exc_info.value.status_code == 400


def test_site_resource_rejects_invalid_mtype() -> None:
    """
    站点资源浏览对非法 mtype 应返回 400，而不是在链调用处抛 ValueError。
    """
    query = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(domain="example.com")))

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(site.site_resource(
            site_id=1,
            mtype="unsupported",
            query=query,
            _=SimpleNamespace(is_superuser=True),
        ))

    assert exc_info.value.status_code == 400
