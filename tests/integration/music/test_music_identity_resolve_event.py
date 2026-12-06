"""
验证音乐身份解析链式事件：插件只回 MusicBrainz ID，宿主取专辑详情后原生逐曲对位，
成功按手动选定发行版语义合并，任何失败静默回落。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.chain.transfer.music import (
    MusicBatchContext,
    _apply_cue_music_context,
    _apply_plugin_identity,
    _apply_plugin_music_identity_context,
    _finalize_music_group_context,
    _plugin_identity_ids,
    _resolve_plugin_music_identity,
)
from app.domain.context import MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.schemas.event import MusicIdentityResolveEventData
from app.schemas.file import FileItem
from app.schemas.types import ChainEventType, MediaSource

RELEASE_GROUP_ID = "11111111-2222-3333-4444-555555555555"
RELEASE_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_RELEASE_GROUP_ID = "99999999-8888-7777-6666-555555555555"


class _FakeEventManager:
    """
    记录链式事件广播并返回预设结果的同步事件管理器。
    """

    def __init__(self, result=None, *, enabled: bool = True, error=None) -> None:
        self.enabled = enabled
        self.result = result
        self.error = error
        self.sent: list[tuple[ChainEventType, MusicIdentityResolveEventData]] = []

    def check(self, event_type: ChainEventType) -> bool:
        """
        返回预设的订阅状态。
        """
        return self.enabled

    def send_event(self, event_type: ChainEventType, payload: MusicIdentityResolveEventData):
        """
        记录广播载荷并返回预设事件结果。
        """
        self.sent.append((event_type, payload))
        if self.error:
            raise self.error
        return self.result


def _fake_media_chain(album=None, *, aligned=None, album_error=None, align_error=None):
    """
    构造隔离网络的原生专辑链桩，分别记录取详情与逐曲对位调用。

    ``_align_selected_music_album`` 以静态方法暴露，宿主按 ``MediaChain._align_selected_music_album``
    的类方法调用方式传入全部位置参数。
    """
    calls = {"album": [], "align": []}

    class _FakeMediaChain:
        def get_music_album(self, media_source, media_id, musicbrainz_release_id=None):
            """
            返回预设专辑详情；异常对象按运行时异常抛出。
            """
            calls["album"].append((media_source, media_id, musicbrainz_release_id))
            if album_error:
                raise album_error
            return album

        @staticmethod
        def _align_selected_music_album(files, album_info, *, track_match="strict"):
            """
            返回预设逐曲对位结果；异常对象按运行时异常抛出。
            """
            calls["align"].append((files, album_info, track_match))
            if align_error:
                raise align_error
            return {} if aligned is None else aligned

    return _FakeMediaChain, calls


def _owner(media_chain=None):
    """
    提供可断言的曲目合并桩与宿主媒体链工厂接缝。
    """
    owner = SimpleNamespace()
    owner._merge_music_track_context = MagicMock(return_value=("merged-meta", "merged-info"))
    owner._transfer_media_chain = lambda: media_chain() if media_chain else None
    return owner


def _file_item(file_path) -> FileItem:
    """
    构造本地音频文件项。
    """
    return FileItem(
        storage="local",
        path=file_path.as_posix(),
        type="file",
        name=file_path.name,
        basename=file_path.stem,
        extension=file_path.suffix.lstrip("."),
        size=1024,
    )


def _meta(**overrides) -> MetaMusic:
    """
    构造标签齐全但署名为脏值的音乐元数据。
    """
    values = dict(
        title="Dirty Track",
        artists=["Dirty Artist"],
        album="Dirty Album",
        album_artist="Dirty Artist",
        year=2004,
        track_number=7,
        disc_number=2,
        duration=200,
        album_type="Album",
        music_type="album",
        isrc="CN-A01-24-00001",
        field_sources={
            "title": "tag",
            "artists": "tag",
            "album": "tag",
            "album_artist": "tag",
            "year": "tag",
            "track_number": "tag",
            "disc_number": "tag",
        },
    )
    values.update(overrides)
    return MetaMusic(**values)


def _album(tracks=None):
    """
    构造带曲目的 MusicBrainz 专辑详情桩。
    """
    return SimpleNamespace(tracks=[SimpleNamespace()] if tracks is None else tracks)


def _info(file_path, *, media_id="recording-1") -> MusicInfo:
    """
    构造原生逐曲对位返回的单曲信息。
    """
    return MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id=media_id,
        title="Correct Track",
        artists=["Correct Artist"],
        album="Correct Album",
        album_artist="Correct Artist",
        music_type="album",
        album_type="Album",
        year=2004,
        disc_number=1,
        track_number=3,
        musicbrainz_release_group_id=RELEASE_GROUP_ID,
        field_sources={
            "title": "remote",
            "disc_number": "remote",
            "track_number": "remote",
        },
    )


def _aligned(file_path, info) -> dict[str, MusicInfo]:
    """
    构造以 resolved 路径为键的逐曲对位结果。
    """
    return {str(file_path.resolve()): info}


def _plugin_event(release_group_id=None, release_id=None, source="MBPlugin"):
    """
    模拟链式事件处理后的插件回写结果。
    """
    payload = MusicIdentityResolveEventData(
        release_group_id=release_group_id,
        release_id=release_id,
        source=source,
    )
    return SimpleNamespace(event_data=payload)


def _hint(release_group_id=RELEASE_GROUP_ID, release_id=None, mediainfo=None) -> dict:
    """
    构造宿主解析后的插件身份提示。
    """
    return {
        "release_group_id": release_group_id,
        "release_id": release_id,
        "mediainfo": mediainfo,
        "source": "MBPlugin",
    }


def _mediainfo(**overrides) -> dict:
    """
    构造插件回写的专辑级字段包。
    """
    values = {
        "title": "Fallback Track",
        "artists": ["Fallback Artist"],
        "album": "Fallback Album",
        "album_artist": "Fallback Artist",
        "year": 2004,
        "album_type": "Album",
        "music_type": "album",
    }
    values.update(overrides)
    return values


def _owner_merging(media_chain=None):
    """
    提供返回合并入参的曲目合并桩、识别收口桩与宿主媒体链工厂接缝。
    """
    owner = SimpleNamespace()
    owner._merge_music_track_context = MagicMock(
        side_effect=lambda meta, info, selected_release: (meta, info),
    )
    owner._finalize_recognition_result = MagicMock(side_effect=lambda info, **kwargs: info)
    owner._transfer_media_chain = lambda: media_chain() if media_chain else None
    return owner


def test_resolve_skips_without_subscribing(monkeypatch, tmp_path) -> None:
    """
    eventmanager.check 为假时返回 None 且不广播事件。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    events = _FakeEventManager(_plugin_event(release_group_id=RELEASE_GROUP_ID), enabled=False)
    monkeypatch.setattr("app.chain.transfer.music.eventmanager", events)

    hint = _resolve_plugin_music_identity(_owner(), _file_item(file_path), file_path, _meta(), 10)

    assert hint is None
    assert events.sent == []


def test_resolve_ignores_empty_ids(monkeypatch, tmp_path) -> None:
    """
    插件回写的两个 ID 都为空时视为未参与。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    events = _FakeEventManager(_plugin_event())
    monkeypatch.setattr("app.chain.transfer.music.eventmanager", events)

    hint = _resolve_plugin_music_identity(_owner(), _file_item(file_path), file_path, _meta(), 10)

    assert hint is None
    assert len(events.sent) == 1


def test_resolve_rejects_invalid_uuid(monkeypatch, tmp_path) -> None:
    """
    插件返回非法 ID 时拒绝并记录 warning。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    events = _FakeEventManager(_plugin_event(release_group_id="not-a-uuid"))
    warnings: list[str] = []
    fake_logger = SimpleNamespace(
        info=lambda message: None,
        debug=lambda message: None,
        warning=lambda message: warnings.append(message),
    )
    monkeypatch.setattr("app.chain.transfer.music.eventmanager", events)
    monkeypatch.setattr("app.chain.transfer.music.logger", fake_logger)

    hint = _resolve_plugin_music_identity(_owner(), _file_item(file_path), file_path, _meta(), 10)

    assert hint is None
    assert any("合法 MusicBrainz ID" in message for message in warnings)


def test_resolve_returns_valid_hint(monkeypatch, tmp_path) -> None:
    """
    插件返回合法 rgid 时解析为宿主可用的身份提示。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    events = _FakeEventManager(_plugin_event(release_group_id=RELEASE_GROUP_ID))
    monkeypatch.setattr("app.chain.transfer.music.eventmanager", events)

    hint = _resolve_plugin_music_identity(_owner(), _file_item(file_path), file_path, _meta(), 10)

    assert hint == {
        "release_group_id": RELEASE_GROUP_ID,
        "release_id": None,
        "mediainfo": None,
        "source": "MBPlugin",
    }
    event_type, payload = events.sent[0]
    assert event_type == ChainEventType.MusicIdentityResolve
    assert payload.track_count == 10
    assert payload.directory == str(file_path.parent)


def test_apply_identity_merges_as_selected_release(monkeypatch, tmp_path) -> None:
    """
    合法 rgid 取专辑详情并逐曲对位后，以手动选定发行版语义合并。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    album = _album()
    info = _info(file_path)
    fake_chain, calls = _fake_media_chain(album, aligned=_aligned(file_path, info))
    meta = _meta()
    owner = _owner(fake_chain)

    result = _apply_plugin_identity(owner, _file_item(file_path), file_path, meta, _hint())

    assert result == ("merged-meta", "merged-info")
    assert calls["album"] == [(MediaSource.MusicBrainz, RELEASE_GROUP_ID, None)]
    assert calls["align"] == [([file_path], album, "strict")]
    owner._merge_music_track_context.assert_called_once_with(meta, info, selected_release=True)


def test_apply_identity_uses_release_id_when_given(monkeypatch, tmp_path) -> None:
    """
    插件同时给出 rgid 与 release_id 时，取详情透传精确发行版 ID。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    album = _album()
    fake_chain, calls = _fake_media_chain(album, aligned=_aligned(file_path, _info(file_path)))

    _apply_plugin_identity(
        _owner(fake_chain), _file_item(file_path), file_path, _meta(),
        _hint(release_group_id=RELEASE_GROUP_ID, release_id=RELEASE_ID),
    )

    assert calls["album"] == [(MediaSource.MusicBrainz, RELEASE_GROUP_ID, RELEASE_ID)]


def test_apply_identity_falls_back_when_album_missing(monkeypatch, tmp_path) -> None:
    """
    专辑详情为空或无曲目时直接回落，不进入逐曲对位。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    hint = _hint()

    none_chain, none_calls = _fake_media_chain(None)
    assert _apply_plugin_identity(
        _owner(none_chain), _file_item(file_path), file_path, _meta(), hint,
    ) is None
    assert none_calls["align"] == []

    empty_chain, empty_calls = _fake_media_chain(_album(tracks=[]))
    assert _apply_plugin_identity(
        _owner(empty_chain), _file_item(file_path), file_path, _meta(), hint,
    ) is None
    assert empty_calls["align"] == []


def test_apply_identity_falls_back_when_track_missing(monkeypatch, tmp_path) -> None:
    """
    对位结果缺本文件或曲目缺少 media_id 时不采用插件身份。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    hint = _hint()

    missing_chain, _ = _fake_media_chain(_album(), aligned={})
    assert _apply_plugin_identity(
        _owner(missing_chain), _file_item(file_path), file_path, _meta(), hint,
    ) is None

    no_media_chain, _ = _fake_media_chain(
        _album(), aligned=_aligned(file_path, _info(file_path, media_id=None)),
    )
    assert _apply_plugin_identity(
        _owner(no_media_chain), _file_item(file_path), file_path, _meta(), hint,
    ) is None


def test_apply_identity_keeps_existing_different_identity(monkeypatch, tmp_path) -> None:
    """
    文件标签已有不同发行组时拒绝插件身份，且不取专辑详情。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, calls = _fake_media_chain(_album(), aligned=_aligned(file_path, _info(file_path)))
    meta = _meta(musicbrainz_release_group_id=OTHER_RELEASE_GROUP_ID)

    result = _apply_plugin_identity(
        _owner(fake_chain), _file_item(file_path), file_path, meta, _hint(),
    )

    assert result is None
    assert calls["album"] == []
    assert calls["align"] == []


def test_apply_identity_swallows_align_error(monkeypatch, tmp_path) -> None:
    """
    逐曲对位抛异常时静默回落，不向调用方抛出。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, _ = _fake_media_chain(_album(), align_error=RuntimeError("align boom"))

    assert _apply_plugin_identity(
        _owner(fake_chain), _file_item(file_path), file_path, _meta(), _hint(),
    ) is None


def test_apply_identity_b_success_ignores_mediainfo(monkeypatch, tmp_path) -> None:
    """
    逐曲对位成功时按手动选定发行版语义合并，不读取插件回写的 mediainfo。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    album = _album()
    info = _info(file_path)
    fake_chain, _ = _fake_media_chain(album, aligned=_aligned(file_path, info))
    owner = _owner_merging(fake_chain)
    meta = _meta()

    result = _apply_plugin_identity(
        owner, _file_item(file_path), file_path, meta,
        _hint(mediainfo=_mediainfo(album="Fallback Album")),
    )

    assert result == (meta, info)
    owner._merge_music_track_context.assert_called_once_with(meta, info, selected_release=True)
    owner._finalize_recognition_result.assert_not_called()
    assert "music_identity_authoritative" not in info.raw_data


def test_apply_identity_falls_back_to_mediainfo(monkeypatch, tmp_path) -> None:
    """
    B 段逐曲对位失败时，采用插件专辑级 mediainfo 作为权威身份兜底。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, _ = _fake_media_chain(_album(), aligned={})
    owner = _owner_merging(fake_chain)
    meta = _meta()

    result = _apply_plugin_identity(
        owner, _file_item(file_path), file_path, meta, _hint(mediainfo=_mediainfo()),
    )

    assert result is not None
    merged_meta, info = result
    assert merged_meta is meta
    assert info.media_source == MediaSource.MusicBrainz
    assert info.media_id == RELEASE_GROUP_ID
    assert info.raw_data["music_identity_authoritative"] is True
    assert info.raw_data["music_identity_source"] == "MBPlugin"
    owner._merge_music_track_context.assert_called_once_with(meta, info, selected_release=False)
    owner._finalize_recognition_result.assert_called_once_with(info, allow_enrichment=False)


def test_apply_identity_fallback_fills_missing_media_id(monkeypatch, tmp_path) -> None:
    """
    B 段失败且 mediainfo 缺少 media_id 时，以发行组 ID 补齐后仍可兜底。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, _ = _fake_media_chain(_album(), align_error=RuntimeError("align boom"))
    owner = _owner_merging(fake_chain)
    meta = _meta()

    result = _apply_plugin_identity(
        owner, _file_item(file_path), file_path, meta,
        _hint(mediainfo=_mediainfo(media_id=None)),
    )

    assert result is not None
    _, info = result
    assert info.media_id == RELEASE_GROUP_ID
    owner._merge_music_track_context.assert_called_once_with(meta, info, selected_release=False)


def test_apply_identity_falls_back_without_mediainfo(monkeypatch, tmp_path) -> None:
    """
    B 段失败且没有可用的专辑级兜底时返回 None，不触发识别收口。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, _ = _fake_media_chain(_album(), aligned={})
    owner = _owner_merging(fake_chain)

    result = _apply_plugin_identity(owner, _file_item(file_path), file_path, _meta(), _hint())

    assert result is None
    owner._merge_music_track_context.assert_not_called()
    owner._finalize_recognition_result.assert_not_called()


def test_apply_identity_swallows_invalid_mediainfo(monkeypatch, tmp_path) -> None:
    """
    mediainfo 不是合法字典时静默回落，不向调用方抛出。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    fake_chain, _ = _fake_media_chain(_album(), aligned={})
    owner = _owner_merging(fake_chain)

    result = _apply_plugin_identity(
        owner, _file_item(file_path), file_path, _meta(),
        _hint(mediainfo=["not", "a", "dict"]),
    )

    assert result is None
    owner._merge_music_track_context.assert_not_called()


def _finalize_owner():
    """
    构造仅覆盖专辑收口所需方法的所有者桩。
    """
    owner = SimpleNamespace()
    owner._get_file_key = lambda item: (item.storage, item.path)
    owner._is_audio_file = lambda item: True
    media_chain = SimpleNamespace(_simplify_recognized_music_info=lambda info: info)
    owner._transfer_media_chain = lambda: media_chain
    owner._finalize_recognition_result = lambda info, **kwargs: info
    owner.runtime_config = SimpleNamespace(music_artist_canonical_name=False)
    return owner


def _finalize_context(item: FileItem) -> MusicBatchContext:
    """
    构造具有多音轨标签共识的批次上下文。
    """
    key = (item.storage, item.path)
    evidence = _meta(
        album="Consensus Album",
        album_artist="Consensus Artist",
        total_discs=2,
        field_sources={"album": "album_tags", "album_artist": "album_tags", "total_discs": "album_tags"},
    )
    return MusicBatchContext(
        album_main_keys={key},
        album_evidence_by_main_key={key: evidence},
    )


def _finalize_inputs(item: FileItem) -> tuple[MetaMusic, MusicInfo]:
    """
    构造插件专辑级身份与本地逐曲证据并存的输入。
    """
    meta = _meta(
        title="Local Track",
        track_number=5,
        disc_number=1,
        album="Plugin Album",
        album_artist="Plugin Artist",
    )
    info = MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id=RELEASE_GROUP_ID,
        music_type="album",
        title="Plugin Track",
        album="Plugin Album",
        album_artist="Plugin Artist",
        album_type="Album",
        track_number=99,
        disc_number=9,
    )
    return meta, info


def test_finalize_authoritative_keeps_plugin_album_fields(monkeypatch, tmp_path) -> None:
    """
    authoritative 为真时本地专辑共识不得覆盖专辑字段，逐曲位置仍取本地文件。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    item = _file_item(file_path)
    meta, info = _finalize_inputs(item)

    final_meta, final_info = _finalize_music_group_context(
        _finalize_owner(), _finalize_context(item), item, meta, info,
        local=False, preserve_selection=False, authoritative=True,
    )

    assert final_meta.album == "Plugin Album"
    assert final_info.album == "Plugin Album"
    assert final_info.album_artist == "Plugin Artist"
    assert final_info.title == "Local Track"
    assert final_info.track_number == 5
    assert final_info.disc_number == 1


def test_finalize_default_applies_grouped_album_evidence(monkeypatch, tmp_path) -> None:
    """
    未标记 authoritative 时维持原行为：本地专辑共识覆盖专辑字段。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    item = _file_item(file_path)
    meta, info = _finalize_inputs(item)

    final_meta, final_info = _finalize_music_group_context(
        _finalize_owner(), _finalize_context(item), item, meta, info,
        local=False, preserve_selection=False,
    )

    assert final_meta.album == "Consensus Album"
    assert final_info.album == "Consensus Album"
    assert final_info.album_artist == "Consensus Artist"
    assert final_info.total_discs == 2
    assert final_info.title == "Local Track"
    assert final_info.track_number == 5


def test_plugin_identity_ids_reads_event_data_object() -> None:
    """
    事件返回对象携带 MusicIdentityResolveEventData 时原样读出四元组。
    """
    payload = MusicIdentityResolveEventData(
        release_group_id=RELEASE_GROUP_ID,
        release_id=RELEASE_ID,
        mediainfo={"album": "Fallback Album"},
        source="MBPlugin",
    )

    assert _plugin_identity_ids(SimpleNamespace(event_data=payload)) == (
        RELEASE_GROUP_ID,
        RELEASE_ID,
        {"album": "Fallback Album"},
        "MBPlugin",
    )


def test_plugin_identity_ids_reads_dict_payload() -> None:
    """
    event_data 为普通字典时也读出 ID，缺失来源回落为未知插件。
    """
    result = SimpleNamespace(
        event_data={
            "release_group_id": RELEASE_GROUP_ID,
            "release_id": RELEASE_ID,
            "mediainfo": {"album": "Fallback Album"},
        },
    )

    assert _plugin_identity_ids(result) == (
        RELEASE_GROUP_ID,
        RELEASE_ID,
        {"album": "Fallback Album"},
        "未知插件",
    )


def test_plugin_identity_ids_defaults_without_event_data() -> None:
    """
    返回对象为空或缺少 event_data 时统一回落为空身份。
    """
    assert _plugin_identity_ids(None) == (None, None, None, "未知插件")
    assert _plugin_identity_ids(SimpleNamespace()) == (None, None, None, "未知插件")


def test_resolve_swallows_event_error(monkeypatch, tmp_path) -> None:
    """
    事件广播抛异常时记录 warning 并返回 None，不向调用方抛出。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    events = _FakeEventManager(error=RuntimeError("event boom"))
    warnings: list[str] = []
    fake_logger = SimpleNamespace(
        info=lambda message: None,
        debug=lambda message: None,
        warning=lambda message: warnings.append(message),
    )
    monkeypatch.setattr("app.chain.transfer.music.eventmanager", events)
    monkeypatch.setattr("app.chain.transfer.music.logger", fake_logger)

    hint = _resolve_plugin_music_identity(_owner(), _file_item(file_path), file_path, _meta(), 10)

    assert hint is None
    assert any("插件音乐身份解析失败" in message for message in warnings)


def _remote_file_item(file_path) -> FileItem:
    """
    构造存储位置非本地的音频文件项。
    """
    return FileItem(
        storage="webdav",
        path=file_path.as_posix(),
        type="file",
        name=file_path.name,
        basename=file_path.stem,
        extension=file_path.suffix.lstrip("."),
        size=1024,
    )


def _plugin_context(owner, file_item, file_path, file_meta, task_mediainfo=None):
    """
    以空批次上下文调用插件身份应用入口。
    """
    return _apply_plugin_music_identity_context(
        owner,
        task_mediainfo=task_mediainfo,
        batch_context=MusicBatchContext(),
        file_item=file_item,
        file_path=file_path,
        file_meta=file_meta,
    )


def test_plugin_context_skips_when_task_mediainfo_present(tmp_path) -> None:
    """
    已存在识别结果时不广播插件身份事件。
    """
    file_path = tmp_path / "album" / "01 track.flac"

    assert _plugin_context(
        _owner(), _file_item(file_path), file_path, _meta(), task_mediainfo=_info(file_path),
    ) is None


def test_plugin_context_skips_non_meta_and_remote_storage(tmp_path) -> None:
    """
    本地元数据缺失或文件不在本地存储时不广播插件身份事件。
    """
    file_path = tmp_path / "album" / "01 track.flac"

    assert _plugin_context(
        _owner(), _file_item(file_path), file_path, {"title": "not meta"},
    ) is None
    assert _plugin_context(
        _owner(), _remote_file_item(file_path), file_path, _meta(),
    ) is None


def test_plugin_context_returns_none_when_identity_unresolved(monkeypatch, tmp_path) -> None:
    """
    插件未给出可用身份时返回 None。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    apply_identity = MagicMock()
    monkeypatch.setattr("app.chain.transfer.music._resolve_plugin_music_identity", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.chain.transfer.music._apply_plugin_identity", apply_identity)

    assert _plugin_context(_owner(), _file_item(file_path), file_path, _meta()) is None
    apply_identity.assert_not_called()


def test_plugin_context_returns_applied_identity(monkeypatch, tmp_path) -> None:
    """
    合法身份提示且逐曲身份应用成功时原样返回合并结果。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    meta = _meta()
    expected = (meta, _info(file_path))
    monkeypatch.setattr(
        "app.chain.transfer.music._resolve_plugin_music_identity",
        lambda *args, **kwargs: _hint(),
    )
    apply_identity = MagicMock(return_value=expected)
    monkeypatch.setattr("app.chain.transfer.music._apply_plugin_identity", apply_identity)

    assert _plugin_context(_owner(), _file_item(file_path), file_path, meta) == expected
    apply_identity.assert_called_once()
    assert apply_identity.call_args.args[4] == _hint()


def test_plugin_context_logs_debug_when_identity_not_applied(monkeypatch, tmp_path) -> None:
    """
    插件身份未通过对位时返回 None 并打 debug 日志。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    debug_messages: list[str] = []
    fake_logger = SimpleNamespace(
        info=lambda message: None,
        debug=lambda message: debug_messages.append(message),
        warning=lambda message: None,
    )
    monkeypatch.setattr("app.chain.transfer.music._resolve_plugin_music_identity", lambda *args, **kwargs: _hint())
    monkeypatch.setattr("app.chain.transfer.music._apply_plugin_identity", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.chain.transfer.music.logger", fake_logger)

    assert _plugin_context(_owner(), _file_item(file_path), file_path, _meta()) is None
    assert any("未通过对位" in message for message in debug_messages)


def test_cue_context_without_selection_copies_cue_meta() -> None:
    """
    未选中上下文时整体采用 CUE 元数据，且不影响原对象。
    """
    cue_meta = _meta(
        title="Cue Track",
        music_layout="tracks",
        cue_filename="disc.cue",
        cue_tracks=[{"number": 1}],
    )

    result = _apply_cue_music_context(None, None, cue_meta, selected_context=False)

    assert result is not cue_meta
    assert result.title == "Cue Track"
    assert result.music_layout == "tracks"
    assert result.cue_filename == "disc.cue"
    assert result.cue_tracks == [{"number": 1}]


def test_cue_context_image_cue_requires_album_identity(tmp_path) -> None:
    """
    整轨 CUE 搭配非专辑识别结果时清空曲序并提示选择专辑身份。
    """
    file_path = tmp_path / "album" / "01 track.flac"
    task_mediainfo = _info(file_path, media_id="single-1")
    task_mediainfo.music_type = "single"
    cue_meta = _meta(
        music_layout="image_cue",
        cue_filename="disc.cue",
        cue_tracks=[{"number": 1}, {"number": 2}],
    )
    file_meta = _meta(title="Local Track", track_number=5)

    result = _apply_cue_music_context(file_meta, task_mediainfo, cue_meta, selected_context=True)

    assert result is not file_meta
    assert result.track_number is None
    assert result.organization_error == "整轨 CUE 包含多首歌曲，请选择专辑身份整理"
    assert file_meta.track_number == 5


def test_cue_context_selected_only_overrides_structure_and_keeps_error() -> None:
    """
    已选中且非整轨时只合并 CUE 结构四字段，其余字段与本地错误保留。
    """
    file_meta = _meta(
        title="Local Title",
        album="Local Album",
        track_number=4,
        organization_error="本地错误",
    )
    cue_meta = _meta(
        title="Cue Title",
        album="Cue Album",
        music_layout="tracks",
        cue_filename="disc.cue",
        cue_tracks=[{"number": 1}],
        organization_error="CUE 错误",
    )

    result = _apply_cue_music_context(file_meta, None, cue_meta, selected_context=True)

    assert result is not file_meta
    assert result.title == "Local Title"
    assert result.album == "Local Album"
    assert result.track_number == 4
    assert result.music_layout == "tracks"
    assert result.cue_filename == "disc.cue"
    assert result.cue_tracks == [{"number": 1}]
    assert result.organization_error == "本地错误"
