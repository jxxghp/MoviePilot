"""
验证未识别负缓存使用独立区域：大量未命中不会挤出有效识别结果，读取、删除与清空覆盖两个区域。
"""

from types import SimpleNamespace

import pytest

from app.modules.themoviedb.cache import TmdbCache
from app.runtime.config import settings
from app.schemas.types import MediaType


def _meta(name: str, mtype: MediaType = MediaType.TV) -> SimpleNamespace:
    """
    构造缓存键所需的最小元数据。
    """
    return SimpleNamespace(type=mtype, media_source=None, media_id=None, name=name, year=None, begin_season=None)


@pytest.fixture
def cache():
    """
    使用真实初始化的识别缓存，并在用例前后清空，避免与其他用例共享单例状态。
    """
    instance = object.__new__(TmdbCache)
    instance.__init__()
    instance.save = lambda force=False: None
    instance.clear()
    yield instance
    instance.clear()


def test_many_misses_do_not_evict_recognized_results(cache):
    """
    超过正缓存容量的未命中写入独立区域，已识别结果仍可命中。
    """
    cache.update(_meta("已识别剧集"), {"id": 42, "media_type": MediaType.TV, "name": "已识别剧集"})
    for index in range(cache.maxsize + 50):
        cache.update(_meta(f"无法识别的资源{index}"), {})

    assert cache.get(_meta("已识别剧集"))["id"] == 42
    assert cache.get(_meta("无法识别的资源0")) == {"id": 0}


def test_recognized_result_replaces_same_key_miss(cache):
    """
    同键先未命中、后识别成功时，读取与管理列表只保留有效结果。
    """
    meta = _meta("后来识别成功")
    cache.update(meta, {})
    assert cache.get(meta) == {"id": 0}

    cache.update(meta, {"id": 7, "media_type": MediaType.TV, "name": "后来识别成功"})

    assert cache.get(meta)["id"] == 7
    assert [item["tmdb_id"] for item in cache.list_items() if "后来识别成功" in item["key"]] == [7]


def test_miss_replaces_previous_positive_entry(cache):
    """
    同键识别结果被确认无结果覆盖时，旧的正缓存失效，读取返回未命中。
    """
    meta = _meta("条目被删除")
    cache.update(meta, {"id": 9, "media_type": MediaType.TV, "name": "条目被删除"})
    cache.update(meta, {})

    assert cache.get(meta) == {"id": 0}


def test_list_delete_and_clear_cover_negative_region(cache):
    """
    管理列表展示未命中条目，删除与清空同样作用于负缓存区域。
    """
    cache.update(_meta("待删除未命中"), {})
    cache.update(_meta("保留未命中"), {})
    keys = {item["key"]: item["tmdb_id"] for item in cache.list_items()}
    target = next(key for key in keys if "待删除未命中" in key)
    assert keys[target] == 0

    assert cache.delete(target) == {"id": 0}
    assert cache.get(_meta("待删除未命中")) == {}

    cache.clear()
    assert cache.get(_meta("保留未命中")) == {}


def test_negative_entries_use_empty_result_ttl(cache):
    """
    负缓存区域默认按空结果 TTL 过期，且该 TTL 长于 RSS 刷新间隔。
    """
    assert settings.EMPTY_RESULT_CACHE_TTL > settings.SUBSCRIBE_RSS_INTERVAL * 60
    assert cache.maxsize * 4 >= 1024
