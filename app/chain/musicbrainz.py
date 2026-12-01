"""
MusicBrainz 音乐实体搜索、详情与关联数据的模块调度入口。
"""

from typing import Any, Iterable, Optional

from app.chain.base import ChainBase
from app.domain.context import MusicAlbumInfo, MusicArtistInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.music import AutoMusicTrackMatch, music_album_has_consistent_tracks
from app.schemas.types import MediaSource, MediaType, MusicEntityType


class MusicMetadataSourceChain(ChainBase):
    """
    固定音乐元数据来源链的共用端口适配。
    """

    source: MediaSource

    def search_music(
            self,
            meta: MetaMusic,
            limit: int = 20,
            music_types: Optional[Iterable[MusicEntityType]] = None,
    ) -> list[MusicInfo]:
        """
        按音乐元数据搜索当前来源候选。
        """
        kwargs: dict[str, Any] = {"meta": meta, "limit": limit, "media_source": self.source}
        if self.source == MediaSource.MusicBrainz and music_types is not None:
            kwargs["music_types"] = music_types
        result = self.run_module("search_music", **kwargs)
        infos = self._music_infos(result, limit=limit)
        selected_types = set(music_types or [])
        return [info for info in infos if info.music_type in selected_types] if selected_types else infos

    async def async_search_music(
            self,
            meta: MetaMusic,
            limit: int = 20,
            music_types: Optional[Iterable[MusicEntityType]] = None,
    ) -> list[MusicInfo]:
        """
        异步按音乐元数据搜索当前来源候选。
        """
        kwargs: dict[str, Any] = {"meta": meta, "limit": limit, "media_source": self.source}
        if self.source == MediaSource.MusicBrainz and music_types is not None:
            kwargs["music_types"] = music_types
        result = await self.async_run_module("search_music", **kwargs)
        infos = self._music_infos(result, limit=limit)
        selected_types = set(music_types or [])
        return [info for info in infos if info.music_type in selected_types] if selected_types else infos

    def recognize_music(
            self,
            meta: Optional[MetaMusic] = None,
            media_id: Optional[str] = None,
            cache: bool = True,
            music_type: Optional[str] = None,
    ) -> Optional[MusicInfo]:
        """
        按当前来源身份或音乐元数据识别标准音乐信息。
        """
        normalized_id = self._normalize_media_id(media_id)
        result = self.run_module(
            "recognize_media",
            meta=meta,
            mtype=MediaType.MUSIC,
            media_source=self.source,
            media_id=normalized_id,
            cache=cache,
            music_type=music_type,
        )
        return self._music_info(result, media_id=normalized_id)

    async def async_recognize_music(
            self,
            meta: Optional[MetaMusic] = None,
            media_id: Optional[str] = None,
            cache: bool = True,
            music_type: Optional[str] = None,
    ) -> Optional[MusicInfo]:
        """
        异步按当前来源身份或音乐元数据识别标准音乐信息。
        """
        normalized_id = self._normalize_media_id(media_id)
        result = await self.async_run_module(
            "async_recognize_media",
            meta=meta,
            mtype=MediaType.MUSIC,
            media_source=self.source,
            media_id=normalized_id,
            cache=cache,
            music_type=music_type,
        )
        return self._music_info(result, media_id=normalized_id)

    def get_music_album(
        self,
        media_id: str,
        music_release_regions: Optional[list[str]] = None,
        music_release_scripts: Optional[list[str]] = None,
        musicbrainz_release_id: Optional[str] = None,
    ) -> Optional[MusicAlbumInfo]:
        """
        按当前来源原生 ID 获取专辑详情。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return None
        if musicbrainz_release_id is not None and self.source != MediaSource.MusicBrainz:
            return None
        preference_kwargs: dict[str, Any] = {}
        if musicbrainz_release_id is not None:
            musicbrainz_release_id = musicbrainz_release_id.lower()
            preference_kwargs["musicbrainz_release_id"] = musicbrainz_release_id
        if self.source == MediaSource.MusicBrainz:
            if music_release_regions is not None:
                preference_kwargs["music_release_regions"] = music_release_regions
            if music_release_scripts is not None:
                preference_kwargs["music_release_scripts"] = music_release_scripts
        result = self.run_module(
            "music_album",
            media_source=self.source,
            media_id=normalized_id,
            **preference_kwargs,
        )
        return self._music_album(result, media_id=normalized_id, musicbrainz_release_id=musicbrainz_release_id)

    async def async_get_music_album(
        self,
        media_id: str,
        music_release_regions: Optional[list[str]] = None,
        music_release_scripts: Optional[list[str]] = None,
        musicbrainz_release_id: Optional[str] = None,
    ) -> Optional[MusicAlbumInfo]:
        """
        异步按当前来源原生 ID 获取专辑详情。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return None
        if musicbrainz_release_id is not None and self.source != MediaSource.MusicBrainz:
            return None
        preference_kwargs: dict[str, Any] = {}
        if musicbrainz_release_id is not None:
            musicbrainz_release_id = musicbrainz_release_id.lower()
            preference_kwargs["musicbrainz_release_id"] = musicbrainz_release_id
        if self.source == MediaSource.MusicBrainz:
            if music_release_regions is not None:
                preference_kwargs["music_release_regions"] = music_release_regions
            if music_release_scripts is not None:
                preference_kwargs["music_release_scripts"] = music_release_scripts
        result = await self.async_run_module(
            "music_album",
            media_source=self.source,
            media_id=normalized_id,
            **preference_kwargs,
        )
        return self._music_album(result, media_id=normalized_id, musicbrainz_release_id=musicbrainz_release_id)

    async def async_get_music_album_related(
            self,
            media_id: str,
            count: int = 24,
    ) -> list[MusicInfo]:
        """
        异步获取当前来源的专辑关联条目。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return []
        result = await self.async_run_module(
            "music_album_related",
            media_source=self.source,
            media_id=normalized_id,
            count=count,
        )
        return self._music_infos(result, limit=count)

    async def async_get_music_artist(self, media_id: str) -> Optional[MusicArtistInfo]:
        """
        异步按当前来源原生 ID 获取艺术家详情。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return None
        result = await self.async_run_module(
            "music_artist",
            media_source=self.source,
            media_id=normalized_id,
        )
        return self._music_artist(result, media_id=normalized_id)

    async def async_get_music_artist_albums(
            self,
            media_id: str,
            page: int = 1,
            count: int = 30,
            album_type: Optional[str] = None,
    ) -> list[MusicInfo]:
        """
        异步分页获取当前来源艺术家的专辑目录。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return []
        result = await self.async_run_module(
            "music_artist_albums",
            media_source=self.source,
            media_id=normalized_id,
            page=page,
            count=count,
            album_type=album_type,
        )
        return self._music_infos(result, limit=count)

    async def async_get_music_artist_related(
            self,
            media_id: str,
            count: int = 24,
    ) -> list[MusicArtistInfo]:
        """
        异步获取当前来源艺术家的关联艺术家。
        """
        normalized_id = self._normalize_media_id(media_id)
        if not normalized_id:
            return []
        result = await self.async_run_module(
            "music_artist_related",
            media_source=self.source,
            media_id=normalized_id,
            count=count,
        )
        return self._music_artists(result, limit=count)

    @staticmethod
    def _normalize_media_id(media_id: Optional[str]) -> Optional[str]:
        """
        清理来源原生 ID，空值和历史零哨兵按无身份处理。
        """
        normalized = str(media_id).strip() if media_id is not None else ""
        return normalized if normalized and normalized != "0" else None

    def _music_infos(
            self,
            result: Any,
            limit: Optional[int] = None,
    ) -> list[MusicInfo]:
        """
        将模块或插件结果统一转换为当前来源的音乐候选列表。
        """
        candidates = result if isinstance(result, list) else []
        infos = [
            item if isinstance(item, MusicInfo) else MusicInfo.from_dict(item)
            for item in candidates
            if isinstance(item, (MusicInfo, dict))
        ]
        infos = [info for info in infos if info.media_source == self.source]
        return infos[:limit] if limit else infos

    def _music_info(
            self,
            result: Any,
            media_id: Optional[str] = None,
    ) -> Optional[MusicInfo]:
        """
        校验单条识别结果的来源与显式身份。
        """
        if isinstance(result, MusicInfo):
            info = result
        elif isinstance(result, dict):
            info = MusicInfo.from_dict(result)
        else:
            return None
        if info.media_source and info.media_source != self.source:
            return None
        if media_id and (info.media_source != self.source or info.media_id != media_id):
            return None
        return info

    def _music_album(
            self,
            result: Any,
            media_id: Optional[str] = None,
            musicbrainz_release_id: Optional[str] = None,
    ) -> Optional[MusicAlbumInfo]:
        """
        转换专辑详情并拒绝曲目混源或明确发行身份冲突，手选版另要求身份完整。
        """
        if isinstance(result, MusicAlbumInfo):
            album = result
        elif isinstance(result, dict):
            album = MusicAlbumInfo.from_dict(result)
        else:
            return None
        if album.media_source != self.source:
            return None
        if not music_album_has_consistent_tracks(album):
            return None
        if media_id and album.media_id != media_id:
            return None
        if musicbrainz_release_id is not None:
            if album.musicbrainz_release_id != musicbrainz_release_id or album.musicbrainz_release_group_id != media_id:
                return None
            if not album.tracks or any(
                    track.media_source != self.source or track.album_id != media_id
                    or track.musicbrainz_release_id != musicbrainz_release_id
                    or track.musicbrainz_release_group_id != media_id for track in album.tracks):
                return None
        return album

    def _music_artist(
            self,
            result: Any,
            media_id: Optional[str] = None,
    ) -> Optional[MusicArtistInfo]:
        """
        将模块或插件结果统一转换为艺术家详情。
        """
        if isinstance(result, MusicArtistInfo):
            artist = result
        elif isinstance(result, dict):
            artist = MusicArtistInfo.from_dict(result)
        else:
            return None
        if artist.media_source != self.source:
            return None
        if media_id and artist.media_id != media_id:
            return None
        return artist

    def _music_artists(
            self,
            result: Any,
            limit: Optional[int] = None,
    ) -> list[MusicArtistInfo]:
        """
        将模块或插件结果统一转换为艺术家列表。
        """
        candidates = result if isinstance(result, list) else []
        artists = [
            item if isinstance(item, MusicArtistInfo) else MusicArtistInfo.from_dict(item)
            for item in candidates
            if isinstance(item, (MusicArtistInfo, dict))
        ]
        artists = [artist for artist in artists if artist.media_source == self.source]
        return artists[:limit] if limit else artists


class MusicBrainzChain(MusicMetadataSourceChain):
    """
    MusicBrainz 音乐搜索、识别与详情来源链。
    """

    source = MediaSource.MusicBrainz

    def lookup_music_artist(self, media_id: str) -> Optional[MusicArtistInfo]:
        """
        按 MusicBrainz 艺人 UUID 获取规范主名称和别名。

        :param media_id: MusicBrainz Artist UUID
        :return: ID 精确匹配的艺人详情；请求失败或身份不符时返回 None
        """
        if not media_id:
            return None
        result = self.run_module(
            "music_artist",
            media_source=self.source,
            media_id=media_id,
        )
        return self._music_artist(result, media_id=media_id)

    def search_music_artist_aliases(self, name: str) -> list[MusicArtistInfo]:
        """
        按 MusicBrainz 规范名或别名查找整理使用的艺人候选。

        :param name: 原始艺人署名
        :return: 当前来源的艺人候选
        """
        if not name:
            return []
        result = self.run_module(
            "search_music_artist_aliases",
            name=name,
            media_source=self.source,
        )
        return self._music_artists(result)

    def match_music_album(
            self,
            meta: MetaMusic,
            tracks: list[MetaMusic],
            limit: int = 5,
            music_release_regions: Optional[list[str]] = None,
            music_release_scripts: Optional[list[str]] = None,
            track_match: Optional[AutoMusicTrackMatch] = None,
    ) -> Optional[MusicAlbumInfo]:
        """
        按目录元数据与曲目证据匹配 MusicBrainz 发行版本。

        :param meta: 专辑目录线索
        :param tracks: 本地曲目线索列表
        :param limit: 候选发行搜索预算
        :param music_release_regions: 发行地区优先顺序
        :param music_release_scripts: 发行文字字形优先顺序
        :param track_match: 自动整理曲目对齐策略，未指定时不透传以保持旧模块签名兼容
        :return: 匹配到的专辑详情；未命中或存在歧义时返回 None
        """
        result = self.run_module(
            "match_music_album",
            meta=meta,
            tracks=tracks,
            limit=limit,
            music_release_regions=music_release_regions,
            music_release_scripts=music_release_scripts,
            **({"track_match": track_match} if track_match is not None else {}),
        )
        return self._music_album(result)

    async def async_match_music_album(
            self,
            meta: MetaMusic,
            tracks: list[MetaMusic],
            limit: int = 5,
            music_release_regions: Optional[list[str]] = None,
            music_release_scripts: Optional[list[str]] = None,
            track_match: Optional[AutoMusicTrackMatch] = None,
    ) -> Optional[MusicAlbumInfo]:
        """
        异步按目录元数据与曲目证据匹配 MusicBrainz 发行版本。

        :param meta: 专辑目录线索
        :param tracks: 本地曲目线索列表
        :param limit: 候选发行搜索预算
        :param music_release_regions: 发行地区优先顺序
        :param music_release_scripts: 发行文字字形优先顺序
        :param track_match: 自动整理曲目对齐策略，未指定时不透传以保持旧模块签名兼容
        :return: 匹配到的专辑详情；未命中或存在歧义时返回 None
        """
        result = await self.async_run_module(
            "async_match_music_album",
            meta=meta,
            tracks=tracks,
            limit=limit,
            music_release_regions=music_release_regions,
            music_release_scripts=music_release_scripts,
            **({"track_match": track_match} if track_match is not None else {}),
        )
        return self._music_album(result)

    def cache_items(self) -> list[dict[str, Any]]:
        """
        查询音乐识别缓存条目列表。
        """
        result = self.run_module("music_cache_items")
        return result or []

    def delete_cache(self, cache_key: str) -> dict[str, Any]:
        """
        按缓存键删除单条音乐识别缓存。
        """
        result = self.run_module("music_cache_delete", cache_key=cache_key)
        return result or {}

    def clear_cache(self) -> None:
        """
        清空全部音乐识别缓存。
        """
        self.run_module("music_cache_clear")
