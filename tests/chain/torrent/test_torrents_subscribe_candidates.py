"""
验证种子推送与订阅候选的匹配规则。
"""

import pickle
from types import SimpleNamespace
from unittest.mock import Mock

from app.chain import torrents as torrents_module
from app.chain.torrents import TorrentsChain
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.schemas.types import MediaSource, MediaType


class _MetaWithDefaultSeasonList:
    """
    模拟标题未声明季号但属性给出缺省第一季的旧解析结果。
    """

    title = "测试剧 E05"
    name = "测试剧"
    type = MediaType.TV
    media_source = MediaSource.TMDB
    media_id = "100"
    begin_season = None
    end_season = None

    @property
    def season_list(self):
        """
        模拟没有显式季信息却默认返回第一季的解析结果。
        """
        return [1]


def _chain() -> TorrentsChain:
    """
    构造不触发外部依赖初始化的种子链实例。
    """
    return object.__new__(TorrentsChain)


def _use_cache(monkeypatch, cache: dict) -> None:
    """
    以同一对象提供影视缓存、音乐缓存为空；摘要为空时每次读取都重建候选索引。
    """
    monkeypatch.setattr(TorrentsChain, "_candidate_memo", None)
    monkeypatch.setattr(
        TorrentsChain, "_load_snapshot",
        lambda self, filename, previous=None: SimpleNamespace(
            cache=cache if filename == TorrentsChain._rss_file else {}, digest=None),
    )


def _subscribe(**kwargs):
    """
    提供默认影视订阅，可按用例覆盖目标身份和季号。
    """
    defaults = {
        "media_source": MediaSource.TMDB,
        "media_id": "100",
        "season": 1,
        "name": "测试剧",
        "type": MediaType.TV.value,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _ctx(
        title: str = "测试剧 S01E05",
        *,
        media_source: MediaSource = MediaSource.TMDB,
        media_id: str = "100",
        meta_media_source: MediaSource = None,
        meta_media_id: str = None,
        meta_type=MediaType.TV,
        media_season: int = None,
        begin_season: int = 1,
        end_season: int = None,
) -> Context:
    """
    构造带可独立设置的标题元数据和已识别媒体信息的候选。
    """
    return Context(
        meta_info=SimpleNamespace(
            title=title,
            name="测试剧",
            type=meta_type,
            media_source=meta_media_source,
            media_id=meta_media_id,
            begin_season=begin_season,
            end_season=end_season,
            begin_episode=5,
            episode_list=[5],
        ),
        media_info=MediaInfo(
            type=MediaType.TV,
            media_source=media_source,
            media_id=media_id,
            season=media_season,
        ),
        torrent_info=TorrentInfo(title=title),
        resource_source="rss",
        match_source=str(media_source) if media_source and media_id else "unknown",
        candidate_recognized=bool(media_source and media_id),
        media_info_is_target=False,
    )


def test_cache_candidates_return_deep_copies(monkeypatch):
    """
    缓存候选返回独立深拷贝，后续识别修改不得污染原始缓存。
    """
    source = _ctx()
    _use_cache(monkeypatch, {"site": [source]})

    result = _chain().get_subscribe_cache_candidates(_subscribe(), stype="rss")
    result[0].meta_info.title = "changed"
    result[0].media_info.media_id = "999"

    assert result[0] is not source
    assert result[0].meta_info is not source.meta_info
    assert result[0].media_info is not source.media_info
    assert source.meta_info.title == "测试剧 S01E05"
    assert source.media_info.media_id == "100"


def test_cache_candidates_reject_season_conflict(monkeypatch):
    """
    候选明确声明的季与订阅目标冲突时，将其排除。
    """
    source = _ctx(media_season=2, begin_season=2)
    _use_cache(monkeypatch, {"site": [source]})

    assert _chain().get_subscribe_cache_candidates(_subscribe(), stype="rss") == []


def test_cache_candidates_keep_multi_season_candidate_covering_target(monkeypatch):
    """
    多季候选覆盖目标季时保留候选及其识别来源。
    """
    source = _ctx(media_season=None, begin_season=1, end_season=2)
    _use_cache(monkeypatch, {"site": [source]})

    result = _chain().get_subscribe_cache_candidates(_subscribe(), stype="rss")

    assert len(result) == 1
    assert result[0].match_source == "themoviedb"


def test_cache_candidates_keep_multi_season_candidate_when_media_season_is_range_start(monkeypatch):
    """
    识别媒体的季仅表示合集起始季时，仍保留覆盖后续目标季的候选。
    """
    source = _ctx(media_season=1, begin_season=1, end_season=2)
    _use_cache(monkeypatch, {"site": [source]})

    result = _chain().get_subscribe_cache_candidates(_subscribe(season=2), stype="rss")

    assert len(result) == 1
    assert result[0].match_source == "themoviedb"


def test_cache_candidates_ignore_default_meta_season_list_when_no_explicit_meta_season(monkeypatch):
    """
    没有显式季信息时忽略元数据默认季列表，避免误判季冲突。
    """
    source = _ctx(media_season=2, begin_season=None)
    source.meta_info = _MetaWithDefaultSeasonList()
    _use_cache(monkeypatch, {"site": [source]})

    result = _chain().get_subscribe_cache_candidates(_subscribe(season=2), stype="rss")

    assert len(result) == 1
    assert result[0].match_source == "themoviedb"


def test_title_fallback_requires_explicit_flag(monkeypatch):
    """
    标题匹配仅在显式允许时启用，默认不作为身份匹配的替代。
    """
    source = _ctx(media_source=None, media_id=None)
    _use_cache(monkeypatch, {"site": [source]})

    assert _chain().get_subscribe_cache_candidates(_subscribe(), stype="rss") == []


def test_title_fallback_is_diagnostic_only_and_uses_target_media(monkeypatch):
    """
    标题回退只记录诊断匹配，并使用订阅目标媒体身份。
    """
    source = _ctx(media_source=None, media_id=None)
    _use_cache(monkeypatch, {"site": [source]})

    result = _chain().get_subscribe_cache_candidates(
        _subscribe(media_source=MediaSource.Douban, media_id="200"),
        stype="rss",
        allow_title_match=True,
    )

    assert len(result) == 1
    assert result[0].match_source == "title"
    assert result[0].candidate_recognized is False
    assert result[0].media_info_is_target is True
    assert result[0].media_info.media_source == MediaSource.Douban
    assert result[0].media_info.media_id == "200"
    assert source.media_info.media_id is None


def test_title_fallback_rejects_meta_type_conflict(monkeypatch):
    """
    标题相同但元数据类型与订阅目标冲突时，不接受回退候选。
    """
    source = _ctx(media_source=None, media_id=None, meta_type=MediaType.MOVIE)
    source.media_info.type = None
    _use_cache(monkeypatch, {"site": [source]})

    assert _chain().get_subscribe_cache_candidates(
        _subscribe(),
        stype="rss",
        allow_title_match=True,
    ) == []


def test_title_fallback_rejects_explicit_conflicting_identity(monkeypatch):
    """
    候选已有明确且不同的媒体身份时，标题回退不能覆盖该冲突。
    """
    source = _ctx(media_id="999")
    source.match_source = "themoviedb"
    _use_cache(monkeypatch, {"site": [source]})

    assert _chain().get_subscribe_cache_candidates(
        _subscribe(),
        stype="rss",
        allow_title_match=True,
    ) == []


def test_title_fallback_rejects_meta_explicit_conflicting_identity(monkeypatch):
    """
    原始元数据带有明确身份冲突时，同样拒绝标题回退。
    """
    source = _ctx(
        media_source=None,
        media_id=None,
        meta_media_source=MediaSource.TMDB,
        meta_media_id="999",
    )
    _use_cache(monkeypatch, {"site": [source]})

    assert _chain().get_subscribe_cache_candidates(
        _subscribe(),
        stype="rss",
        allow_title_match=True,
    ) == []


def _stored_chain(monkeypatch, storage: dict[str, bytes]) -> tuple[TorrentsChain, Mock]:
    """
    以真实快照字节提供缓存，并统计种子链解析外层目录的次数。
    """
    chain = _chain()
    chain.filecache = SimpleNamespace(get=storage.get)
    decodes = Mock(wraps=chain._decode_site_directory)
    monkeypatch.setattr(chain, "_decode_site_directory", decodes)
    monkeypatch.setattr(TorrentsChain, "_candidate_memo", None)
    return chain, decodes


def _stored_ctx(index: int, media_id: str) -> Context:
    """
    构造指定集数与媒体 ID 的可序列化候选。
    """
    return _ctx(f"测试剧 S01E{index:02d}", media_id=media_id)


def test_cache_candidates_decode_snapshot_once_for_many_subscriptions(monkeypatch):
    """
    缓存内容未变化时，逐个订阅读取候选只整包反序列化一次，结果与逐次读取一致。
    """
    storage = {"__rss_cache__": pickle.dumps({
        "site-a": [_stored_ctx(index, str(100 + index % 4)) for index in range(8)],
        "site-b": [_stored_ctx(index, str(100 + index % 4)) for index in range(8, 12)],
    })}
    chain, decodes = _stored_chain(monkeypatch, storage)

    results = [chain.get_subscribe_cache_candidates(_subscribe(media_id=str(100 + index % 4)), stype="rss")
               for index in range(20)]

    assert decodes.call_count == 1
    assert [len(result) for result in results] == [3] * 20
    results[0][0].media_info.media_id = "999"
    assert chain.get_subscribe_cache_candidates(_subscribe(media_id="100"), stype="rss")[0].media_info.media_id == "100"
    assert decodes.call_count == 1


def test_cache_candidates_reload_when_snapshot_content_changes(monkeypatch):
    """
    并行刷新写入新快照后立即重新反序列化，不复用旧候选；缓存模式不同也不复用。
    """
    storage = {"__rss_cache__": pickle.dumps({"site": [_stored_ctx(1, "100")]})}
    chain, decodes = _stored_chain(monkeypatch, storage)
    assert len(chain.get_subscribe_cache_candidates(_subscribe(), stype="rss")) == 1

    storage["__rss_cache__"] = pickle.dumps({"site": [_stored_ctx(1, "100"), _stored_ctx(2, "100")]})
    assert len(chain.get_subscribe_cache_candidates(_subscribe(), stype="rss")) == 2
    assert decodes.call_count == 2

    assert chain.get_subscribe_cache_candidates(_subscribe(), stype="spider") == []
    del storage["__rss_cache__"]
    assert chain.get_subscribe_cache_candidates(_subscribe(), stype="rss") == []
    assert decodes.call_count == 2


def test_cache_candidates_reuse_unchanged_site_and_decode_only_possible_matches(monkeypatch):
    """
    另一个站点写入后，保留已存在的站点索引，查询仅解码可能命中的站点。
    """
    storage: dict[str, bytes] = {}
    chain, _ = _stored_chain(monkeypatch, storage)
    filename = TorrentsChain._rss_file
    sites = {"site-a": [_stored_ctx(1, "100")], "site-b": [_stored_ctx(2, "101")]}
    storage[filename] = chain._encode_cache(filename, sites)
    decode_site = Mock(wraps=chain._decode_site)
    monkeypatch.setattr(chain, "_decode_site", decode_site)

    assert len(chain.get_subscribe_cache_candidates(_subscribe(), stype="rss")) == 1
    decode_site.reset_mock()
    assert len(chain.get_subscribe_cache_candidates(_subscribe(), stype="rss")) == 1
    assert [call.args[1] for call in decode_site.call_args_list] == ["site-a"]

    decode_site.reset_mock()
    sites["site-b"].append(_stored_ctx(3, "999"))
    storage[filename] = chain._encode_cache(filename, sites)
    assert len(chain.get_subscribe_cache_candidates(_subscribe(), stype="rss")) == 1
    # 新 Rust 扩展可直接复用变更站点的身份位置，旧扩展继续走完整旧路径。
    changed_entry = chain._decode_site_directory(storage[filename])["site-b"]
    expected_sites = ["site-a"] if isinstance(changed_entry, tuple) else ["site-b", "site-a"]
    assert [call.args[1] for call in decode_site.call_args_list] == expected_sites


def test_cache_candidates_keep_combined_site_order_with_title_fallback(monkeypatch):
    """
    压缩索引按原站点顺序合并影视与音乐，身份命中和标题兜底保持原条目次序。
    """
    storage: dict[str, bytes] = {}
    chain, _ = _stored_chain(monkeypatch, storage)
    monkeypatch.setattr(torrents_module, "music_enabled", lambda: True)
    video_file, music_file = chain.cache_files("rss")
    storage[video_file] = chain._encode_cache(video_file, {
        "site-a": [None, _ctx("测试剧 标题命中", media_source=None, media_id=None), _stored_ctx(1, "100")],
        "site-b": [_stored_ctx(2, "100")],
    })
    storage[music_file] = chain._encode_cache(music_file, {
        "site-c": [_stored_ctx(3, "100")], "site-a": [_stored_ctx(4, "100")],
    })
    result = chain.get_subscribe_cache_candidates(_subscribe(), stype="rss", allow_title_match=True)

    assert [context.torrent_info.title for context in result] == [
        "测试剧 标题命中", "测试剧 S01E01", "测试剧 S01E04", "测试剧 S01E02", "测试剧 S01E03",
    ]
    assert result[0].match_source == "title"
