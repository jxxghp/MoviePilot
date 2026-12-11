"""
将通知模板上下文投影为有界的展示数据，隔离业务对象、方法和凭据。
"""

from enum import Enum
from typing import Any, cast

from app.domain.context import MediaInfo, MusicAlbumInfo, MusicArtistInfo, MusicInfo, TorrentInfo
from app.domain.meta.metaanime import MetaAnime
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.meta.metavideo import MetaVideo
from app.schemas.file import FileItem
from app.schemas.tmdb import TmdbEpisode, TmdbEpisodeCrew, TmdbEpisodeGuestStar
from app.schemas.transfer import TransferInfo

# 同时限制节点、深度与文本总量，防止小容器嵌套和共享引用放大投影成本。
MAX_CONTEXT_ITEMS = 10000
MAX_CONTEXT_DEPTH = 16
MAX_TEXT_LENGTH = 131072
MAX_INTEGER_BITS = 128
_RAW_NAMES = frozenset({"__meta__", "__mediainfo__", "__torrentinfo__", "__transferinfo__", "__episodes_info__"})
_SENSITIVE_PARTS = (
    "cookie", "password", "passwd", "secret", "token", "credential", "authorization", "passkey", "api_key", "apikey",
)
_HIDDEN_NAMES = frozenset({
    "enclosure", "page_url", "raw_data", "tmdb_info", "douban_info", "bangumi_info", "anilist_info",
    "path", "file_list", "file_list_new", "fail_list",
})
_MEDIA_FIELDS = (
    "media_source media_id type title en_title hk_title tw_title sg_title year season tmdb_id imdb_id tvdb_id "
    "douban_id bangumi_id anilist_id original_language original_title release_date backdrop_path poster_path "
    "vote_average overview genre_ids names seasons season_info season_years category library_category metadata_category "
    "directors actors genres first_air_date last_air_date number_of_episodes number_of_seasons origin_country "
    "original_name status tagline vote_count runtime episode_run_time title_year stars vote_star"
).split()
_MUSIC_FIELDS = (
    "media_source media_id music_type type title name artists artist album album_artist album_id year original_year "
    "release_year release_date disc_number track_number total_tracks total_discs duration version audio_format "
    "audio_lossless bit_depth sample_rate bitrate audio_specs category library_category metadata_category genres tags "
    "names title_aliases album_aliases artist_aliases composers conductors orchestras performers title_year overview "
    "poster_path backdrop_path vote_average musicbrainz_release_id musicbrainz_release_group_id"
).split()
_META_FIELDS = (
    "isfile title org_string subtitle type cn_name en_name original_name year total_season begin_season end_season "
    "total_episode begin_episode end_episode part resource_type resource_effect resource_pix resource_team "
    "customization content_variant web_source video_encode video_bit audio_encode apply_words media_source media_id "
    "episode_group fps name season episode season_episode season_list episode_list resource_term edition release_group "
    "video_term audio_term "
    "artists artist album album_artist disc_number track_number total_tracks total_discs audio_format audio_specs"
).split()
_MODEL_FIELDS: dict[type, list[str]] = {
    MediaInfo: _MEDIA_FIELDS,
    MusicInfo: _MUSIC_FIELDS,
    MusicAlbumInfo: _MUSIC_FIELDS,
    MusicArtistInfo: _MUSIC_FIELDS,
    MetaBase: _META_FIELDS,
    MetaVideo: _META_FIELDS,
    MetaAnime: _META_FIELDS,
    MetaMusic: _META_FIELDS,
    TorrentInfo: (
        "site site_name title description media_source media_id size seeders peers grabs pubdate date_elapsed freedate "
        "uploadvolumefactor downloadvolumefactor hit_and_run labels category volume_factor"
    ).split(),
    TransferInfo: (
        "success fileitem target_diritem target_item transfer_type file_count total_size "
        "message overwrite_skipped failure_stage recovery_action cleanup_status cleanup_error"
    ).split(),
    FileItem: "type name basename extension size modify_time children".split(),
    TmdbEpisode: (
        "air_date episode_number episode_type id name overview runtime season_number still_path vote_average crew guest_stars"
    ).split(),
    TmdbEpisodeCrew: "adult gender id known_for_department name original_name popularity profile_path department job".split(),
    TmdbEpisodeGuestStar: "adult gender id name original_name profile_path character order".split(),
}


def is_public_name(name: str) -> bool:
    """
    判断展示字段是否可公开，不将凭据字典的键作为模板变量。

    :param name: 字段名称
    :return: 允许读取时为 True
    """
    lowered = name.lower()
    return not name.startswith("_") and lowered not in _HIDDEN_NAMES and not any(
        part in lowered for part in _SENSITIVE_PARTS
    )


class _ContextProjection:
    """
    持有单次上下文复制的预算和祖先引用，不跨渲染共享状态。

    :ivar items: 剩余节点数
    :ivar text: 剩余文本字符数
    :ivar active: 当前递归路径中的原对象标识
    """

    def __init__(self) -> None:
        """
        初始化独立投影预算。
        """
        self.items = MAX_CONTEXT_ITEMS
        self.text = MAX_TEXT_LENGTH
        self.active: set[int] = set()

    def project(self, value: Any, depth: int = 0, root: bool = False) -> Any:
        """
        复制已批准的数据类型，并在展开之前检查节点和祖先引用。
        """
        self.items -= 1
        if self.items < 0 or depth > MAX_CONTEXT_DEPTH:
            raise ValueError("模板上下文超过节点或深度限制")
        if value is None or type(value) in (bool, float):
            return value
        if type(value) is int:
            if value.bit_length() > MAX_INTEGER_BITS:
                raise ValueError("模板整数超过限制")
            return value
        if type(value) is str:
            self.text -= len(value)
            if self.text < 0:
                raise ValueError("模板上下文文本超过限制")
            return value
        if id(value) in self.active:
            raise ValueError("模板上下文包含循环引用")
        self.active.add(id(value))
        try:
            return self._container(value, depth, root)
        finally:
            self.active.remove(id(value))

    def _container(self, value: Any, depth: int, root: bool) -> Any:
        """
        仅展开枚举、JSON 容器与已批准业务对象。
        """
        if isinstance(value, str) and isinstance(value, Enum):
            return value.value
        if isinstance(value, Enum):
            return self.project({"name": value.name, "value": value.value}, depth + 1)
        if type(value) in (dict, list, tuple):
            if len(value) > MAX_CONTEXT_ITEMS:
                raise ValueError("模板上下文容器超过限制")
            if type(value) is dict:
                return self._mapping(value, depth, root)
            return [self.project(item, depth + 1) for item in value]
        fields = _MODEL_FIELDS.get(type(value))
        if fields is None:
            raise ValueError("模板上下文对象类型不受支持")
        self._check_properties(value)
        return {name: self.project(getattr(value, name), depth + 1) for name in fields if hasattr(value, name)}

    def _mapping(self, value: dict[Any, Any], depth: int, root: bool) -> dict[Any, Any]:
        """
        隐藏私有与凭据键，只在根节点保留历史业务对象入口。
        """
        result = {}
        for key, item in value.items():
            if type(key) is str:
                if len(key) > MAX_TEXT_LENGTH:
                    raise ValueError("模板上下文键名超过限制")
                if not (is_public_name(key) or (root and key in _RAW_NAMES)):
                    continue
            elif type(key) is not int:
                raise ValueError("模板字典键类型不受支持")
            self.project(key, depth + 1)
            result[key] = self.project(item, depth + 1)
        return result

    @staticmethod
    def _check_properties(value: Any) -> None:
        """
        在读取会展开评分和季集区间的展示属性前限制其规模。
        """
        if type(value) is MediaInfo and value.vote_average and abs(value.vote_average) > MAX_TEXT_LENGTH:
            raise ValueError("模板媒体评分超过限制")
        if type(value) not in (MetaBase, MetaVideo, MetaAnime, MetaMusic):
            return
        explicit_episodes = value._explicit_episodes
        if explicit_episodes is not None and len(explicit_episodes) > MAX_CONTEXT_ITEMS:
            raise ValueError("模板离散集号超过限制")
        for start, end in ((value.begin_season, value.end_season), (value.begin_episode, value.end_episode)):
            if start is not None and end is not None and abs(end - start) > MAX_CONTEXT_ITEMS:
                raise ValueError("模板季集区间超过限制")


def project_context(context: dict[str, Any]) -> dict[str, Any]:
    """
    复制 JSON 值和已批准业务字段，保留历史对象入口的属性与列表访问。

    不调用序列化方法，不枚举任意属性，不向模板传递原对象。未知对象拒绝进入上下文；
    字典私有键及凭据键被移除。返回容器由模板沙箱禁止修改，与调用方容器没有共享引用。

    :param context: 本次通知的业务上下文
    :return: 只含独立字典、列表和标量的展示快照
    :raises ValueError: 类型未知、循环引用或上下文超过规模限制
    """
    if type(context) is not dict:
        raise ValueError("模板上下文必须是对象")
    return cast(dict[str, Any], _ContextProjection().project(context, root=True))
