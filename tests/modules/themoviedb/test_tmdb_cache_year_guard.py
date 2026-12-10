"""
验证TMDB 识别缓存拒绝写入年份不符的名称识别结果。
"""

from types import SimpleNamespace

from app.modules.themoviedb.cache import TmdbCache
from app.runtime.config import settings
from app.schemas.types import MediaSource, MediaType


class _MemoryCacheStub:
    """
    TMDB 识别缓存测试用的最小内存后端。
    """

    def __init__(self, data: dict = None):
        """
        使用给定字典初始化测试缓存。
        """
        self.data = data if data is not None else {}
        self.ttls = {}

    def get(self, key: str):
        """
        读取指定缓存条目。
        """
        return self.data.get(key)

    def set(self, key: str, value, ttl=None):
        """
        写入缓存条目并记录使用的 TTL。
        """
        self.data[key] = value
        self.ttls[key] = ttl

    def delete(self, key: str):
        """
        删除缓存条目。
        """
        self.data.pop(key, None)

    def items(self):
        """
        返回全部缓存条目。
        """
        return self.data.items()

    @staticmethod
    def is_redis() -> bool:
        """
        测试后端不是 Redis。
        """
        return False


def _build_cache(data: dict = None) -> TmdbCache:
    """
    构造绕过单例初始化的 TMDB 缓存实例。
    """
    cache = object.__new__(TmdbCache)
    cache._cache = _MemoryCacheStub(data)
    cache._negative = _MemoryCacheStub()
    cache.ttl = 43200
    cache._expires_at = {}
    cache._dirty = False
    cache.save = lambda force=False: None
    return cache


def _build_name_meta(year="2026") -> SimpleNamespace:
    """
    构造按名称识别、未指定 tmdbid 的元数据。
    """
    return SimpleNamespace(type=MediaType.TV, year=year, begin_season=2,
                           name="Hello Life", media_source=None, media_id=None)


def _build_tmdb_id_meta(year="2026") -> SimpleNamespace:
    """
    构造显式指定 TMDB 标识的元数据。
    """
    return SimpleNamespace(type=MediaType.TV, year=year, begin_season=2,
                           name="Hello Life", media_source=MediaSource.TMDB,
                           media_id="343957")


def _tv_info(release_year="2019", tmdb_id=112774) -> dict:
    """
    构造一部年份与元数据不符的电视剧识别结果。
    """
    return {"id": tmdb_id, "media_type": MediaType.TV, "name": "你好生活",
            "first_air_date": f"{release_year}-01-05"}


def test_update_skips_name_result_from_a_different_year():
    """
    名称识别只能回退到年份不符的备选时，不把这次误判写进缓存。
    """
    meta = _build_name_meta()
    cache = _build_cache()

    cache.update(meta, _tv_info())

    assert cache._cache.data == {}
    assert cache._expires_at == {}


def test_update_caches_name_result_with_matching_year():
    """
    年份相符的名称识别结果照常写入缓存。
    """
    meta = _build_name_meta()
    cache = _build_cache()

    cache.update(meta, _tv_info(release_year="2026", tmdb_id=343957))

    key = f"[电视剧][{settings.TMDB_LOCALE}]Hello Life-2026-2"
    assert cache._cache.data[key]["id"] == 343957


def test_update_caches_name_result_without_meta_year():
    """
    元数据没有年份时无从比较，识别结果照常写入缓存。
    """
    meta = _build_name_meta(year=None)
    cache = _build_cache()

    cache.update(meta, _tv_info(release_year="2019"))

    assert list(cache._cache.data.values())[0]["id"] == 112774


def test_update_keeps_explicit_tmdb_id_result_with_mismatched_year():
    """
    显式 tmdbid 的识别结果以标识为准，年份不符不影响写入缓存。
    """
    meta = _build_tmdb_id_meta()
    cache = _build_cache()

    cache.update(meta, _tv_info(release_year="2019"))

    key = f"[电视剧][{settings.TMDB_LOCALE}]343957-2026-2"
    assert cache._cache.data[key]["id"] == 112774
