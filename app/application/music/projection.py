"""
音乐实体面向 API 的有界结果投影。
"""

from typing import Any

from app.domain.context import MusicInfo
from app.domain.meta.metamusic import music_credit_values
from app.schemas.types import media_type_to_key


def simplify_music_info(info: MusicInfo) -> dict[str, Any]:
    """
    精简音乐列表项，同时保留订阅和下载所需的稳定身份。
    """
    payload = {
        **{key: value for key, value in music_credit_values(info).items() if value},
        "title": info.title,
        "year": info.year,
        "type": media_type_to_key(info.type),
        "music_type": info.music_type,
        "artists": list(info.artists or []),
        "artist_ids": list(info.artist_ids or []),
        "artist": info.artist,
        "album": info.album,
        "album_id": info.album_id,
        "album_type": info.album_type,
        "release_date": info.release_date,
        "disc_number": info.disc_number,
        "track_number": info.track_number,
        "total_tracks": info.total_tracks,
        "duration": info.duration,
        "isrc": info.isrc,
        "version": info.version,
        "genres": list(info.genres or []),
        "secondary_types": list(info.secondary_types or []),
        "tags": list(info.tags or []),
        "artist_country": info.artist_country,
        "release_status": info.release_status,
        "metadata_category": info.metadata_category,
        "library_category": info.library_category,
        "category": info.category,
        "classification": (
            info.classification.model_dump(mode="json")
            if info.classification
            else None
        ),
        "listen_count": info.listen_count,
        "media_source": info.media_source,
        "media_id": info.media_id,
        "poster_path": info.poster_path,
        "detail_link": info.detail_link,
        "overview": info.overview,
    }
    return {key: value for key, value in payload.items() if value not in (None, "", [])}
