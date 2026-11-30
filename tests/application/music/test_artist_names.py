"""
艺人规范名解析的精确匹配、批次缓存和合辑回退测试。
"""

from collections.abc import Sequence

from app.application.music.artistnames import (
    MusicArtistAliasInfo,
    MusicArtistAliasRecord,
    MusicArtistNameNormalizer,
    split_music_artist_credit,
)
from app.domain.context import MusicArtistInfo, MusicInfo
from app.schemas.types import MediaSource


class _ArtistAliasRepository:
    """
    记录规范名解析对持久化艺人映射仓储的访问。
    """

    def __init__(self) -> None:
        """
        初始化空映射和调用记录。
        """
        self.by_id: dict[str, list[MusicArtistAliasRecord]] = {}
        self.by_name: dict[str, list[MusicArtistAliasRecord]] = {}
        self.saved: list[tuple[str, str, list[str]]] = []
        self.saved_aliases: list[list[MusicArtistAliasInfo]] = []

    def find_by_artist_id(self, artist_id: str) -> list[MusicArtistAliasRecord]:
        """
        返回指定 ID 的持久化映射。
        """
        return self.by_id.get(artist_id, [])

    def find_by_alias_key(self, alias_key: str) -> list[MusicArtistAliasRecord]:
        """
        返回指定名称键的持久化映射。
        """
        return self.by_name.get(alias_key, [])

    def save_artist(
        self,
        artist_id: str,
        canonical_name: str,
        names: list[str],
        aliases: Sequence[MusicArtistAliasInfo] = (),
    ) -> None:
        """
        记录服务请求保存的艺人信息。
        """
        self.saved.append((artist_id, canonical_name, names))
        self.saved_aliases.append(list(aliases))


def test_music_artist_credit_split_preserves_supported_artist_boundaries():
    """
    支持常用中英文连接词并保留每位艺人的原始署名。
    """
    assert split_music_artist_credit("藤井風 feat. UMI / IU、YUQI") == ["藤井風", "UMI", "IU", "YUQI"]


def test_music_artist_name_normalizer_uses_id_and_keeps_only_primary_album_artist():
    """
    MusicBrainz ID 直查规范名，专辑艺人回写首位规范艺人且不篡改输入。
    """
    repository = _ArtistAliasRepository()
    calls: list[str] = []

    def lookup_artist(artist_id: str) -> MusicArtistInfo:
        """
        模拟精确 ID 命中的 MusicBrainz Artist 详情。
        """
        calls.append(artist_id)
        return MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id=artist_id, name="Fujii Kaze")

    original = MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="release",
        artist_ids=["artist-1", "artist-2"],
        artists=["藤井風", "UMI"],
        album_artist="藤井風 / UMI",
    )
    normalizer = MusicArtistNameNormalizer(
        repository,
        lookup_artist,
        lambda _name: [],
        lambda _message: None,
    )

    result = normalizer.normalize(original)

    assert result.artists == ["Fujii Kaze", "Fujii Kaze"]
    assert result.album_artist == "Fujii Kaze"
    assert original.artists == ["藤井風", "UMI"]
    assert original.album_artist == "藤井風 / UMI"
    assert calls == ["artist-1", "artist-2"]
    assert len(repository.saved) == 2


def test_music_artist_name_normalizer_requires_one_exact_alias_match():
    """
    名称查询只接受唯一精确名称/别名匹配，并把源署名存入持久映射。
    """
    repository = _ArtistAliasRepository()
    queries: list[str] = []

    def search_artists(name: str) -> list[MusicArtistInfo]:
        """
        返回含精确别名的唯一候选。
        """
        queries.append(name)
        return [
            MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-1", name="IU", aliases=["아이유"])
        ]

    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        search_artists,
        lambda _message: None,
    )
    result = normalizer.normalize(MusicInfo(artists=["아이유"]))

    assert result.artists == ["IU"]
    assert result.album_artist == "IU"
    assert queries == ["아이유"]
    assert repository.saved == [("artist-1", "IU", ["아이유"])]


def test_music_artist_name_normalizer_collapses_space_joined_aliases_for_one_artist():
    """
    豆瓣将同一艺人的多个名字挤在空格字段时，仅同一 MB 身份的别名才会折叠。
    """
    repository = _ArtistAliasRepository()
    queries: list[str] = []
    artist = MusicArtistInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="artist-iu",
        name="IU",
        aliases=["李知恩", "아이유"],
    )

    def search_artists(name: str) -> list[MusicArtistInfo]:
        """
        MusicBrainz 仅为完整别名提供候选，不匹配组合字符串。
        """
        queries.append(name)
        return [artist] if name in {"李知恩", "IU", "아이유"} else []

    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        search_artists,
        lambda _message: None,
    )

    result = normalizer.normalize(MusicInfo(artists=["李知恩 IU 아이유 IU"], album_artist="李知恩 IU 아이유 IU"))

    assert result.artists == ["IU"]
    assert result.album_artist == "IU"
    assert queries == ["李知恩 IU 아이유 IU", "李知恩", "IU", "아이유"]
    assert any(names == ["李知恩 IU 아이유 IU"] for _, _, names in repository.saved)


def test_music_artist_name_normalizer_preserves_space_joined_different_artists():
    """
    空格分隔的名称指向不同艺人时不把来源署名强行折叠或截断。
    """
    repository = _ArtistAliasRepository()
    artists = {
        "周杰倫": MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-jay",
            name="Jay Chou",
            aliases=["周杰倫"],
        ),
        "UMI": MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-umi",
            name="UMI",
            aliases=[],
        ),
    }

    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        lambda name: [artists[name]] if name in artists else [],
        lambda _message: None,
    )
    name = "周杰倫 UMI"

    result = normalizer.normalize(MusicInfo(artists=[name], album_artist=name))

    assert result.artists == [name]
    assert result.album_artist == name


def test_music_artist_name_normalizer_splits_multi_artist_credits_for_lookup():
    """
    无法精确匹配的拼接署名按连接符拆开，艺人列表完整而专辑艺人取主艺人。
    """
    repository = _ArtistAliasRepository()
    queries: list[str] = []
    artists = {
        "周杰倫": MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-1",
            name="Jay Chou",
            aliases=["周杰倫"],
        ),
        "UMI": MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-2",
            name="Umi",
            aliases=["UMI"],
        ),
    }

    def search_artists(name: str) -> list[MusicArtistInfo]:
        """
        仅为两个独立署名提供精确 MusicBrainz 候选。
        """
        queries.append(name)
        candidate = artists.get(name)
        return [candidate] if candidate else []

    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        search_artists,
        lambda _message: None,
    )

    result = normalizer.normalize(MusicInfo(artists=["周杰倫 / UMI"], album_artist="周杰倫 / UMI"))

    assert result.artists == ["Jay Chou", "Umi"]
    assert result.album_artist == "Jay Chou"
    assert queries == ["周杰倫 / UMI", "周杰倫", "UMI"]


def test_music_artist_name_normalizer_keeps_unresolved_credit_segments_and_primary():
    """
    无法映射的合作艺人仍拆成独立署名，并以首位署名作为专辑艺人。
    """
    normalizer = MusicArtistNameNormalizer(
        _ArtistAliasRepository(),
        lambda _artist_id: None,
        lambda _name: [],
        lambda _message: None,
    )

    result = normalizer.normalize(MusicInfo(artists=["Unknown A / Unknown B"], album_artist="Unknown A / Unknown B"))

    assert result.artists == ["Unknown A", "Unknown B"]
    assert result.album_artist == "Unknown A"


def test_music_artist_name_normalizer_keeps_ambiguous_alias_and_collective_credits():
    """
    同名艺人有多个 ID 时保留来源名称，合辑署名不会发起查询。
    """
    repository = _ArtistAliasRepository()
    ambiguous = [
        MusicArtistAliasRecord("artist-1", "Alex", "Alex", "alex"),
        MusicArtistAliasRecord("artist-2", "Alex", "Alex", "alex"),
    ]
    repository.by_name["alex"] = ambiguous
    searched: list[str] = []
    warnings: list[str] = []
    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        lambda name: searched.append(name) or [],
        warnings.append,
    )

    result = normalizer.normalize(MusicInfo(artists=["Alex"], album_artist="Various Artists"))

    assert result.artists == ["Alex"]
    assert result.album_artist == "Various Artists"
    assert not searched
    assert warnings == ["艺名存在多个 MusicBrainz 身份，保留原名：Alex"]


def test_music_artist_name_normalizer_bounds_remote_queries_per_batch():
    """
    单次整理达到查询预算后保留余下原名，不再等待 MusicBrainz。
    """
    repository = _ArtistAliasRepository()
    queries: list[str] = []
    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda _artist_id: None,
        lambda name: queries.append(name) or [],
        lambda _message: None,
        max_lookups=2,
    )

    result = normalizer.normalize(MusicInfo(artists=["Artist One", "Artist Two", "Artist Three"]))

    assert result.artists == ["Artist One", "Artist Two", "Artist Three"]
    assert queries == ["Artist One", "Artist Two"]


def test_music_artist_name_normalizer_promotes_preferred_chinese_alias_for_other_scripts():
    """
    非汉字、非拉丁规范名优先采用汉字别名并按 MusicBrainz locale 和类型排序。
    """
    detail = MusicArtistInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="artist-ga-in",
        name="가인",
        raw_data={
            "aliases": [
                {"name": "崔白虎", "locale": "zh", "type": "Artist name", "primary": True},
                {"name": "白虎崔", "locale": "zh-Hans", "type": "Artist name", "primary": False},
                {"name": "Ga In", "locale": "en", "type": "Artist name", "primary": True},
            ]
        },
    )
    normalizer = MusicArtistNameNormalizer(
        _ArtistAliasRepository(),
        lambda _artist_id: detail,
        lambda _name: [detail],
        lambda _message: None,
    )

    result = normalizer.normalize(MusicInfo(artists=["가인"]))

    assert result.artists == ["白虎崔"]
    assert result.album_artist == "白虎崔"


def test_music_artist_name_normalizer_supports_latin_first_and_canonical_only_strategies():
    """
    用户可为其他脚本设置拉丁优先或严格保留 MusicBrainz 规范名。
    """
    artist = MusicArtistInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="artist-park",
        name="박주원",
        raw_data={
            "aliases": [
                {"name": "朴周元", "locale": "zh", "type": "Artist name", "primary": True},
                {"name": "Joo Won Park", "locale": "en", "type": "Artist name", "primary": True},
            ]
        },
    )

    latin_first = MusicArtistNameNormalizer(
        _ArtistAliasRepository(),
        lambda _artist_id: artist,
        lambda _name: [artist],
        lambda _message: None,
        name_fallback="latin_then_zh",
    ).normalize(MusicInfo(artists=["박주원"]))
    canonical_only = MusicArtistNameNormalizer(
        _ArtistAliasRepository(),
        lambda _artist_id: artist,
        lambda _name: [artist],
        lambda _message: None,
        name_fallback="none",
    ).normalize(MusicInfo(artists=["박주원"]))

    assert latin_first.artists == ["Joo Won Park"]
    assert canonical_only.artists == ["박주원"]


def test_music_artist_name_normalizer_prefers_manual_display_name_override_from_cache():
    """
    已保存的人工 display_name 覆盖脚本策略并避免额外 MusicBrainz 请求。
    """
    repository = _ArtistAliasRepository()
    repository.by_id["artist-1"] = [
        MusicArtistAliasRecord(
            "artist-1",
            "가인",
            "가인",
            "가인",
            alias_locale="ko",
            display_name="手工艺人名",
        )
    ]
    lookups: list[str] = []
    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda artist_id: lookups.append(artist_id) or None,
        lambda _name: [],
        lambda _message: None,
    )

    result = normalizer.normalize(
        MusicInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="release-1",
            artist_ids=["artist-1"],
            artists=["가인"],
        )
    )

    assert result.artists == ["手工艺人名"]
    assert lookups == []


def test_music_artist_name_normalizer_uses_confirmed_canonical_when_alias_detail_fails():
    """
    别名详情请求失败时继续使用唯一搜索命中的规范名，不丢弃已确认身份。
    """
    artist = MusicArtistInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="artist-1",
        name="가인",
        aliases=["가인"],
    )
    messages: list[str] = []

    def failed_detail(_artist_id: str) -> None:
        """
        模拟别名详情接口失败。
        """
        raise RuntimeError("MusicBrainz busy")

    normalizer = MusicArtistNameNormalizer(
        _ArtistAliasRepository(),
        failed_detail,
        lambda _name: [artist],
        messages.append,
    )

    result = normalizer.normalize(MusicInfo(artists=["가인"]))

    assert result.artists == ["가인"]
    assert any("沿用已确认的 MusicBrainz 规范名" in item for item in messages)
