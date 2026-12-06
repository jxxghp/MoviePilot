"""
验证缺少 ALBUMARTIST 时以同目录组曲目的唯一共同艺人回退专辑署名。
"""

import shutil
from pathlib import Path

from jinja2 import Template
from mutagen.flac import FLAC

from app.application.audio import AudioMetadataHelper
from app.application.messaging.message import TemplateContextBuilder
from app.runtime.config import settings
from tests.support.music.releases import _prepare, _resolve
from tests.support.transfer.files import make_fileitem


def _artist_audio(
        path: Path,
        artists: list[str],
        *,
        album: str = "Record",
        album_artist: str | None = None,
        compilation: bool = False,
        track: int = 1,
):
    """
    写入带多个逐曲艺人、但不带 Album Artist 的真实 FLAC。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", path)
    audio = FLAC(path)
    audio["title"] = [path.stem]
    audio["artist"] = list(artists)
    audio["tracknumber"] = [str(track)]
    audio["date"] = ["2003"]
    if album:
        audio["album"] = [album]
    if album_artist:
        audio["albumartist"] = [album_artist]
    if compilation:
        audio["compilation"] = ["1"]
    audio.save()
    return make_fileitem(str(path))


def test_unique_common_artist_fills_album_artist_for_naming_and_tags(tmp_path):
    """
    合作曲使逐曲艺人不同，但全组共同艺人唯一时应作为专辑署名参与命名和写标签。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Solo.flac", ["Artist A"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Duet.flac", ["Artist A", "Artist B"], track=2),
    ]
    owner, context = _prepare(items)
    results = [_resolve(owner, context, item) for item in items]

    for meta, info in results:
        assert meta.album_artist == info.album_artist == "Artist A"
        assert meta.field_sources["album_artist"] == info.field_sources["album_artist"] == "album_tags"
    # 逐曲艺人本身不被改写，只有专辑层署名回填。
    assert results[1][0].artists == results[1][1].artists == ["Artist A", "Artist B"]

    copy = tmp_path / "written.flac"
    shutil.copyfile(items[1].path, copy)
    assert AudioMetadataHelper.write(copy, results[1][1])
    assert FLAC(copy)["albumartist"] == ["Artist A"]

    meta, info = results[1]
    naming = TemplateContextBuilder().build(
        meta=meta, mediainfo=info, file_extension=".flac", include_raw_objects=False,
    )
    rendered = Template(settings.MUSIC_RENAME_FORMAT).render(naming)
    assert rendered.split("/")[:2] == ["Artist A", "Record (2003)"]


def test_no_common_artist_keeps_album_artist_empty(tmp_path):
    """
    各曲艺人完全不相交时不得取第一位或拼接，专辑署名保持为空。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Artist A"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist B"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist is None
        assert info.album_artist is None


def test_multiple_common_artists_keep_album_artist_empty(tmp_path):
    """
    全组共有两位艺人时存在歧义，不能任选一位作为专辑署名。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Artist A", "Artist B"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist A", "Artist B", "Artist C"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist is None
        assert info.album_artist is None


def test_compilation_keeps_various_artists_without_fallback(tmp_path):
    """
    明确合辑仍由 Compilation 标志补群星，不参与共同艺人回退。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Artist A"], compilation=True, track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist B"], compilation=True, track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist == info.album_artist == "Various Artists"


def test_various_artists_credit_does_not_trigger_fallback(tmp_path):
    """
    逐曲署名是群星别名时不把交集当作专辑艺人，也不引入新的署名。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Various Artists"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Various Artists", "Artist A"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist is None
        assert info.album_artist is None


def test_single_artist_album_is_unchanged(tmp_path):
    """
    单艺人专辑的交集仍为该艺人，专辑署名、命名和写标签结果与改动前一致。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Artist A"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist A"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist == info.album_artist == "Artist A"
        assert meta.artists == info.artists == ["Artist A"]


def test_compound_credit_unique_common_artist_fills_album_artist(tmp_path):
    """
    复合署名（如 A&B）写成单字符串时，先展开为单个艺人再取交集；
    全组唯一共同艺人回填专辑署名，并使所有曲目落入同一命名目录。
    """
    credits = [
        ["Artist A"],
        ["Artist A"],
        ["Artist A&Artist B"],
        ["Artist A"],
        ["Artist C&Artist A"],
        ["Artist A"],
        ["Artist A"],
        ["Artist A&Artist D"],
        ["Artist A"],
        ["Artist A"],
    ]
    items = [
        _artist_audio(tmp_path / "Record" / f"{track:02d} Song.flac", artists, track=track)
        for track, artists in enumerate(credits, start=1)
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist == info.album_artist == "Artist A"
        assert meta.field_sources["album_artist"] == info.field_sources["album_artist"] == "album_tags"
        naming = TemplateContextBuilder().build(
            meta=meta, mediainfo=info, file_extension=".flac", include_raw_objects=False,
        )
        rendered = Template(settings.MUSIC_RENAME_FORMAT).render(naming)
        assert rendered.split("/")[:2] == ["Artist A", "Record (2003)"]

    # 复合署名的原始逐曲艺人保持单字符串，不被展开写回。
    meta, info = _resolve(owner, context, items[2])
    assert meta.artists == info.artists == ["Artist A&Artist B"]


def test_compound_credit_without_common_artist_keeps_album_artist_empty(tmp_path):
    """
    复合署名展开后仍无共同艺人时，专辑署名保持为空，不取任一首的任意一位。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["Artist A&Artist B"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist C&Artist D"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist is None
        assert info.album_artist is None


def test_compound_credit_collective_word_is_not_an_album_artist(tmp_path):
    """
    复合署名中的群星字样不被当作有效共同艺人，只保留其余真实艺人。
    """
    items = [
        _artist_audio(tmp_path / "Record" / "01 Song.flac", ["群星&Artist A"], track=1),
        _artist_audio(tmp_path / "Record" / "02 Song.flac", ["Artist A"], track=2),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist == info.album_artist == "Artist A"

    only_collective = [
        _artist_audio(tmp_path / "Other" / "01 Song.flac", ["群星&Various Artists"], track=1),
        _artist_audio(tmp_path / "Other" / "02 Song.flac", ["群星"], track=2),
    ]
    owner, context = _prepare(only_collective)
    for item in only_collective:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist is None
        assert info.album_artist is None


def test_explicit_album_artist_is_not_overridden_by_intersection(tmp_path):
    """
    已有 ALBUMARTIST 时保持显式署名，不因逐曲共同艺人不同而改写。
    """
    items = [
        _artist_audio(
            tmp_path / "Record" / "01 Song.flac", ["Artist A"],
            album_artist="Album Artist", track=1,
        ),
        _artist_audio(
            tmp_path / "Record" / "02 Song.flac", ["Artist A"],
            album_artist="Album Artist", track=2,
        ),
    ]
    owner, context = _prepare(items)

    for item in items:
        meta, info = _resolve(owner, context, item)
        assert meta.album_artist == info.album_artist == "Album Artist"
