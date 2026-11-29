"""
用真实音频与链接验证标签刮削不会改写PT源文件。
"""

import hashlib
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen import File as MutagenFile
from mutagen.apev2 import APEv2
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TDOR, TDRC
from mutagen.mp4 import MP4

from app.application.audio import AudioMetadataHelper
from app.application.transfer.workflow import TransferPlanningInput
from app.chain.scraping import ScrapingChain
from app.domain.context import MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.modules.filemanager.storages.local import LocalStorage
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.file import FileItem
from tests.support.music.containers import _write_aiff, _write_dff, _write_dsf, _write_wave
from tests.support.music.identity import (
    _COVER,
    _GROUP,
    _RECORDING,
    _RELEASE,
    _TRACK,
)


def _audio_file(tmp_path, container):
    """
    构造真实静音容器，编码来源与读取回归共用，不需要网络或ffmpeg。
    """
    path = tmp_path / f"seed.{container}"
    factories = {"wav": _write_wave, "dsf": _write_dsf, "aiff": _write_aiff, "dff": _write_dff}
    if container in factories:
        return factories[container](path)
    shutil.copyfile(Path(__file__).parents[2] / f"fixtures/audio/silence.{container}", path)
    return path


@pytest.mark.parametrize("container", ["wav", "dsf", "flac", "mp3", "m4a", "aiff", "dff", "wma"])
@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
@pytest.mark.parametrize("wrong_extension", [False, True])
def test_native_container_writes_metadata_cover_and_release_ids_without_touching_seed(
        tmp_path, container, link_type, wrong_extension):
    """
    真实容器及错误后缀都须可补写标签/封面，保留不同身份与年份且源字节不变。
    """
    source = _audio_file(tmp_path, container)
    extension = ("mp3" if container == "wav" else "wav") if wrong_extension else container
    target = tmp_path / f"library.{extension}"
    os.link(source, target) if link_type == "hardlink" else target.symlink_to(source)
    before = source.read_bytes()
    info = MusicInfo(title="歌曲", artists=["歌手", "Guest"], album="专辑", album_artist="专辑艺人",
                     year=2003, original_year=2003, release_year=2020, track_number=8, total_tracks=13,
                     disc_number=2, total_discs=2, isrc="USQX91300105", media_source="musicbrainz", media_id=_RECORDING,
                     musicbrainz_release_id=_RELEASE, musicbrainz_release_group_id=_GROUP, musicbrainz_release_track_id=_TRACK)

    assert AudioMetadataHelper.write(target, info, cover_data=_COVER, cover_mime="image/png")

    assert source.read_bytes() == before
    assert not os.path.samefile(source, target) and not target.is_symlink()
    read_back = AudioMetadataHelper.read_tags(target)
    assert (read_back.title, read_back.artists, read_back.album, read_back.album_artist) == (info.title, info.artists, info.album, info.album_artist)
    assert (read_back.year, read_back.release_year, read_back.original_year) == (2020, 2020, 2003)
    assert (read_back.track_number, read_back.total_tracks, read_back.disc_number, read_back.total_discs) == (8, 13, 2, 2)
    assert (read_back.media_id, read_back.musicbrainz_release_id, read_back.musicbrainz_release_group_id, read_back.musicbrainz_release_track_id) == (
        _RECORDING, _RELEASE, _GROUP, _TRACK)
    assert read_back.isrc == "USQX91300105"
    with target.open("rb") as stream:
        native = MutagenFile(fileobj=stream, filename="audio")
    if isinstance(native, FLAC):
        assert native.pictures[0].data == _COVER
    elif isinstance(native, MP4):
        assert bytes(native.tags["covr"][0]) == _COVER
    elif isinstance(native, ASF):
        picture = native.tags["WM/Picture"][0].value
        assert picture[:5] == bytes([3]) + len(_COVER).to_bytes(4, "little")
        assert picture[5:] == "image/png\0\0".encode("utf-16-le") + _COVER
    else:
        assert isinstance(native.tags, ID3) and native.tags.getall("APIC")[0].data == _COVER


@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
def test_music_metadata_write_detaches_destination_from_seed(tmp_path, link_type):
    """
    目标补写曲名后源文件仍逐字节相同，硬/软链接均不得穿透修改源标签。
    """
    source = tmp_path / "seed.flac"
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", source)
    tags = FLAC(source)
    tags["title"] = ["Original title"]
    tags.save()
    target = tmp_path / "library.flac"
    os.link(source, target) if link_type == "hardlink" else target.symlink_to(source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()

    assert AudioMetadataHelper.write(target, MusicInfo(title="Organized title"))

    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert FLAC(source)["title"] == ["Original title"]
    assert FLAC(target)["title"] == ["Organized title"]
    assert not target.is_symlink() and not os.path.samefile(source, target)


@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
def test_failed_cover_write_keeps_seed_and_original_target(tmp_path, monkeypatch, link_type):
    """
    即使曲名已写入副本，后续封面失败也不能提交部分结果或改写源文件。
    """
    source = tmp_path / "seed.flac"
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", source)
    target = tmp_path / "library.flac"
    os.link(source, target) if link_type == "hardlink" else target.symlink_to(source)
    before = source.read_bytes()
    monkeypatch.setattr(AudioMetadataHelper, "_write_cover", Mock(side_effect=OSError("磁盘写入失败")))

    assert not AudioMetadataHelper.write(target, MusicInfo(title="New"), cover_data=b"cover")

    assert source.read_bytes() == before and target.read_bytes() == before
    assert os.path.samefile(source, target)
    assert not list(tmp_path.glob(".*.mp-audio-partial"))


def test_disabled_metadata_outputs_do_not_detach_hardlink(tmp_path):
    """
    全部输出关闭时无需复制音频，保留原有链接及空间节约。
    """
    source = tmp_path / "seed.flac"
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", source)
    target = tmp_path / "library.flac"
    os.link(source, target)

    assert AudioMetadataHelper.write(target, MusicInfo(title="New"), write_tags=False)
    assert os.path.samefile(source, target)


@pytest.mark.parametrize("container", ["wav", "dsf", "flac", "mp3", "m4a"])
@pytest.mark.parametrize("overwrite", [True, False])
@pytest.mark.parametrize("with_cover", [False, True])
def test_unchanged_metadata_keeps_existing_link(tmp_path, monkeypatch, container, overwrite, with_cover):
    """
    没有实际标签变化时保留硬链接，不能无故永久复制整张专辑占用空间。
    """
    source = _audio_file(tmp_path, container)
    info = MusicInfo(title="Existing", artists=["Artist"], album="Album", track_number=1, disc_number=1)
    assert AudioMetadataHelper.write(source, info, cover_data=_COVER if with_cover else None)
    target = tmp_path / f"library.{container}"
    os.link(source, target)
    monkeypatch.setattr("app.application.audio.shutil.copy2", Mock(side_effect=AssertionError("完整标签不应复制音频")))

    assert AudioMetadataHelper.write(target, info, overwrite=overwrite, cover_data=_COVER if with_cover else None, cover_overwrite=False)

    assert os.path.samefile(source, target)
    assert not list(tmp_path.glob(".*.mp-audio-partial"))


def test_read_only_seed_permissions_are_preserved(tmp_path):
    """
    PT源只读也能补写独立目标，只读权限和源文件内容均保持原样。
    """
    source = _audio_file(tmp_path, "flac")
    source.chmod(0o444)
    target = tmp_path / "library.flac"
    os.link(source, target)
    before = source.read_bytes()

    assert AudioMetadataHelper.write(target, MusicInfo(title="New"))

    assert source.read_bytes() == before and source.stat().st_mode & 0o777 == 0o444
    assert FLAC(target)["title"] == ["New"]


@pytest.mark.parametrize("visible_mode", [0o000, 0o200, 0o040, 0o444, 0o640, 0o777])
@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
@pytest.mark.parametrize("container", ["flac", "m4a"])
@pytest.mark.parametrize("write_tags", [False, True])
def test_mapped_seed_permissions_leave_detached_audio_readable(
        tmp_path, monkeypatch, visible_mode, link_type, container, write_tags):
    """
    模拟挂载层映射的权限，标签或封面写入后的副本至少可读写且不改源权限。
    """
    source = _audio_file(tmp_path, container)
    source.chmod(0o640)
    target = tmp_path / f"library.{container}"
    os.link(source, target) if link_type == "hardlink" else target.symlink_to(source)
    before = source.read_bytes()
    original_stat = Path.stat
    source_stat = source.stat()

    def mapped_stat(path, *args, **kwargs):
        """
        只映射源 inode 的可见 mode，实际读取仍由宿主权限模拟 NAS ACL 放行。
        """
        result = original_stat(path, *args, **kwargs)
        if (result.st_dev, result.st_ino) == (source_stat.st_dev, source_stat.st_ino):
            values = {name: getattr(result, name) for name in dir(result) if name.startswith("st_")}
            values["st_mode"] = (result.st_mode & ~0o777) | visible_mode
            return SimpleNamespace(**values)
        return result

    monkeypatch.setattr(Path, "stat", mapped_stat)

    assert AudioMetadataHelper.write(
        target, MusicInfo(title="New"), write_tags=write_tags,
        cover_data=None if write_tags else _COVER, cover_mime="image/png")

    assert source.read_bytes() == before
    assert original_stat(source).st_mode & 0o777 == 0o640
    assert target.stat().st_mode & 0o777 == visible_mode | 0o600
    assert not target.is_symlink() and not source.samefile(target)
    with target.open("rb") as stream:
        audio = MutagenFile(fileobj=stream, filename="audio")
    if write_tags:
        assert AudioMetadataHelper.read_tags(target).title == "New"
    elif isinstance(audio, FLAC):
        assert audio.pictures[0].data == _COVER
    else:
        assert bytes(audio.tags["covr"][0]) == _COVER
    assert not list(tmp_path.glob(".*.mp-audio-partial"))


def test_concurrent_destination_change_cancels_replacement(tmp_path, monkeypatch):
    """
    目标被另一整理过程替换时不提交过时副本，也不覆盖另一过程的新内容。
    """
    source = _audio_file(tmp_path, "flac")
    target = tmp_path / "library.flac"
    os.link(source, target)
    before = source.read_bytes()

    def change_destination(**_kwargs):
        """
        在临时副本写完标签后模拟另一个进程更新目录项。
        """
        target.unlink()
        target.write_bytes(b"concurrent")

    monkeypatch.setattr(AudioMetadataHelper, "_write_cover", change_destination)

    assert not AudioMetadataHelper.write(target, MusicInfo(title="New"), cover_data=_COVER)

    assert source.read_bytes() == before and target.read_bytes() == b"concurrent"
    assert not list(tmp_path.glob(".*.mp-audio-partial"))


@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
def test_lyricsfile_overwrite_keeps_seed_sidecar(tmp_path, link_type):
    """
    Lyricsfile覆盖也须替换目标目录项，不能穿透从下载目录复制的链接。
    """
    source = tmp_path / "seed.lyricsfile.yaml"
    source.write_text("original", encoding="utf-8")
    audio_path = tmp_path / "library.flac"
    target = audio_path.with_suffix(".lyricsfile.yaml")
    os.link(source, target) if link_type == "hardlink" else target.symlink_to(source)
    chain = object.__new__(ScrapingChain)

    assert chain._write_music_lyricsfile_sidecar(
        FileItem(storage="local", path=str(audio_path), name=audio_path.name, type="file"), audio_path, "updated")

    assert source.read_text(encoding="utf-8") == "original"
    assert target.read_text(encoding="utf-8") == "updated\n"


@pytest.mark.parametrize("model", [MusicInfo, MetaMusic])
@pytest.mark.parametrize("years,expected", [
    ({"year": 2003, "original_year": 2003}, "2003"),
    ({"year": "2003", "original_year": 2003}, "2003"),
    ({"original_year": 2003}, "2003"),
    ({"year": 2004}, "2004"),
    ({"release_year": 2020, "original_year": 2003}, "2020"),
    ({"year": 2004, "release_year": 2020, "original_year": 2003}, "2020"),
])
def test_available_year_fills_date_and_preserves_original_year(tmp_path, model, years, expected):
    """
    DATE 优先使用发行年，其次展示年和首发年；首发年仍独立写入 ORIGINALDATE。
    """
    path = _audio_file(tmp_path, "flac")
    music = model(title="Album", music_type="album", **years)
    original = music.to_dict()
    assert AudioMetadataHelper.write(path, music)
    tags = FLAC(path)
    assert tags["date"] == [expected]
    if years.get("original_year"):
        assert tags["originaldate"] == [str(years["original_year"])]
    else:
        assert "originaldate" not in tags
    read_back = AudioMetadataHelper.read_tags(path)
    assert (read_back.year, read_back.release_year) == (int(expected), int(expected))
    assert read_back.original_year == years.get("original_year")
    assert music.to_dict() == original


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("legacy_date", ["2019", "2019-11-18"])
def test_year_alias_is_copied_to_missing_date_without_losing_precision(tmp_path, overwrite, legacy_date):
    """
    只有 YEAR 的真实 FLAC 必须补出 DATE，保留同年完整日期且再次写入不改文件。
    """
    path = _audio_file(tmp_path, "flac")
    tags = FLAC(path)
    tags.update(year=[legacy_date], originaldate=["2019"])
    tags.save()
    music = MusicInfo(year=2019, original_year=2019)

    assert AudioMetadataHelper._tag_updates(FLAC(path), music, overwrite) == {"date": [legacy_date]}
    assert AudioMetadataHelper.write(path, music, overwrite=overwrite)

    tags = FLAC(path)
    assert tags["date"] == tags["year"] == [legacy_date]
    assert tags["originaldate"] == ["2019"]
    before = path.read_bytes()
    assert AudioMetadataHelper.write(path, music, overwrite=overwrite)
    assert path.read_bytes() == before


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("existing_date", [None, "2018-05-01"])
def test_year_alias_respects_date_precedence_and_overwrite_policy(tmp_path, overwrite, existing_date):
    """
    DATE 优先于 YEAR；补缺保留已有年份，覆盖时允许改为新识别的发行年。
    """
    path = _audio_file(tmp_path, "flac")
    tags = FLAC(path)
    tags["year"] = ["2019-11-18"]
    if existing_date:
        tags["date"] = [existing_date]
    tags.save()

    assert AudioMetadataHelper.write(path, MusicInfo(release_year=2020), overwrite=overwrite)

    tags = FLAC(path)
    assert tags["date"] == ["2020" if overwrite else existing_date or "2019-11-18"]
    assert tags["year"] == ["2019-11-18"]


@pytest.mark.parametrize("mode", ["copy", "link", "softlink"])
@pytest.mark.parametrize("manual_directory", [False, True])
def test_real_transfer_followed_by_scrape_preserves_seed_and_updates_library(tmp_path, monkeypatch, mode, manual_directory):
    """
    真实规划、存储执行及刮削入口串联后，补写只作用于最终命名的媒体库文件。
    """
    source = _audio_file(tmp_path, "flac")
    before = source.read_bytes()
    storage = LocalStorage()
    source_item = storage.get_item(source)
    meta = MetaMusic(title="Song", album="Album", artists=["Artist"], album_artist="Artist", year=2004, track_number=1)
    info = MusicInfo.from_meta(meta)
    info.cover_url = "https://example.invalid/cover.png"
    planning_input = TransferPlanningInput(source_fileitem=source_item.model_dump(mode="json"), target_storage="local",
                                           target_path=str(tmp_path / "library"), requested_transfer_type=mode, need_rename=True,
                                           options={"music_target_path": str(tmp_path / "library")} if manual_directory else {})
    monkeypatch.setattr("app.modules.filemanager.transhandler.eventmanager.send_event", Mock(return_value=None))
    handler = TransHandler()
    checkpoint = handler.plan_transfer(planning_input, meta=meta, mediainfo=info, source_oper=storage,
                                       target_storage="local", target_path=tmp_path / "library", transfer_type=mode,
                                       need_scrape=True, need_rename=True, need_notify=False, overwrite_mode="never",
                                       episodes_info=None, preview=False)
    result = handler.execute_transfer_plan(checkpoint, meta=meta, mediainfo=info, source_oper=storage, target_oper=storage)
    assert result.success, result.message
    target = Path(checkpoint.final_target_path)
    assert target.name == "01 - Song.flac"
    if manual_directory:
        assert target.parent == tmp_path / "library"
    if mode != "copy":
        assert source.samefile(target)

    chain = object.__new__(ScrapingChain)
    chain.storagechain = SimpleNamespace(download_file=storage.download)
    chain.scraping_policies = SimpleNamespace(option=lambda _target, kind: SimpleNamespace(is_skip=kind == "lyrics", is_overwrite=True))
    monkeypatch.setattr(chain, "_download_music_cover", lambda _url: (_COVER, "image/png"))

    success, message = chain.scrape_music_metadata(storage.get_item(target), mediainfo=info)

    assert success, message
    assert source.read_bytes() == before
    assert not source.samefile(target) and not target.is_symlink()
    tags = FLAC(target)
    assert (tags["title"], tags["album"], tags["artist"]) == (["Song"], ["Album"], ["Artist"])
    assert tags.pictures[0].data == _COVER


def test_native_ape_tags_keep_standard_names_and_identity_namespaces(tmp_path):
    """
    真实APEv2标签块保存后可按播放器通用键读回；此例不宣称验证APE音频解码。
    """
    class ApeTagFile:
        """
        把原生APEv2标签块交给通用音频写入逻辑，不伪造标签映射行为。
        """

        def __init__(self):
            """
            创建尚未附着音频的真实APEv2标签块。
            """
            self.tags = APEv2()

        def __setitem__(self, key, value):
            """
            由Mutagen负责原生字段编码和校验。
            """
            self.tags[key] = value

        def save(self, path):
            """
            写入实际APEv2二进制结构以验证读写回环。
            """
            self.tags.save(path)

    path = tmp_path / "native-ape-tags"
    path.touch()
    info = MusicInfo(title="Song", album_artist="Artist", year=2020, original_year=2003, track_number=2, total_tracks=8,
                     media_source="musicbrainz", media_id=_RECORDING, musicbrainz_release_id=_RELEASE,
                     musicbrainz_release_group_id=_GROUP, musicbrainz_release_track_id=_TRACK)
    AudioMetadataHelper._write_tag_values(ApeTagFile(), info, True, path)
    tags = APEv2(path)
    assert str(tags["Album Artist"]) == "Artist" and str(tags["Track"]) == "2/8"
    assert str(tags["Originalyear"]) == "2003"
    assert "MusicBrainz Track Id" not in tags
    readable = AudioMetadataHelper._readable_tags(tags)
    assert AudioMetadataHelper._values(readable, "musicbrainz_trackid") == [_RECORDING]
    assert AudioMetadataHelper._values(readable, "musicbrainz_albumid") == [_RELEASE]
    assert AudioMetadataHelper._values(readable, "musicbrainz_releasegroupid") == [_GROUP]
    assert AudioMetadataHelper._values(readable, "musicbrainz_releasetrackid") == [_TRACK]
    reloaded = ApeTagFile()
    reloaded.tags = tags
    assert not AudioMetadataHelper._needs_tag_write(reloaded, info, True)


@pytest.mark.parametrize("container", ["wav", "dsf", "flac", "mp3", "m4a"])
def test_writing_other_fields_preserves_more_precise_tag_dates(tmp_path, container):
    """
    改曲名时不能把已有完整日期截断成年份；各容器都保留同年日期的精度。
    """
    path = _audio_file(tmp_path, container)
    assert AudioMetadataHelper.write(path, MusicInfo(title="Old"))
    audio = MutagenFile(path)
    if isinstance(audio.tags, ID3):
        audio.tags.add(TDRC(encoding=3, text=["2020-06-01"]))
        audio.tags.add(TDOR(encoding=3, text=["2003-05-02"]))
    elif isinstance(audio, MP4):
        audio.tags["\xa9day"] = ["2020-06-01"]
        audio.tags["----:com.apple.iTunes:ORIGINALDATE"] = [b"2003-05-02"]
    else:
        audio["date"] = ["2020-06-01"]
        audio["originaldate"] = ["2003-05-02"]
    audio.save()

    assert AudioMetadataHelper.write(path, MusicInfo(title="New", year=2020, release_year=2020, original_year=2003))

    tags = AudioMetadataHelper._readable_tags(MutagenFile(path).tags)
    assert AudioMetadataHelper._values(tags, "title") == ["New"]
    assert AudioMetadataHelper._values(tags, "date") == ["2020-06-01"]
    assert AudioMetadataHelper._values(tags, "originaldate") == ["2003-05-02"]
