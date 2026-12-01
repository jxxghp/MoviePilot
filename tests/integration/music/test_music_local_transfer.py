"""
真实标签经过整理批次、用户分类和目标命名后无需在线识别。
"""

import hashlib
import shutil
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, Mock

import pytest
from mutagen.flac import FLAC

from app.application.audio import AudioMetadataHelper
from app.application.classification.execution import ClassificationExecutionService
from app.application.history import DownloadHistorySnapshot
from app.application.messaging.message import TemplateHelper
from app.application.music.artistnames import MusicArtistNameNormalizer
from app.application.transfer.history import success_fields
from app.application.transfer.workflow import TransferTask
from app.chain.media import MediaChain
from app.chain.transfer.music import MusicBatchContext, _finalize_music_group_context
from app.domain.context import MusicArtistInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.music import music_tags_are_usable
from app.modules.filemanager.transhandler import TransHandler
from app.runtime.config import ConfigModel, settings
from app.schemas.category import CategoryConfig, ClassificationPolicy
from app.schemas.file import FileItem
from app.schemas.system import TransferDirectoryConf
from app.schemas.transfer import ManualTransferResultData, TransferInfo
from app.schemas.types import MediaSource, MediaType
from tests.support.music.selection import _directory_item, _prepare_chain
from tests.support.transfer.files import bind_empty_history_repositories, make_fileitem, make_transfer_chain


def _tagged_files(directory: Path) -> list[Path]:
    """
    生成名字无意义且父目录年份错误的实际双碟 FLAC，身份由标签提供。
    """
    directory.mkdir()
    files = []
    for disc, title in ((1, "晴天"), (2, "愛在西元前")):
        path = directory / f"file-{disc}.flac"
        shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", path)
        audio = FLAC(path)
        audio.update({
            "title": [title], "artist": ["周杰倫"], "album": ["葉惠美"],
            "albumartist": ["周杰倫"], "date": ["2003"],
            "tracknumber": ["1"], "tracktotal": ["1"],
            "discnumber": [str(disc)], "disctotal": ["2"], "isrc": ["USQX91300105"],
        })
        audio.save()
        files.append(path)
    return files


def _classification_service():
    """
    提供自定义未分类去向和禁止调用的外部补充端口。
    """
    policy = ClassificationPolicy.model_validate({
        "schema_version": 2, "revision": 1, "enrichment_mode": "enrich_missing",
        "categories": [{"id": "music.local", "media_type": "音乐", "name": "收藏", "path": ["收藏"]}],
        "rules": [], "fallbacks": {"音乐": "music.local"},
    })
    runtime = SimpleNamespace(active_policy=lambda: policy, legacy_config=lambda: CategoryConfig())
    enrichment = Mock()
    enrichment.async_enrich = AsyncMock()
    return ClassificationExecutionService(runtime, enrichment=enrichment), enrichment


@pytest.mark.parametrize("source_artist", ["아이유", "아이유 (IU)", "아이유（IU）"])
def test_optional_artist_canonical_name_is_applied_before_local_transfer_naming(monkeypatch, tmp_path, source_artist):
    """
    开启规范名后，本地标签艺人会在整理上下文回写前匹配 MusicBrainz 名称。
    """
    chain = make_transfer_chain()
    chain.runtime_config = replace(chain.runtime_config, music_artist_canonical_name=True)
    chain._finalize_recognition_result = lambda info, **_kwargs: info
    monkeypatch.setattr(settings, "MUSIC_ARTIST_CANONICAL_NAME", True)
    monkeypatch.setattr(settings, "MUSIC_METADATA_TO_SIMPLIFIED", True)
    normalizer = MusicArtistNameNormalizer(
        repository=SimpleNamespace(
            find_by_artist_id=lambda _artist_id: [],
            find_by_alias_key=lambda _alias_key: [],
            save_artist=lambda *_args, **_kwargs: None,
        ),
        lookup_artist=lambda _artist_id: None,
        search_artists=lambda _name: [
            MusicArtistInfo(
                media_source=MediaSource.MusicBrainz,
                media_id="artist-1",
                name="IU",
                aliases=["아이유"],
            )
        ],
        debug=lambda _message: None,
    )
    monkeypatch.setattr(MediaChain, "_music_artist_name_normalizer", lambda _self: normalizer)

    meta = MetaMusic(title="좋은 날", album="Palette", artists=[source_artist], album_artist=source_artist)
    info = MusicInfo(title="좋은 날", album="Palette", artists=[source_artist], album_artist=source_artist)
    final_meta, final_info = _finalize_music_group_context(
        chain,
        MusicBatchContext(),
        make_fileitem("/music/track.flac"),
        meta,
        info,
        local=True,
        preserve_selection=False,
    )

    assert final_info.artists == ["IU"]
    assert final_info.album_artist == "IU"
    assert final_meta.artists == ["IU"]
    assert final_meta.album_artist == "IU"

    audio_path = tmp_path / "track.flac"
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", audio_path)
    assert AudioMetadataHelper.write(audio_path, final_info)
    tags = FLAC(audio_path)
    assert tags["artist"] == tags["albumartist"] == ["IU"]
    context = TemplateHelper().builder.build(
        meta=final_meta, mediainfo=final_info, file_extension=".flac", include_raw_objects=False,
    )
    target = TransHandler.get_rename_path(ConfigModel().MUSIC_RENAME_FORMAT, context, path=tmp_path / "library")
    assert target.relative_to(tmp_path / "library").parts[:2] == ("IU", "Palette")


@pytest.mark.parametrize("mtype", [None, MediaType.MUSIC])
@pytest.mark.parametrize("simplified", [False, True])
def test_complete_tags_preview_offline_and_preserve_custom_category(tmp_path, monkeypatch, mtype, simplified):
    """
    真实标签离线整理遵守简体开关和自定义分类，双碟不碰撞且源内容不变。
    """
    monkeypatch.setattr(settings, "MUSIC_METADATA_TO_SIMPLIFIED", simplified)
    source = tmp_path / "2022-wrong-name"
    paths = _tagged_files(source)
    hashes = [hashlib.sha256(path.read_bytes()).digest() for path in paths]
    items = [make_fileitem(str(path)) for path in paths]
    chain = make_transfer_chain()
    bind_empty_history_repositories(chain)
    chain.eventmanager = SimpleNamespace(send_event=lambda *_args, **_kwargs: None)
    service, enrichment = _classification_service()
    chain.classification_service = service
    monkeypatch.setattr(chain, "_TransferChain__get_trans_fileitems", lambda *_args, **_kwargs: [(item, False) for item in items])
    monkeypatch.setattr(chain, "_TransferChain__put_to_jobview", lambda _task: True)
    monkeypatch.setattr(chain, "_register_scrape_batch_task", lambda _task: None)
    monkeypatch.setattr(chain, "_close_scrape_batch", lambda _batch: None)
    monkeypatch.setattr("app.chain.transfer.workflow.StorageChain.get_item", lambda _self, item: item)
    monkeypatch.setattr("app.chain.transfer.workflow.get_configured_system_config", lambda: SimpleNamespace(get=lambda _key: None))
    monkeypatch.setattr("app.modules.filemanager.transhandler.eventmanager.send_event", Mock(return_value=None))
    online = []
    for name in ("recognize_music_album_directory", "recognize_music_by_path", "recognize_by_meta", "recognize_media"):
        operation = Mock(side_effect=AssertionError("完整标签整理不应请求在线识别"))
        monkeypatch.setattr(MediaChain, name, operation)
        online.append(operation)
    destinations = []

    def preview_plan(task, **_kwargs):
        """
        验证最终上下文的命名与真实标签写入一致，仅改动独立测试副本。
        """
        assert task.mediainfo.library_category == "收藏"
        assert task.mediainfo.media_id is None
        artist, album = ("周杰伦", "叶惠美") if simplified else ("周杰倫", "葉惠美")
        assert task.mediainfo.artists == [artist]
        assert task.mediainfo.album_artist == artist
        assert task.mediainfo.album == album
        assert task.mediainfo.isrc == "USQX91300105"
        assert (task.meta.title, task.meta.artists, task.meta.album, task.meta.album_artist) == (
            task.mediainfo.title, [artist], album, artist,
        )
        copy = tmp_path / f"scraped-{task.mediainfo.disc_number}.flac"
        shutil.copyfile(task.fileitem.path, copy)
        assert AudioMetadataHelper.write(copy, task.mediainfo)
        tags = FLAC(copy)
        assert tags["artist"] == tags["albumartist"] == [artist]
        assert tags["album"] == [album]
        expected_title = ("爱在西元前" if simplified else "愛在西元前") if task.mediainfo.disc_number == 2 else "晴天"
        assert tags["title"] == [expected_title]
        context = TemplateHelper().builder.build(
            meta=task.meta, mediainfo=task.mediainfo, file_extension=".flac", include_raw_objects=False,
        )
        target = TransHandler.get_rename_path(
            ConfigModel().MUSIC_RENAME_FORMAT, context, path=tmp_path / "library" / "收藏",
        )
        destinations.append(target.relative_to(tmp_path / "library").as_posix())
        return TransferInfo(success=True, fileitem=task.fileitem, target_item=make_fileitem(str(target)))

    monkeypatch.setattr(chain, "_plan_checkpoint_and_execute", preview_plan)
    state, preview = chain.do_transfer(
        fileitem=FileItem(storage="local", path=str(source) + "/", type="dir", name=source.name),
        target_directory=TransferDirectoryConf(
            library_path=str(tmp_path / "library"), library_storage="local", library_category_folder=True,
        ),
        mtype=mtype, force=True, preview=True,
    )

    assert state is True
    assert preview["summary"] == {"total": 2, "success": 2, "failed": 0}
    projected = ManualTransferResultData.model_validate(preview)
    assert {item.music.status for item in projected.items} == {"local_tags"}
    assert {item.music.read_status for item in projected.items} == {"tags"}
    assert len({item.music.group_id for item in projected.items}) == 1
    assert {item.music.group_size for item in projected.items} == {2}
    assert all(not item.music.online_confirmed and item.source_storage == "local" for item in projected.items)
    assert [item.music.disc_number for item in projected.items] == [1, 2]
    assert [item.source_item.path for item in projected.items] == [str(path) for path in paths]
    artist, album = ("周杰伦", "叶惠美") if simplified else ("周杰倫", "葉惠美")
    second_title = "爱在西元前" if simplified else "愛在西元前"
    assert destinations == [
        f"收藏/{artist}/{album} (2003)/Disc 1/01 - 晴天.flac",
        f"收藏/{artist}/{album} (2003)/Disc 2/01 - {second_title}.flac",
    ]
    assert [hashlib.sha256(path.read_bytes()).digest() for path in paths] == hashes
    for operation in online:
        operation.assert_not_called()
    enrichment.enrich.assert_not_called()
    enrichment.async_enrich.assert_not_called()


@pytest.mark.parametrize("with_package_meta", [False, True])
@pytest.mark.parametrize("title_source", ["tag", "filename"])
@pytest.mark.parametrize("canonical", [False, True])
@pytest.mark.parametrize("media_source", [MediaSource.MusicBrainz, MediaSource.DoubanMusic])
@pytest.mark.parametrize("album", [None, "叶惠美"])
def test_album_download_identity_keeps_individual_file_titles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_package_meta: bool,
    title_source: str,
    canonical: bool,
    media_source: MediaSource,
    album: Optional[str],
) -> None:
    """
    无逐曲匹配的自动整专保留文件曲名、碟号、命名及历史标题，不污染共享下载身份。
    """
    monkeypatch.setattr(settings, "MUSIC_METADATA_TO_SIMPLIFIED", False)
    source = tmp_path / "download"
    paths = _tagged_files(source)
    titles = ["晴天", "愛在西元前"]
    if title_source == "filename":
        renamed = []
        for path, title in zip(paths, titles):
            audio = FLAC(path)
            del audio["title"]
            audio.save()
            renamed.append(path.rename(path.with_name(f"01 - {title}.flac")))
        paths = renamed
    hashes = [hashlib.sha256(path.read_bytes()).digest() for path in paths]
    items = [make_fileitem(str(path)) for path in paths]
    package = MusicInfo(
        media_source=media_source, media_id="album-1", music_type="album",
        title="叶惠美", album=album, artists=["周杰倫"], album_artist="周杰倫", year=2003,
        track_number=99, disc_number=9, total_discs=2,
    )
    package_meta = MetaMusic.from_music_info(package)
    package_meta.field_sources.update(title="remote", track_number="remote", disc_number="remote")
    history = DownloadHistorySnapshot(
        id=1, path=str(source), type=MediaType.MUSIC.value, title=package.title, music_type="album",
        note={"music": {"version": 1, "meta": package_meta.to_dict(), "media": package.to_dict()}},
    )
    original_package, original_meta = package.to_dict(), package_meta.to_dict()
    chain = _prepare_chain(monkeypatch, items)
    chain.eventmanager = SimpleNamespace(send_event=lambda *_args, **_kwargs: None)
    chain.runtime_config = replace(chain.runtime_config, music_artist_canonical_name=canonical)
    monkeypatch.setattr(chain, "_resolve_download_history", lambda **_kwargs: history)
    normalizer = Mock(spec=MusicArtistNameNormalizer)
    normalizer.normalize.side_effect = deepcopy
    monkeypatch.setattr(MediaChain, "_music_artist_name_normalizer", lambda _self: normalizer)
    destinations, history_titles, tasks = [], [], []

    def preview_plan(task: TransferTask, **_kwargs) -> TransferInfo:
        """
        经真实模板和成功历史投影检查逐文件结果，仅预览而不执行传输。
        """
        tasks.append(task)
        context = TemplateHelper().builder.build(
            meta=task.meta, mediainfo=task.mediainfo, file_extension=".flac", include_raw_objects=False,
        )
        target = TransHandler.get_rename_path(ConfigModel().MUSIC_RENAME_FORMAT, context, path=tmp_path / "library")
        destinations.append(target.relative_to(tmp_path / "library").as_posix())
        result = TransferInfo(success=True, fileitem=task.fileitem, target_item=make_fileitem(str(target)))
        history_titles.append(success_fields(task.fileitem, "copy", task.meta, task.mediainfo, result)["title"])
        return result

    monkeypatch.setattr(chain, "_plan_checkpoint_and_execute", preview_plan)
    state, preview = chain.do_transfer(
        fileitem=_directory_item(source),
        meta=package_meta if with_package_meta else None,
        mediainfo=package,
        mtype=MediaType.MUSIC,
        target_directory=TransferDirectoryConf(library_path=str(tmp_path / "library"), library_storage="local"),
        preview=True,
    )

    assert state is True
    assert preview["summary"] == {"total": 2, "success": 2, "failed": 0}
    assert [task.meta.title for task in tasks] == titles
    assert [task.mediainfo.title for task in tasks] == titles
    assert history_titles == titles
    assert [task.meta.disc_number for task in tasks] == [1, 2]
    assert [task.mediainfo.disc_number for task in tasks] == [1, 2]
    assert [task.meta.track_number for task in tasks] == [1, 1]
    assert [task.mediainfo.track_number for task in tasks] == [1, 1]
    assert [task.meta.field_sources["title"] for task in tasks] == [title_source, title_source]
    assert all(task.mediainfo.media_id == "album-1" and task.mediainfo.music_type == "album" for task in tasks)
    assert destinations == [
        "周杰倫/叶惠美 (2003)/Disc 1/01 - 晴天.flac",
        "周杰倫/叶惠美 (2003)/Disc 2/01 - 愛在西元前.flac",
    ]
    assert package.to_dict() == original_package
    assert package_meta.to_dict() == original_meta
    assert [hashlib.sha256(path.read_bytes()).digest() for path in paths] == hashes
    assert not (tmp_path / "library").exists()


@pytest.mark.parametrize("filename", ["01.flac", "Track 01.flac"])
@pytest.mark.parametrize("with_package_meta", [False, True])
def test_album_download_without_usable_track_title_stops_before_transfer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    with_package_meta: bool,
) -> None:
    """
    专辑身份不能替代缺失曲名，无标签的纯编号文件须在规划文件副作用前失败。
    """
    source = tmp_path / "download"
    source.mkdir()
    path = source / filename
    shutil.copyfile(Path(__file__).parents[2] / "fixtures/audio/silence.flac", path)
    original = path.read_bytes()
    chain = _prepare_chain(monkeypatch, [make_fileitem(str(path))])
    chain.eventmanager = SimpleNamespace(send_event=lambda *_args, **_kwargs: None)
    package = MusicInfo(
        media_source=MediaSource.MusicBrainz, media_id="album-1", music_type="album",
        title="叶惠美", album="叶惠美", artists=["周杰伦"],
    )
    plan = Mock(side_effect=AssertionError("缺少有效曲名时不能规划传输"))
    monkeypatch.setattr(chain, "_plan_checkpoint_and_execute", plan)
    monkeypatch.setattr(MediaChain, "_music_artist_name_normalizer", lambda _self: None)

    state, preview = chain.do_transfer(
        fileitem=_directory_item(source), meta=MetaMusic.from_music_info(package) if with_package_meta else None,
        mediainfo=package, mtype=MediaType.MUSIC, preview=True,
        target_directory=TransferDirectoryConf(library_path=str(tmp_path / "library"), library_storage="local"),
    )

    assert state is False
    assert preview["summary"] == {"total": 1, "success": 0, "failed": 1}
    assert "无法确定曲名" in str(preview)
    plan.assert_not_called()
    assert path.read_bytes() == original
    assert not (tmp_path / "library").exists()


@pytest.mark.parametrize("field,value", [
    ("title", "Track 01"), ("title", "01"), ("title", "Unknown"), ("title", "坏\ufffd名"),
    ("title", "www.example.test"), ("album", None), ("artists", []), ("album", "Unknown Album"),
])
def test_incomplete_or_placeholder_tags_require_more_evidence(field, value):
    """
    路径可补字段不能使不完整或占位标签获得直接整理资格。
    """
    meta = MetaMusic(title="晴天", artists=["周杰伦"], album="叶惠美")
    setattr(meta, field, value)

    assert music_tags_are_usable(meta) is False


def test_complete_tags_do_not_require_year_or_remote_id():
    """
    真实名称足以本地整理，数字专辑名与未知年份不构成失败。
    """
    meta = MetaMusic(title="Welcome to New York", artists=["Taylor Swift"], album="1989")

    assert music_tags_are_usable(meta) is True
