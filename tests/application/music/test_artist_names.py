"""
艺人规范名解析的精确匹配、批次缓存和合辑回退测试。
"""

from collections.abc import Sequence

import pytest

from app.application.music.artistnames import (
    MusicArtistAliasInfo,
    MusicArtistAliasRecord,
    MusicArtistNameNormalizer,
    music_artist_alias_key,
    split_music_artist_credit,
)
from app.application.music.observation import (
    capture_music_recognition,
    music_request_timeout,
    report_music_recognition,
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


@pytest.fixture
def bracket_artists() -> list[MusicArtistInfo]:
    """
    提供同艺人别名、团体成员关系及无关艺人的离线 MusicBrainz 候选。
    """
    return [
        MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-yuqi",
            name="YUQI",
            aliases=["우기", "宋雨琦"],
            raw_data={"relations": [
                {"type": "member of band", "direction": "forward", "target-type": "artist",
                 "artist": {"id": "artist-idle"}},
            ]},
        ),
        MusicArtistInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="artist-idle",
            name="(G)I-DLE",
            aliases=["(여자)아이들"],
        ),
        MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-adele", name="Adele"),
        MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-jj", name="林俊傑", aliases=["JJ Lin"]),
        MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-iu", name="IU", aliases=["아이유"]),
        MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="artist-acdc", name="AC/DC"),
    ]


def _normalizer_with_candidates(
    candidates: list[MusicArtistInfo], *, max_lookups: int = 5,
) -> tuple[MusicArtistNameNormalizer, _ArtistAliasRepository, list[str]]:
    """
    记录整名及括号候选查询；搜索可返回无关候选，由真实解析器判断精确匹配。

    :param candidates: 搜索和 ID 详情回调使用的离线艺人列表
    :param max_lookups: 当前解析器允许的批次查询次数
    :return: 解析器、记录写入的仓储和搜索署名列表
    """
    repository = _ArtistAliasRepository()
    queries: list[str] = []
    normalizer = MusicArtistNameNormalizer(
        repository,
        lambda artist_id: next((artist for artist in candidates if artist.media_id == artist_id), None),
        lambda name: queries.append(name) or candidates,
        lambda _message: None,
        max_lookups=max_lookups,
    )
    return normalizer, repository, queries


@pytest.mark.parametrize(("credit", "expected"), [
    ("우기 ((여자)아이들)", "YUQI"),
    ("우기 (YUQI)", "YUQI"),
    ("우기（YUQI）", "YUQI"),
    ("우기 (YUQI) (宋雨琦)", "YUQI"),
    ("우기 (YUQI) (YUQI)", "YUQI"),
    ("林俊傑 (JJ Lin)", "林俊傑"),
    ("Adele (영국)", "Adele"),
    ("IU (아이유) 아이유", "IU"),
])
def test_parenthesized_credit_resolves_one_artist_and_persists_source(
    bracket_artists: list[MusicArtistInfo], credit: str, expected: str,
) -> None:
    """
    括号别名、说明和已确认的所属团体归一到主艺人，原始署名仍保存以供复用。
    """
    normalizer, repository, queries = _normalizer_with_candidates(bracket_artists)
    original = MusicInfo(artists=[credit], album_artist=credit)

    result = normalizer.normalize(original)
    repeated = normalizer.normalize(original)

    assert result.artists == repeated.artists == [expected]
    assert result.album_artist == repeated.album_artist == expected
    assert original.artists == [credit]
    assert original.album_artist == credit
    assert queries[0] == credit
    assert queries.count(credit) == 1
    assert len(queries) == len({music_artist_alias_key(query) for query in queries})
    assert any(credit in names for _, _, names in repository.saved)
    assert all(canonical == expected for _, canonical, _ in repository.saved)


@pytest.mark.parametrize("credit", ["(G)I-DLE", "AC/DC", "!!!"])
def test_artist_name_punctuation_is_preserved_before_parenthetical_fallback(
    bracket_artists: list[MusicArtistInfo], credit: str,
) -> None:
    """
    合法艺名中的括号及分隔符优先按整名匹配，纯标点名不被清洗为空。
    """
    normalizer, _, queries = _normalizer_with_candidates(bracket_artists)

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert queries == [credit]


@pytest.mark.parametrize("credit", [
    "우기 (YUQI", "우기 YUQI)", "우기 ((YUQI)", "우기 )YUQI(", "I (YUQI)", "(Unknown)",
])
def test_invalid_or_insufficient_parenthetical_primary_preserves_original(
    bracket_artists: list[MusicArtistInfo], credit: str,
) -> None:
    """
    括号不成对、无主名或主名过短时不尝试弱清洗，也不由空格别名回退绕过。
    """
    normalizer, repository, queries = _normalizer_with_candidates(bracket_artists)

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert queries == [credit]
    assert not repository.saved


@pytest.mark.parametrize("conflict", ["primary", "annotation", "different_id", "unrelated_group", "reverse_relation"])
def test_parenthesized_credit_does_not_merge_conflicting_identities(
    bracket_artists: list[MusicArtistInfo], conflict: str,
) -> None:
    """
    主名或括号有歧义、两侧身份冲突及无成员关系的团体都不能生成整串别名映射。
    """
    credit = "우기 (YUQI)"
    if conflict == "primary":
        bracket_artists.append(MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="other", name="우기"))
    elif conflict == "annotation":
        bracket_artists.append(MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="other", name="YUQI"))
    elif conflict == "different_id":
        credit = "우기 (IU)"
    else:
        credit = "우기 ((여자)아이들)"
        bracket_artists[0].raw_data["relations"] = [] if conflict == "unrelated_group" else [
            {"type": "member of band", "direction": "backward", "target-type": "artist",
             "artist": {"id": "artist-idle"}},
        ]
    normalizer, repository, _ = _normalizer_with_candidates(bracket_artists)

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert not repository.saved


def test_parenthesized_original_exact_match_and_ambiguity_take_precedence(
    bracket_artists: list[MusicArtistInfo],
) -> None:
    """
    整串本就是唯一艺名时不做括号回退；整串有多个身份时也不能按主名强行合并。
    """
    credit = "우기 (YUQI)"
    bracket_artists.append(MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="whole-credit", name=credit))
    normalizer, _, queries = _normalizer_with_candidates(bracket_artists)
    assert normalizer.normalize(MusicInfo(artists=[credit])).artists == [credit]
    assert queries == [credit]

    bracket_artists.append(MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="other-credit", name=credit))
    normalizer, repository, queries = _normalizer_with_candidates(bracket_artists)
    assert normalizer.normalize(MusicInfo(artists=[credit])).artists == [credit]
    assert queries == [credit]
    assert not repository.saved


def test_parenthesized_credit_preserves_manual_display_name(bracket_artists: list[MusicArtistInfo]) -> None:
    """
    新的括号来源写入的是 MusicBrainz 规范名，已有人工显示名仍用于标签和目录。
    """
    normalizer, repository, _ = _normalizer_with_candidates(bracket_artists)
    repository.by_id["artist-yuqi"] = [MusicArtistAliasRecord(
        "artist-yuqi", "YUQI", "우기", music_artist_alias_key("우기"), display_name="雨琦",
    )]

    result = normalizer.normalize(MusicInfo(artists=["우기 (YUQI)"], album_artist="우기 (YUQI)"))

    assert result.artists == ["雨琦"]
    assert result.album_artist == "雨琦"
    assert repository.saved == [("artist-yuqi", "YUQI", ["우기", "宋雨琦", "우기 (YUQI)"])]


@pytest.mark.parametrize("request_limit", [0, 1, 2])
def test_parenthetical_queries_share_request_budget_and_do_not_accept_partial_evidence(
    bracket_artists: list[MusicArtistInfo], request_limit: int,
) -> None:
    """
    整名、主名和括号核验共用请求额度；主名命中但括号核验额度耗尽时仍保留原名。
    """
    queries: list[str] = []

    def search(name: str) -> list[MusicArtistInfo]:
        """
        模拟来源模块在实际请求前领取外层识别预算。
        """
        if music_request_timeout() is None:
            return []
        queries.append(name)
        return bracket_artists

    repository = _ArtistAliasRepository()
    normalizer = MusicArtistNameNormalizer(repository, lambda _identity: None, search, lambda _message: None)
    credit = "우기 (YUQI)"
    with capture_music_recognition(request_limit=request_limit):
        result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert queries == [credit, "우기", "YUQI"][:request_limit]
    assert not repository.saved


@pytest.mark.parametrize("fail_at", ["우기 (YUQI)", "우기", "YUQI"])
@pytest.mark.parametrize("raises", [False, True])
def test_parenthetical_queries_do_not_treat_service_failure_as_an_unmatched_annotation(
    bracket_artists: list[MusicArtistInfo], fail_at: str, raises: bool,
) -> None:
    """
    搜索失败与空候选含义不同，任一核验请求失败都不得绕过括号或保存整串映射。
    """
    queries: list[str] = []

    def search(name: str) -> list[MusicArtistInfo]:
        """
        在指定候选处抛出异常或报告来源故障，覆盖两类现有模块失败合同。
        """
        queries.append(name)
        if name == fail_at:
            if raises:
                raise RuntimeError("MusicBrainz busy")
            report_music_recognition("service_error", "MusicBrainz 暂时不可用")
            return []
        return bracket_artists

    repository = _ArtistAliasRepository()
    normalizer = MusicArtistNameNormalizer(repository, lambda _identity: None, search, lambda _message: None)
    credit = "우기 (YUQI)"

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert queries[-1] == fail_at
    assert not repository.saved


def test_parenthetical_group_uses_verified_artist_detail(bracket_artists: list[MusicArtistInfo]) -> None:
    """
    搜索未包含关系时从同一主艺人的详情核验团体，不将团体 ID 写成主艺人身份。
    """
    detail = bracket_artists[0]
    detail.raw_data["aliases"] = [{"name": "우기"}]
    bracket_artists[0] = MusicArtistInfo(
        media_source=MediaSource.MusicBrainz, media_id=detail.media_id, name=detail.name, aliases=detail.aliases,
    )
    normalizer, repository, _ = _normalizer_with_candidates(bracket_artists)
    lookups: list[str] = []
    normalizer._lookup_artist = lambda identity: lookups.append(identity) or detail

    result = normalizer.normalize(MusicInfo(artists=["우기 ((여자)아이들)"]))

    assert result.artists == ["YUQI"]
    assert lookups == ["artist-yuqi"]
    assert repository.saved[0][0] == "artist-yuqi"


def test_parenthetical_musicbrainz_id_takes_precedence_over_name_candidates(
    bracket_artists: list[MusicArtistInfo],
) -> None:
    """
    来源已提供 MusicBrainz ID 时按身份直接读取，不让括号候选覆盖已确认的身份。
    """
    normalizer, _, queries = _normalizer_with_candidates(bracket_artists)

    result = normalizer.normalize(MusicInfo(
        media_source=MediaSource.MusicBrainz, media_id="recording-1", artists=["우기 (IU)"],
        artist_ids=["artist-yuqi"],
    ))

    assert result.artists == ["YUQI"]
    assert queries == []


@pytest.mark.parametrize("credit", ["Unlisted (YUQI)", "Unknown 아이유 (IU)", "IU 우기 (아이유)"])
def test_parenthetical_credit_requires_all_primary_names_to_identify_the_same_artist(
    bracket_artists: list[MusicArtistInfo], credit: str,
) -> None:
    """
    括号不能替代未知主名，括号外的混合别名串也不能包含未知或不同身份。
    """
    normalizer, repository, _ = _normalizer_with_candidates(bracket_artists)

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert not repository.saved


@pytest.mark.parametrize("wrong_id", [False, True])
def test_parenthetical_group_does_not_accept_missing_or_mismatched_primary_detail(
    bracket_artists: list[MusicArtistInfo], wrong_id: bool,
) -> None:
    """
    搜索无成员关系时，缺失详情或其它艺人的详情都不能证明括号团体归属。
    """
    detail = bracket_artists[1] if wrong_id else None
    bracket_artists[0].raw_data = {}
    normalizer, repository, _ = _normalizer_with_candidates(bracket_artists)
    normalizer._lookup_artist = lambda _identity: detail
    credit = "우기 ((여자)아이들)"

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert not repository.saved


@pytest.mark.parametrize("primary", ["Various Artists", "VA", "群星"])
def test_parenthetical_collective_credit_keeps_the_existing_no_normalization_contract(primary: str) -> None:
    """
    合辑通用署名添加括号说明后仍不能解析成普通艺人，也不保存来源映射。
    """
    normalizer, repository, queries = _normalizer_with_candidates([
        MusicArtistInfo(media_source=MediaSource.MusicBrainz, media_id="collective", name=primary),
    ])
    credit = f"{primary} (Compilation)"

    result = normalizer.normalize(MusicInfo(artists=[credit], album_artist=credit))

    assert result.artists == [credit]
    assert result.album_artist == credit
    assert queries == [credit]
    assert not repository.saved
