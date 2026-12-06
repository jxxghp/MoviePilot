"""
TMDB request 层空结果快照短 TTL 缓存测试。

TMDB 代理故障期间「合法 JSON 但 results 为空」的响应若随默认 TTL（可达数十小时）
固化，故障自愈后同名搜索仍持续命中空结果。空结果快照必须仍入缓存（拦住故障窗口
内的重复回源），但改用独立的 30 分钟短 TTL，过期后自然恢复回源。
"""
import asyncio
from unittest.mock import AsyncMock, patch

from app.modules.themoviedb.tmdbv3api import tmdb as tmdb_module
from app.modules.themoviedb.tmdbv3api.tmdb import (
    TMDb,
    _is_empty_result_snapshot,
)
from app.runtime.cache import MemoryBackend
from app.runtime.config import settings
from tests.support.metadata.tmdb import _FakeResponse

EMPTY_PAYLOAD = {"page": 1, "results": [], "total_results": 0, "total_pages": 0}
NOT_EMPTY_PAYLOAD = {"page": 1, "results": [{"id": 1}], "total_results": 1, "total_pages": 1}
HEADERS = {"Content-Type": "application/json"}


def _snapshot(payload: dict) -> dict:
    """
    构造一个带快照标记的响应结构。
    """
    return {TMDb._RESPONSE_SNAPSHOT_MARKER: True, "headers": {}, "json": payload}


def _request_region_cache():
    """
    取出 TMDb.request 装饰器使用的内存缓存区实例。
    """
    return MemoryBackend._region_caches[MemoryBackend.get_region(TMDb.request.cache_region)]


def _make_tmdb() -> TMDb:
    """
    构造带测试 API Key 的 TMDb 客户端。
    """
    tmdb = TMDb()
    tmdb.api_key = "test-key"
    return tmdb


def test_empty_result_cache_ttl_outlives_rss_refresh_interval():
    """
    空结果缓存的独立过期时间默认 2 小时，需长于 RSS 订阅刷新间隔，避免每轮刷新都重新确认同一批未命中。
    """
    assert settings.EMPTY_RESULT_CACHE_TTL == 2 * 60 * 60
    assert settings.EMPTY_RESULT_CACHE_TTL > settings.SUBSCRIBE_RSS_INTERVAL * 60


def test_empty_result_snapshot_predicate():
    """
    空结果谓词只认 results 为空列表的快照，详情与有结果的响应不算空。
    """
    assert _is_empty_result_snapshot(_snapshot(EMPTY_PAYLOAD))
    assert not _is_empty_result_snapshot(_snapshot(NOT_EMPTY_PAYLOAD))
    assert _is_empty_result_snapshot(
        _snapshot(
            {
                "movie_results": [],
                "person_results": [],
                "tv_results": [],
                "tv_episode_results": [],
                "tv_season_results": [],
            }
        )
    )
    assert not _is_empty_result_snapshot(
        _snapshot(
            {
                "movie_results": [{"id": 1101383}],
                "person_results": [],
                "tv_results": [],
                "tv_episode_results": [],
                "tv_season_results": [],
            }
        )
    )
    assert not _is_empty_result_snapshot(_snapshot({"id": 98865, "title": "Test"}))
    # json 非字典或无 results 字段时不能误判为空结果
    assert not _is_empty_result_snapshot(_snapshot("upstream error"))
    assert not _is_empty_result_snapshot(None)


def test_empty_result_is_cached_but_expires_with_short_ttl():
    """
    空结果快照仍入缓存避免重复回源，但按短 TTL 过期后恢复回源。
    """
    tmdb = _make_tmdb()
    url = "https://api.tmdb.test/empty-short-ttl"
    fake = _FakeResponse(EMPTY_PAYLOAD, HEADERS)

    with patch.object(TMDb, "_request_once", return_value=fake) as req:
        tmdb.request("GET", url, None, None)
        tmdb.request("GET", url, None, None)
    assert req.call_count == 1

    region_cache = _request_region_cache()
    started_at = region_cache.timer()
    region_cache.expire(time=started_at + settings.EMPTY_RESULT_CACHE_TTL + 1)

    with patch.object(TMDb, "_request_once", return_value=fake) as req:
        tmdb.request("GET", url, None, None)
    assert req.call_count == 1


def test_non_empty_result_keeps_default_ttl():
    """
    有结果的响应不受短 TTL 影响，过期点仍为默认元数据缓存 TTL 之后。
    """
    tmdb = _make_tmdb()
    url = "https://api.tmdb.test/non-empty-default-ttl"
    fake = _FakeResponse(NOT_EMPTY_PAYLOAD, HEADERS)

    with patch.object(TMDb, "_request_once", return_value=fake) as req:
        tmdb.request("GET", url, None, None)
    assert req.call_count == 1

    region_cache = _request_region_cache()
    started_at = region_cache.timer()
    # 推进到短 TTL 之后：非空结果不应在此刻过期
    region_cache.expire(time=started_at + settings.EMPTY_RESULT_CACHE_TTL + 1)

    tmdb.request("GET", url, None, None)
    assert req.call_count == 1


def test_async_empty_result_is_cached_with_short_ttl():
    """
    异步请求的空结果快照与同步路径一致，入缓存但按短 TTL 过期。
    """
    tmdb = _make_tmdb()
    url = "https://api.tmdb.test/async-empty-short-ttl"
    fake = _FakeResponse(EMPTY_PAYLOAD, HEADERS)

    with patch.object(TMDb, "_async_request_once", return_value=fake) as req:
        asyncio.run(tmdb.async_request("GET", url, None, None))
        asyncio.run(tmdb.async_request("GET", url, None, None))
    assert req.call_count == 1

    region_cache = _request_region_cache()
    started_at = region_cache.timer()
    region_cache.expire(time=started_at + settings.EMPTY_RESULT_CACHE_TTL + 1)

    with patch.object(TMDb, "_async_request_once", return_value=fake) as req:
        asyncio.run(tmdb.async_request("GET", url, None, None))
    assert req.call_count == 1


def test_search_empty_result_retries_once_before_caching():
    """搜索接口的瞬时空结果应先重试，避免机器人误报媒体不存在。"""
    tmdb = _make_tmdb()
    url = "https://api.tmdb.test/search/tv"
    empty = _FakeResponse(EMPTY_PAYLOAD, HEADERS)
    recovered = _FakeResponse(NOT_EMPTY_PAYLOAD, HEADERS)

    with patch.object(TMDb, "_request_once", side_effect=[empty, recovered]) as req, \
            patch.object(tmdb_module.time, "sleep") as sleep:
        result = tmdb.request("GET", url, None, None)

    assert result["json"] == NOT_EMPTY_PAYLOAD
    assert req.call_count == 2
    sleep.assert_called_once_with(2)


def test_async_search_empty_result_retries_once_before_caching():
    """异步搜索接口也应在缓存空结果前只重试一次。"""
    tmdb = _make_tmdb()
    url = "https://api.tmdb.test/search/multi"
    empty = _FakeResponse(EMPTY_PAYLOAD, HEADERS)
    recovered = _FakeResponse(NOT_EMPTY_PAYLOAD, HEADERS)
    sleep = AsyncMock()

    async def run():
        with patch.object(TMDb, "_async_request_once", new_callable=AsyncMock) as req:
            req.side_effect = [empty, recovered]
            with patch.object(tmdb_module.asyncio, "sleep", new=sleep):
                result = await tmdb.async_request("GET", url, None, None)
        return result, req

    result, req = asyncio.run(run())
    assert result["json"] == NOT_EMPTY_PAYLOAD
    assert req.await_count == 2
    sleep.assert_awaited_once_with(2)


def test_recognize_media_caches_confirmed_empty_name_search_and_skips_network_error():
    """
    名称识别确认全部无结果（{}）时写入短 TTL 负缓存，后续直接命中缓存；
    任一步骤网络错误（None）时不写入负缓存，保留重试机会。
    """
    from unittest.mock import AsyncMock, MagicMock

    from app.domain.meta.metavideo import MetaVideo
    from app.modules.themoviedb import TheMovieDbModule
    from app.modules.themoviedb.cache import TmdbCache
    from app.schemas.types import MediaType

    module = TheMovieDbModule()
    module.cache = TmdbCache()
    module.cache.clear()
    fake_tmdb = MagicMock()
    fake_tmdb.match.return_value = {}
    fake_tmdb.match_multi.return_value = {}
    module._tmdb = fake_tmdb  # noqa: SLF001

    meta_miss = MetaVideo("Total.Soccer.2026.1080p.HDTV-Group.mkv", isfile=True)
    meta_miss.type = MediaType.MOVIE
    assert module.recognize_media(meta=meta_miss) is None
    first_calls = fake_tmdb.match.call_count + fake_tmdb.match_multi.call_count
    assert first_calls >= 1

    # 第二次识别应命中负缓存，不再回源 TMDB
    assert module.recognize_media(meta=meta_miss) is None
    assert fake_tmdb.match.call_count + fake_tmdb.match_multi.call_count == first_calls

    # 网络错误（返回 None）不得写入负缓存
    fake_tmdb_err = MagicMock()
    fake_tmdb_err.match.return_value = None
    fake_tmdb_err.match_multi.return_value = None
    module._tmdb = fake_tmdb_err  # noqa: SLF001
    meta_err = MetaVideo("Transient.Network.Error.2026.mkv", isfile=True)
    meta_err.type = MediaType.MOVIE
    assert module.recognize_media(meta=meta_err) is None
    err_calls_1 = fake_tmdb_err.match.call_count + fake_tmdb_err.match_multi.call_count
    assert err_calls_1 >= 1
    assert module.recognize_media(meta=meta_err) is None
    assert fake_tmdb_err.match.call_count + fake_tmdb_err.match_multi.call_count > err_calls_1

    # 异步识别同样按确认空结果写入短 TTL 负缓存
    fake_async_tmdb = MagicMock()
    fake_async_tmdb.async_match = AsyncMock(return_value={})
    fake_async_tmdb.async_match_multi = AsyncMock(return_value={})
    module._tmdb = fake_async_tmdb  # noqa: SLF001
    meta_async = MetaVideo("Async.Unknown.Noise.2026.mkv", isfile=True)
    meta_async.type = MediaType.MOVIE
    assert asyncio.run(module.async_recognize_media(meta=meta_async)) is None
    async_calls = fake_async_tmdb.async_match.call_count + fake_async_tmdb.async_match_multi.call_count
    assert async_calls >= 1
    assert asyncio.run(module.async_recognize_media(meta=meta_async)) is None
    assert fake_async_tmdb.async_match.call_count + fake_async_tmdb.async_match_multi.call_count == async_calls
    module.cache.clear()


def test_negative_cache_entries_do_not_dirty_or_trigger_disk_save():
    """
    新增负识别缓存条目（id=0）只驻留内存/Redis，不应污染 _expires_at 或触发全量 pickle 落盘；
    覆盖已有正缓存条目时仍应标脏并在落盘时剔除旧正缓存。
    """
    from app.domain.meta.metavideo import MetaVideo
    from app.modules.themoviedb.cache import TmdbCache
    from app.schemas.types import MediaType

    cache = TmdbCache()
    cache.clear()

    positive_meta = MetaVideo("Valid.Show.2026.S01E01.1080p.mkv", isfile=True)
    positive_meta.type = MediaType.TV
    cache.update(
        positive_meta,
        {
            "id": 999001,
            "media_type": MediaType.TV,
            "name": "Valid Show",
            "first_air_date": "2026-01-01",
            "poster_path": "/p.jpg",
            "backdrop_path": "/b.jpg",
        },
    )
    cache.save(force=True)
    assert cache._dirty is False  # noqa: SLF001

    # 新增负缓存条目：不应标脏、不应触发全量 pickle 落盘
    negative_meta = MetaVideo("Pure.Noise.2026.1080p.mkv", isfile=True)
    negative_meta.type = MediaType.MOVIE
    cache.update(negative_meta, {})
    assert cache.get(negative_meta) == {"id": 0}
    assert cache._dirty is False  # noqa: SLF001
    if cache._file_cache is not None:  # noqa: SLF001
        with patch.object(cache._file_cache, "set", wraps=cache._file_cache.set) as spy_set:  # noqa: SLF001
            cache.save()
            assert spy_set.call_count == 0

    # 用负缓存覆盖已有正缓存时，必须标脏以同步清理磁盘上的旧正缓存
    cache.update(positive_meta, {})
    assert cache._dirty is True  # noqa: SLF001
    cache.clear()

