"""
验证各音乐来源链的固定来源、精确身份和跨来源拒绝。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.chain.acoustid import AcoustIdChain
from app.chain.douban import DoubanChain
from app.chain.listenbrainz import ListenBrainzChain
from app.chain.lyrics import LyricsChain
from app.chain.media import catalog as media_catalog
from app.chain.media.catalog import MediaCatalogOwner
from app.chain.musicbrainz import MusicBrainzChain
from app.chain.theaudiodb import TheAudioDbChain
from app.domain.context import MusicAlbumInfo, MusicArtistInfo, MusicInfo, MusicLyrics
from app.domain.meta.metamusic import MetaMusic
from app.schemas.types import MediaSource


def test_musicbrainz_chain_fixes_source_on_search(monkeypatch) -> None:
    """
    MusicBrainz 来源链应固定请求来源并拒绝跨来源候选。
    """
    chain = MusicBrainzChain()
    run_module = Mock(return_value=[
        MusicInfo(media_source="musicbrainz", media_id="recording-1", title="One"),
        MusicInfo(media_source="theaudiodb", media_id="track-2", title="Two"),
    ])
    monkeypatch.setattr(chain, "run_module", run_module)

    result = chain.search_music(MetaMusic(title="One"), limit=5)

    assert [item.media_id for item in result] == ["recording-1"]
    assert run_module.call_args.kwargs["media_source"] == MediaSource.MusicBrainz


def test_musicbrainz_chain_exposes_artist_lookup_and_alias_search(monkeypatch) -> None:
    """
    艺人查询端口固定 MusicBrainz 来源并校验详情 ID。
    """
    chain = MusicBrainzChain()
    artist = MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-1", name="IU")
    run_module = Mock(side_effect=[artist, [artist], MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="other")])
    monkeypatch.setattr(chain, "run_module", run_module)

    assert chain.lookup_music_artist("artist-1") is artist
    assert chain.search_music_artist_aliases("IU") == [artist]
    assert chain.lookup_music_artist("artist-1") is None
    assert chain.lookup_music_artist("") is None
    assert chain.search_music_artist_aliases("") == []
    assert run_module.call_args_list[0].kwargs == {"media_source": MediaSource.MusicBrainz, "media_id": "artist-1"}
    assert run_module.call_args_list[1].kwargs == {"name": "IU", "media_source": MediaSource.MusicBrainz}


def test_music_artist_canonical_setting_uses_mb_name_without_alias_promotion(monkeypatch) -> None:
    """
    启用规范名整理时保留 MusicBrainz 名称；关闭时继续沿用可信汉字别名。
    """
    info = MusicInfo(artists=["Fujii Kaze"])
    monkeypatch.setattr(
        MediaCatalogOwner,
        "_music_artist_aliases",
        classmethod(lambda _cls, _info, _index: ["藤井風"]),
    )
    monkeypatch.setattr(
        media_catalog,
        "get_chain_runtime_config_snapshot",
        lambda: SimpleNamespace(music_artist_canonical_name=True),
    )
    assert MediaCatalogOwner._simplify_music_artist_names(info) == ["Fujii Kaze"]

    monkeypatch.setattr(
        media_catalog,
        "get_chain_runtime_config_snapshot",
        lambda: SimpleNamespace(music_artist_canonical_name=False),
    )
    assert MediaCatalogOwner._simplify_music_artist_names(info) == ["藤井风"]


def test_media_catalog_owner_builds_artist_normalizer_from_runtime_ports(monkeypatch) -> None:
    """
    只在仓储已注入时构造规范名解析器，并绑定 MusicBrainz 查询端口。
    """
    repository = object()
    source = SimpleNamespace(
        lookup_music_artist=Mock(),
        search_music_artist_aliases=Mock(),
    )
    monkeypatch.setattr(media_catalog, "MusicBrainzChain", lambda: source)
    monkeypatch.setattr(
        media_catalog,
        "get_chain_runtime_config_snapshot",
        lambda: SimpleNamespace(music_artist_name_fallback="latin_then_zh"),
    )

    assert MediaCatalogOwner._music_artist_name_normalizer(SimpleNamespace()) is None
    normalizer = MediaCatalogOwner._music_artist_name_normalizer(
        SimpleNamespace(music_artist_alias_repository=repository),
    )

    assert normalizer is not None
    assert normalizer._repository is repository
    assert normalizer._lookup_artist is source.lookup_music_artist
    assert normalizer._search_artists is source.search_music_artist_aliases
    assert normalizer._name_fallback == "latin_then_zh"


def test_theaudiodb_chain_exposes_only_theaudiodb_results(monkeypatch) -> None:
    """
    TheAudioDB 来源链应仅返回自身来源的标准音乐信息。
    """
    chain = TheAudioDbChain()
    run_module = Mock(return_value=MusicInfo(
        media_source="theaudiodb",
        media_id="track-1",
        title="Track",
    ))
    monkeypatch.setattr(chain, "run_module", run_module)

    result = chain.recognize_music(media_id="track-1")

    assert result and result.media_source == MediaSource.TheAudioDB
    assert run_module.call_args.kwargs["media_source"] == MediaSource.TheAudioDB


def test_musicbrainz_album_rejects_mismatched_identity(monkeypatch) -> None:
    """
    显式专辑 ID 查询不应接受另一身份的详情结果。
    """
    chain = MusicBrainzChain()
    monkeypatch.setattr(chain, "run_module", Mock(return_value=MusicAlbumInfo(
        media_source="musicbrainz",
        media_id="other-album",
        title="Other",
    )))

    assert chain.get_music_album("requested-album") is None


def test_douban_music_discover_fixes_source(monkeypatch) -> None:
    """
    豆瓣音乐发现端口应固定 doubanmusic 而非影视 douban 来源。
    """
    chain = DoubanChain()
    run_module = Mock(return_value=[
        MusicInfo(media_source="doubanmusic", media_id="album-1", title="Album")
    ])
    monkeypatch.setattr(chain, "run_module", run_module)

    result = chain.music_discover(page=2, count=10)

    assert result[0].media_source == MediaSource.DoubanMusic
    assert run_module.call_args.kwargs["media_source"] == MediaSource.DoubanMusic


def test_listenbrainz_chain_translates_page_to_offset(monkeypatch) -> None:
    """
    ListenBrainz 来源链应把页码转换为模块使用的偏移量。
    """
    chain = ListenBrainzChain()
    run_module = Mock(return_value=[
        MusicInfo(media_source="musicbrainz", media_id="recording-1", title="Track")
    ])
    monkeypatch.setattr(chain, "run_module", run_module)

    result = chain.music_chart("this_week", page=3, count=10)

    assert result[0].media_id == "recording-1"
    assert run_module.call_args.kwargs["offset"] == 20


def test_acoustid_chain_normalizes_fingerprint_result(monkeypatch) -> None:
    """
    AcoustID 来源链应把指纹结果规范化为 Recording ID 文本。
    """
    chain = AcoustIdChain()
    run_module = Mock(return_value="  recording-1  ")
    monkeypatch.setattr(chain, "run_module", run_module)

    result = chain.identify_music_by_fingerprint(Path("track.flac"))

    assert result == "recording-1"


def test_lyrics_chain_converts_dictionary_result(monkeypatch) -> None:
    """
    通用歌词链应把来源返回的字典转换为标准歌词对象。
    """
    chain = LyricsChain()
    monkeypatch.setattr(chain, "run_module", Mock(return_value={
        "provider": "lrclib",
        "provider_id": "1",
        "synced_lyrics": "[00:01] Track",
    }))

    result = chain.get_music_lyrics(MetaMusic(title="Track", artists=["Artist"]))

    assert isinstance(result, MusicLyrics)
    assert result.extension == ".lrc"


def test_async_source_ports_use_async_dispatch(monkeypatch) -> None:
    """
    来源链异步端口应通过 async_run_module 分发模块能力。
    """
    chain = MusicBrainzChain()
    async_run_module = AsyncMock(return_value=MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="Track",
    ))
    monkeypatch.setattr(chain, "async_run_module", async_run_module)

    result = asyncio.run(chain.async_recognize_music(media_id="recording-1"))

    assert result and result.media_id == "recording-1"
    async_run_module.assert_awaited_once()
