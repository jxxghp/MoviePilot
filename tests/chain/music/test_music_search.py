"""
验证音乐搜索的查询回退、来源身份和候选匹配边界。
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.application.subscription.activity import SubscriptionActivityService
from app.application.subscription.contract import SubscriptionSnapshot
from app.chain.search import SearchChain
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.scan import SearchSources
from app.domain.context import MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metamusic import MetaMusic
from app.schemas.types import MediaSource, MediaType, SystemConfigKey


@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
def test_music_search_keeps_searching_after_final_audio_filter(mode):
    """
    首轮名称命中但音质不符时，三条入口均须继续查询艺术家组合词。
    """
    chain = SearchChain()
    chain.runtime_config = replace(chain.runtime_config, search_multiple_name=False)
    target = MusicInfo(music_type="album", title="Test Album", artists=["Test Artist"])
    calls = []

    def batch(**kwargs):
        """
        首轮模拟有损音质，后续组合词返回无损资源。
        """
        calls.append(kwargs["keyword"])
        codec = "MP3" if len(calls) == 1 else "FLAC"
        return [TorrentInfo(title=f"Test Artist - Test Album {codec}", category=MediaType.MUSIC.value)]

    async def stream(**kwargs):
        """
        从同一站点样本生成进度事件。
        """
        yield {"items": batch(**kwargs), "stage": "searching", "value": 100}

    async def async_batch(**kwargs):
        """
        普通异步端口与流式端口读取相同站点样本。
        """
        return batch(**kwargs)

    async def collect():
        """
        调用对应异步入口并返回最终结果。
        """
        params = {"mediainfo": target, "rule_groups": [], "filter_params": {"audio_format": "FLAC"}}
        if mode == "async":
            return await chain._async_process_music(**params)
        events = [event async for event in chain._async_process_music_stream(**params)]
        assert events[-1]["candidate_items"] == 2
        assert events[-1]["match_counts"]["filter_params"] == 1
        return events[-1]["contexts"]

    with (
        patch.object(chain, "_SearchChain__search_all_sites", side_effect=batch),
        patch.object(chain, "_SearchChain__async_search_all_sites", side_effect=async_batch),
        patch.object(chain, "_SearchChain__async_search_all_sites_stream", side_effect=stream),
        patch("app.chain.search.execution.time.sleep"),
        patch("app.chain.search.execution.asyncio.sleep", new=AsyncMock()),
    ):
        results = chain._process_music(target, rule_groups=[], filter_params={"audio_format": "FLAC"}) \
            if mode == "sync" else asyncio.run(collect())
    assert calls == ["Test Album", "Test Artist Test Album"]
    assert len(results) == 1
    assert results[0].meta_info.audio_format == "FLAC"


def test_music_manual_candidates_keep_resource_identity_separate():
    """
    来源署名未经验证时只展示资源自身信息，不能回填成所选单曲。
    """
    chain = SearchChain()
    target = MusicInfo(media_source="musicbrainz", media_id="target", title="晴天", artists=["周杰伦"])
    torrent = TorrentInfo(title="Jay Chou - 晴天 FLAC", category=MediaType.MUSIC.value)
    assert chain._build_music_contexts([torrent], target, rule_groups=[]) == []
    candidate = chain._build_music_contexts([torrent], target, rule_groups=[], include_candidates=True)[0]
    assert candidate.match_reason == "artist_unverified"
    assert candidate.media_info is None
    assert candidate.meta_info.artists == ["Jay Chou"]
    assert candidate.meta_info.media_id is None
    assert candidate.media_info_is_target is False


def test_music_manual_candidates_include_rejected_resources_with_reason():
    """
    显式人工候选搜索应展示自动匹配拒绝的资源，并保留拒绝原因供用户判断。
    """
    chain = SearchChain()
    target = MusicInfo(title="2026 原音精选")
    torrent = TorrentInfo(
        title="VA-2026 The Perfect Sound 原音精選 (香港高級視聽展 SACD)DSF",
        category=MediaType.MUSIC.value,
    )

    assert chain._build_music_contexts([torrent], target, rule_groups=[]) == []
    candidates = chain._build_music_contexts(
        [torrent], target, rule_groups=[], include_candidates=True,
    )

    assert len(candidates) == 1
    assert candidates[0].match_status == "candidate"
    assert candidates[0].match_reason == "title_mismatch"
    assert candidates[0].media_info is None
    assert candidates[0].media_info_is_target is False


@pytest.mark.parametrize("title,status", [
    ("周杰伦 - 晴天 FLAC", "exact"),
    ("周杰伦 - 叶惠美 FLAC", "candidate"),
    ("周杰伦 - 七里香 FLAC", "candidate"),
])
def test_music_manual_candidates_do_not_record_automatic_rejections(title: str, status: str) -> None:
    """
    人工预览保留原有候选身份，新增订阅拒因不能误记正常返回的候选或精确结果。
    """
    target = MusicInfo(title="晴天", artists=["周杰伦"], album="叶惠美")
    torrent = TorrentInfo(title=title, category=MediaType.MUSIC.value)
    service = SubscriptionActivityService(SimpleNamespace(save=Mock()))
    subscribe = SubscriptionSnapshot(id=1, name="晴天", activity_key="manual-music-candidates")
    with service.scope(subscribe, "search", "manual") as activity:
        contexts = SearchChain()._build_music_contexts(
            [torrent], target, rule_groups=[], include_candidates=True,
        )

    assert len(contexts) == 1
    assert contexts[0].match_status == status
    assert contexts[0].media_info_is_target == (status == "exact")
    assert activity.counts["rejected"] == activity.counts["submitted"] == 0


def test_music_description_title_is_available_as_manual_candidate():
    """
    描述中的明确专辑名应进入人工候选，不得绕过默认精确搜索安全边界。
    """
    chain = SearchChain()
    target = MusicInfo(music_type="album", title="再想想", artists=["宋冬野"], year=2026)
    torrent = TorrentInfo(
        title="Song DongYe 2026 AppleLossless Take Another Moment",
        description="Apple Music ALAC 宋冬野 2026 06 29 专辑 再想想",
        category=MediaType.MUSIC.value,
    )
    assert chain._build_music_contexts([torrent], target, rule_groups=[]) == []
    candidates = chain._build_music_contexts(
        [torrent], target, rule_groups=[], include_candidates=True
    )
    assert len(candidates) == 1
    assert candidates[0].match_reason == "artist_unverified"
    assert candidates[0].meta_info.album == "再想想"
    assert candidates[0].media_info is None


@pytest.mark.parametrize("include_candidates", [False, True])
def test_music_stream_counts_rejected_site_results(include_candidates):
    """
    分类和名称不符仍属于站点原始候选，空态应能说明为何没有最终结果。
    """
    chain = SearchChain()
    target = MusicInfo(title="One", artists=["U2"])

    async def batches(**_kwargs):
        """
        返回一条属于其他作品的候选。
        """
        yield {"items": [TorrentInfo(title="U2 - One Tree Hill", category=MediaType.MUSIC.value)]}

    async def collect():
        """
        使用显式关键词把样例限定为一次站点查询。
        """
        return [event async for event in chain._async_process_music_stream(
            target, keyword="One", rule_groups=[], include_candidates=include_candidates,
        )]

    with patch.object(chain, "_SearchChain__async_search_all_sites_stream", side_effect=batches):
        events = asyncio.run(collect())
    assert events[-1]["candidate_items"] == 1
    assert events[-1]["total_items"] == int(include_candidates)
    assert events[-1]["match_counts"] == {"title_mismatch": 1}
    if include_candidates:
        candidate = events[-1]["items"][0]
        assert candidate["match_status"] == "candidate"
        assert candidate["match_reason"] == "title_mismatch"
        assert candidate["media_info"] is None


def test_music_context_builder_keeps_only_music_category():
    """
    精确音乐搜索只应保留明确标记为音乐分类的站点资源。
    """
    chain = SearchChain()
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="Get Lucky",
        artists=["Daft Punk"],
        album="Random Access Memories",
    )
    torrents = [
        TorrentInfo(
            title="Daft Punk - Get Lucky - Random Access Memories FLAC",
            category=MediaType.MUSIC.value,
            site_name="MusicSite",
        ),
        TorrentInfo(
            title="Daft Punk - Discovery FLAC",
            category=MediaType.MUSIC.value,
            site_name="MusicSite",
        ),
        TorrentInfo(
            title="Unrelated Movie",
            category=MediaType.MOVIE.value,
            site_name="VideoSite",
        ),
    ]

    with patch.object(chain, "filter_torrents", side_effect=lambda **kwargs: kwargs["torrent_list"][:1]):
        contexts = chain._build_music_contexts(
            torrents=torrents,
            mediainfo=music,
            rule_groups=["music"],
        )

    assert len(contexts) == 1
    assert contexts[0].media_info is not music
    assert isinstance(contexts[0].meta_info, MetaMusic)
    assert contexts[0].meta_info.media_id is None
    assert contexts[0].meta_info.title == "Get Lucky - Random Access Memories"
    assert contexts[0].media_info.media_id == "recording-1"
    assert contexts[0].torrent_info.category == MediaType.MUSIC.value


def test_music_search_continues_after_unrelated_first_keyword_results():
    """
    首组关键词只命中其它专辑时应继续尝试后续关键词，不能提前返回空结果。
    """
    chain = SearchChain()
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="Get Lucky",
        artists=["Daft Punk"],
        album="Random Access Memories",
    )
    unrelated = TorrentInfo(
        title="Daft Punk - Discovery FLAC",
        category=MediaType.MUSIC.value,
        site_name="MusicSite",
    )
    matched = TorrentInfo(
        title="Daft Punk - Get Lucky FLAC",
        category=MediaType.MUSIC.value,
        site_name="MusicSite",
    )

    with patch.object(
            chain,
            "_SearchChain__search_all_sites",
            side_effect=[[unrelated], [matched]],
    ) as search_sites, patch("app.chain.search.execution.time.sleep"):
        contexts = chain._process_music(music, rule_groups=[])

    assert search_sites.call_count == 2
    assert len(contexts) == 1
    assert contexts[0].torrent_info.title == matched.title


def test_music_search_uses_simplified_keywords_before_original_traditional_keywords():
    """
    媒体信息含繁体时应先请求简体关键词，未命中后再请求繁体原文。
    """
    chain = SearchChain()
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="album-1",
        music_type="album",
        title="永遠是朋友",
        album="永遠是朋友",
        artists=["周華健"],
    )
    matched = TorrentInfo(
        title="周華健 - 永遠是朋友 FLAC",
        category=MediaType.MUSIC.value,
        site_name="MusicSite",
    )

    with patch.object(
            chain,
            "_SearchChain__search_all_sites",
            side_effect=[[], [matched]],
    ) as search_sites, patch("app.chain.search.execution.time.sleep"):
        contexts = chain._process_music(music, rule_groups=[])

    assert [call.kwargs["keyword"] for call in search_sites.call_args_list] == [
        "永远是朋友",
        "永遠是朋友",
    ]
    assert len(contexts) == 1
    assert contexts[0].torrent_info.title == matched.title


def test_music_search_matches_artist_from_resource_description():
    """
    精确音乐搜索应使用副标题中的艺术家，兼容主标题只有曲名的站点。
    """
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="晴天",
        artists=["周杰伦"],
    )
    torrent = TorrentInfo(
        title="晴天 FLAC",
        description="周杰伦 - 叶惠美 2003",
        category=MediaType.MUSIC.value,
    )

    assert SearchChain._matching_music_torrents([torrent], music) == [torrent]


def test_music_stream_reports_site_progress_before_final_results(monkeypatch):
    """
    精确音乐搜索应逐站点输出进度事件，不能等待全部搜索完成后才返回。
    """
    chain = SearchChain()
    chain.runtime_config = replace(
        chain.runtime_config,
        search_multiple_name=False,
    )
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="晴天",
        artists=["周杰伦"],
    )
    unrelated = TorrentInfo(
        title="其他歌手 - 晴天 FLAC",
        category=MediaType.MUSIC.value,
        site_name="Site A",
    )
    matched = TorrentInfo(
        title="周杰伦 - 晴天 FLAC",
        category=MediaType.MUSIC.value,
        site_name="Site B",
    )

    async def search_stream(**_kwargs):
        """
        模拟两个站点依次完成并返回各自候选。
        """
        yield {
            "type": "append",
            "stage": "searching",
            "value": 50,
            "text": "已完成 1 / 2 个请求",
            "items": [unrelated],
            "finished": 1,
            "total": 2,
        }
        yield {
            "type": "append",
            "stage": "searching",
            "value": 100,
            "text": "已完成 2 / 2 个请求",
            "items": [matched],
            "finished": 2,
            "total": 2,
        }

    async def collect_events():
        """
        收集音乐精确搜索流事件。
        """
        return [
            event
            async for event in chain.async_process_stream(
                mediainfo=music,
                sites=[1, 2],
                rule_groups=[],
            )
        ]

    monkeypatch.setattr(
        chain,
        "_SearchChain__async_search_all_sites_stream",
        search_stream,
    )
    monkeypatch.setattr(
        chain,
        "_SearchChain__async_search_all_sites",
        Mock(side_effect=AssertionError("音乐流式搜索不应回退到非流式站点搜索")),
    )

    events = asyncio.run(collect_events())

    assert [event["value"] for event in events[:2]] == [50, 100]
    assert [event["finished"] for event in events[:2]] == [1, 2]
    assert events[-2]["type"] == "replace"
    assert events[-1]["type"] == "done"
    assert events[-1]["total_items"] == 1
    assert events[-1]["items"][0]["torrent_info"]["title"] == matched.title


def test_search_by_id_routes_music_identity_to_recognize_and_process():
    """
    MusicBrainz 精确身份搜索应经统一识别入口识别后进入现有搜索处理链。
    """
    chain = SearchChain()
    music = MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="晴天",
        artists=["周杰伦"],
    )
    expected = [Mock()]
    media_chain = Mock()
    media_chain.recognize_media.return_value = music

    with (
        patch("app.chain.search.media.MediaChain", return_value=media_chain),
        patch.object(chain, "process", return_value=expected) as process,
    ):
        result = chain.search_by_id(
            media_source="musicbrainz",
            media_id="recording-1",
            mtype=MediaType.MUSIC,
            music_type="recording",
            sites=[1],
        )

    assert result == expected
    media_chain.recognize_media.assert_called_once_with(
        media_source=MediaSource.MusicBrainz,
        media_id="recording-1",
        mtype=MediaType.MUSIC,
        music_type="recording",
    )
    process.assert_called_once_with(
        mediainfo=music,
        sites=[1],
        area="title",
        no_exists=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("defaults", "sites", "expected"), [
    ([2], None, [2]), ([2], [], [2]), ([2], [1, 3], [3]),
    (None, None, [2, 3]), ([], None, [2, 3]), ([4], None, []),
])
async def test_music_site_scope_defaults_and_overrides(monkeypatch, defaults, sites, expected):
    """
    同步、流式和手动分页均按音乐能力选站，显式范围优先，失效 ID 不扩展为全站。
    """
    chain = SearchChain()
    catalog = [
        {"id": 1, "category": {"movie": [1]}, "subtitles": True},
        {"id": 2, "media_type": "music"},
        {"id": 3, "category": {"movie": [1], "music": [2]}},
    ]
    config = {SystemConfigKey.IndexerSites: [1], SystemConfigKey.MusicIndexerSites: defaults}
    helper = SimpleNamespace(get_indexers=lambda: catalog, async_get_indexers=AsyncMock(return_value=catalog))
    monkeypatch.setattr("app.chain.search.provider.SitesHelper", lambda: helper)
    monkeypatch.setattr("app.chain.search.provider.get_configured_system_config", lambda: config)
    monkeypatch.setattr(chain, "_prepare_params", lambda **_kwargs: (None, ["歌名"]))
    media = MediaInfo(title="歌名", type=MediaType.MUSIC)
    sources = SearchSources(chain, MediaSearchPlan(media, sites=sites))
    assert list(sources.sites) == [str(item) for item in expected]
    assert [item["id"] for item in await chain._async_indexers(sites, media_type=MediaType.MUSIC)] == expected
    assert chain._sync_indexers(None, media_type=MediaType.TV) == catalog[:1]
    assert await chain._async_indexers(None, subtitles=True) == catalog[:1]


def test_deleted_sites_removed_from_both_search_scopes(monkeypatch):
    """
    删除站点同步清理两个独立范围，保留其他 ID，重置时清空两份配置。
    """
    keys = SystemConfigKey.IndexerSites, SystemConfigKey.MusicIndexerSites
    saved = {keys[0]: [1, 2], keys[1]: [2, 3]}
    config = SimpleNamespace(get=saved.get, set=saved.__setitem__)
    monkeypatch.setattr("app.chain.search.site.get_configured_system_config", lambda: config)
    chain = SearchChain()
    chain.remove_site(SimpleNamespace(event_data={"site_id": 2}))
    assert saved == {keys[0]: [1], keys[1]: [3]}
    chain.remove_site(SimpleNamespace(event_data={"site_id": "*"}))
    assert saved == {keys[0]: [], keys[1]: []}
