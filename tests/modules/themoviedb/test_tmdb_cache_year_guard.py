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


def test_update_caches_tv_result_when_target_season_air_year_matches():
    """
    剧集按目标季首播年份命名时，即使整剧首播年份更早也应正常写入缓存并清除负缓存。
    """
    meta = SimpleNamespace(
        type=MediaType.TV,
        year="2022",
        begin_season=4,
        name="Stranger Things",
        media_source=None,
        media_id=None,
    )
    cache = _build_cache()
    key = f"[电视剧][{settings.TMDB_LOCALE}]Stranger Things-2022-4"
    cache._negative.set(key, {"id": 0})
    info = {
        "id": 66732,
        "media_type": MediaType.TV,
        "name": "怪奇物语",
        "first_air_date": "2016-07-15",
        "seasons": [
            {"season_number": 1, "air_date": "2016-07-15"},
            {"season_number": 4, "air_date": "2022-05-27"},
        ],
    }

    cache.update(meta, info)

    assert cache._cache.data[key]["id"] == 66732
    assert key not in cache._negative.data


def test_update_caches_tv_special_season_zero_when_air_year_matches():
    """
    特别篇（begin_season=0）首播年份匹配时不应因 0 为假值而被跳过校验。
    """
    meta = SimpleNamespace(
        type=MediaType.TV,
        year="2023",
        begin_season=0,
        name="Stranger Things",
        media_source=None,
        media_id=None,
    )
    cache = _build_cache()
    key = f"[电视剧][{settings.TMDB_LOCALE}]Stranger Things-2023-0"
    info = {
        "id": 66732,
        "media_type": MediaType.TV,
        "name": "怪奇物语",
        "first_air_date": "2016-07-15",
        "seasons": [
            {"season_number": 0, "air_date": "2023-11-06"},
            {"season_number": 1, "air_date": "2016-07-15"},
        ],
    }

    cache.update(meta, info)

    assert cache._cache.data[key]["id"] == 66732


def test_update_skips_tv_result_when_target_season_air_year_mismatches_and_clears_negative():
    """
    目标季首播年份与元数据年份不符时仍拒绝写入正缓存，同时清除同键陈旧负缓存。
    """
    meta = SimpleNamespace(
        type=MediaType.TV,
        year="2026",
        begin_season=2,
        name="Hello Life",
        media_source=None,
        media_id=None,
    )
    cache = _build_cache()
    key = f"[电视剧][{settings.TMDB_LOCALE}]Hello Life-2026-2"
    cache._negative.set(key, {"id": 0})
    info = {
        "id": 112774,
        "media_type": MediaType.TV,
        "name": "你好生活",
        "first_air_date": "2019-01-05",
        "seasons": [
            {"season_number": 1, "air_date": "2019-01-05"},
            {"season_number": 2, "air_date": "2020-11-04"},
        ],
    }

    cache.update(meta, info)

    assert cache._cache.data == {}
    assert key not in cache._negative.data


def test_update_skips_movie_year_mismatch_and_clears_stale_negative_cache():
    """
    电影年份不符时不误用剧集季年份逻辑、拒绝写入正缓存，并清除陈旧负缓存。
    """
    meta = SimpleNamespace(
        type=MediaType.MOVIE,
        year="2025",
        begin_season=None,
        name="Example Movie",
        media_source=None,
        media_id=None,
    )
    cache = _build_cache()
    key = f"[电影][{settings.TMDB_LOCALE}]Example Movie-2025-None"
    cache._negative.set(key, {"id": 0})
    info = {
        "id": 9999,
        "media_type": MediaType.MOVIE,
        "title": "示例电影",
        "release_date": "2020-05-01",
    }

    cache.update(meta, info)

    assert cache._cache.data == {}
    assert key not in cache._negative.data


def test_get_evicts_stale_year_conflicted_name_cache_entry():
    """
    旧版本残留的年份不符正缓存必须在读取时被剔除并标脏，避免续集持续命中前作。
    """
    meta = SimpleNamespace(
        type=MediaType.TV,
        year="2026",
        begin_season=None,
        name="第二个信号",
        media_source=None,
        media_id=None,
    )
    key = f"[电视剧][{settings.TMDB_LOCALE}]第二个信号-2026-None"
    cache = _build_cache({
        key: {
            "id": 64840,
            "type": MediaType.TV,
            "year": "2016",
            "title": "信号",
        }
    })
    cache._expires_at[key] = 9999999999

    assert cache.get(meta) == {}
    assert key not in cache._cache.data
    assert key not in cache._expires_at
    assert cache._dirty is True


def test_get_keeps_verified_tv_season_year_and_explicit_id_cache_entries():
    """
    按目标季首播年份写入的剧集缓存、显式 TMDB 标识缓存与无年份缓存读取时均应正常命中。
    """
    season_meta = SimpleNamespace(
        type=MediaType.TV,
        year="2022",
        begin_season=4,
        name="Stranger Things",
        media_source=None,
        media_id=None,
    )
    cache = _build_cache()
    info = {
        "id": 66732,
        "media_type": MediaType.TV,
        "name": "怪奇物语",
        "first_air_date": "2016-07-15",
        "seasons": [
            {"season_number": 1, "air_date": "2016-07-15"},
            {"season_number": 4, "air_date": "2022-05-27"},
        ],
    }
    cache.update(season_meta, info)

    hit = cache.get(season_meta)
    assert hit["id"] == 66732
    assert hit["season_year"] == "2022"

    # 未携带 season_year 的旧版错年季缓存仍会被剔除
    stale_season_meta = SimpleNamespace(
        type=MediaType.TV,
        year="2026",
        begin_season=2,
        name="Hello Life",
        media_source=None,
        media_id=None,
    )
    stale_key = f"[电视剧][{settings.TMDB_LOCALE}]Hello Life-2026-2"
    cache._cache.set(stale_key, {"id": 112774, "type": MediaType.TV, "year": "2019", "title": "你好生活"})
    assert cache.get(stale_season_meta) == {}

    # 显式 TMDB 标识与缺少元年份的条目不受年份拦截
    explicit_meta = _build_tmdb_id_meta(year="2026")
    cache.update(explicit_meta, _tv_info(release_year="2019"))
    assert cache.get(explicit_meta)["id"] == 112774

    undated_meta = _build_name_meta(year=None)
    cache.update(undated_meta, _tv_info(release_year="2019"))
    assert cache.get(undated_meta)["id"] == 112774
