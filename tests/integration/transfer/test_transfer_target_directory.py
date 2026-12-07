"""
整理目录未匹配时的自定义路径告警、重复层级拒绝与自动匹配边界。
"""

from pathlib import Path
from typing import Optional
from unittest.mock import Mock, call

import pytest

from app.application.transfer.execution import TransferPlanningRejectedError
from app.application.transfer.workflow import TransferPlanningInput
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo
from app.modules.filemanager.module import FileManagerModule
from app.runtime.config import settings
from app.runtime.events import Event
from app.schemas.category import ClassificationResult, ClassificationSelection
from app.schemas.event import TransferRenameEventData
from app.schemas.file import FileItem
from app.schemas.system import TransferDirectoryConf
from app.schemas.types import ChainEventType, MediaType

# 源文件、识别信息和可观察边界共同组成一次隔离规划上下文。
TransferContext = tuple[FileItem, MetaBase, MediaInfo, Mock, Mock]


@pytest.fixture
def transfer_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TransferContext:
    """
    提供隔离源文件与分类快照，记录告警并禁止规划产生存储写入。
    """
    source = tmp_path / "downloads" / "Movie.2021.mkv"
    source.parent.mkdir()
    source.write_bytes(b"video")
    fileitem = FileItem(
        storage="local", path=source.as_posix(), type="file",
        name=source.name, basename=source.stem, extension="mkv", size=5,
    )
    media = MediaInfo(
        type=MediaType.MOVIE, title="乌海", year="2021",
        classification=ClassificationResult(effective=ClassificationSelection(
            category_path=["华语电影"], source="automatic",
        )),
    )
    warning = Mock()
    monkeypatch.setattr("app.modules.filemanager.module.logger.warning", warning)
    return fileitem, MetaInfo(source.name), media, Mock(), warning


@pytest.mark.parametrize("target_storage", [None, "smb"])
@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize(
    ("type_folder", "category_folder", "relative_path"),
    [(True, True, "电影/华语电影"), (False, True, "华语电影"), (False, False, "")],
)
def test_unmatched_explicit_target_warns_and_preserves_requested_path(
    transfer_context: TransferContext, tmp_path: Path, target_storage: Optional[str],
    preview: bool, type_folder: bool, category_folder: bool, relative_path: str,
) -> None:
    """
    未匹配配置时保留自定义路径合同，并在预览和实际规划中明确告警。
    """
    fileitem, meta, media, source_oper, warning = transfer_context
    explicit_root = tmp_path / "media"
    expected_root = explicit_root / relative_path
    module = FileManagerModule()

    checkpoint = module.plan_transfer(
        fileitem=fileitem, meta=meta, mediainfo=media,
        target_storage=target_storage, target_path=explicit_root,
        transfer_type="copy", library_type_folder=type_folder,
        library_category_folder=category_folder, source_oper=source_oper,
        preview=preview,
    )

    assert checkpoint.root_target_path == expected_root.as_posix()
    assert Path(checkpoint.final_target_path).is_relative_to(expected_root)
    assert checkpoint.target_storage == (target_storage or "local")
    warning.assert_called_once()
    message = warning.call_args.args[0]
    assert "未匹配到媒体库目录配置" in message
    assert f"【{target_storage or 'local'}】{explicit_root}" in message
    assert f"计算后的目标路径：{expected_root}" in message
    assert f"源路径：【local】{fileitem.path}" in message
    assert "自动匹配" in message
    assert source_oper.mock_calls == []
    assert not explicit_root.exists()


def test_matched_directory_keeps_library_path_without_custom_target_warning(
    transfer_context: TransferContext, tmp_path: Path,
) -> None:
    """
    命中目录配置时应保留 links 层级，并且不能误报自定义路径告警。
    """
    fileitem, meta, media, source_oper, warning = transfer_context
    library_root = tmp_path / "media" / "links" / "电影"
    directory = TransferDirectoryConf(
        name="电影", library_path=library_root.as_posix(),
        library_storage="local", transfer_type="copy", media_type="电影",
        library_type_folder=False, library_category_folder=True,
    )

    checkpoint = FileManagerModule().plan_transfer(
        fileitem=fileitem, meta=meta, mediainfo=media,
        target_directory=directory, target_path=tmp_path / "media",
        source_oper=source_oper,
    )

    assert checkpoint.root_target_path == (library_root / "华语电影").as_posix()
    warning.assert_not_called()
    assert source_oper.mock_calls == []
    assert not library_root.exists()


def test_unmatched_automatic_target_rejects_without_storage_root_fallback(
    transfer_context: TransferContext,
) -> None:
    """
    没有显式目标路径时必须业务拒绝，不能自行生成存储根下的整理计划。
    """
    fileitem, meta, media, source_oper, warning = transfer_context

    with pytest.raises(TransferPlanningRejectedError, match="未找到有效的媒体库目录"):
        FileManagerModule().plan_transfer(
            fileitem=fileitem, meta=meta, mediainfo=media,
            transfer_type="copy", library_type_folder=True,
            library_category_folder=True, source_oper=source_oper,
        )

    warning.assert_not_called()
    assert source_oper.mock_calls == []


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("target_storage", ["local", "smb"])
@pytest.mark.parametrize("category_folders", [False, True])
@pytest.mark.parametrize(
    ("media_type", "template", "nested_path"),
    [
        (MediaType.TV, "{{title}} ({{year}})/Season {{season}}/{{season_episode}}{{fileExt}}", "吞噬星空 (2020)"),
        (MediaType.TV, "{{title}} ({{year}})/Season {{season}}/{{season_episode}}{{fileExt}}", "吞噬星空 (2020)/Season 1"),
        (MediaType.TV, "{{title}} [{{year}}]/S{{season}}/{{season_episode}}{{fileExt}}", "吞噬星空 [2020]/S1"),
        (MediaType.MOVIE, "{{title}} ({{year}})/{{title}}{{fileExt}}", "吞噬星空 (2020)"),
    ],
)
def test_explicit_target_rejects_repeated_template_directories_before_writing(
    transfer_context: TransferContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    preview: bool, target_storage: str, category_folders: bool,
    media_type: MediaType, template: str, nested_path: str,
) -> None:
    """
    已包含模板目录的显式路径在预览和实际规划时均业务拒绝，且不创建目标。
    """
    fileitem, _meta, media, source_oper, _warning = transfer_context
    meta = MetaInfo("Swallowed.Star.S01E236.mkv")
    media.type, media.title, media.year = media_type, "吞噬星空", "2020"
    monkeypatch.setattr(settings, "TV_RENAME_FORMAT" if media_type == MediaType.TV else "MOVIE_RENAME_FORMAT", template)
    target = tmp_path / "media" / nested_path

    with pytest.raises(TransferPlanningRejectedError, match="目标路径已包含重命名模板的目录层级") as error:
        FileManagerModule().plan_transfer(
            fileitem=fileitem, meta=meta, mediainfo=media,
            target_storage=target_storage, target_path=target, transfer_type="copy",
            library_type_folder=category_folders, library_category_folder=category_folders,
            source_oper=source_oper, preview=preview,
        )

    assert target.as_posix() in str(error.value)
    assert "媒体库根目录" in str(error.value)
    assert "自动匹配" in str(error.value)
    assert source_oper.mock_calls == []
    assert not (tmp_path / "media").exists()


def test_explicit_target_validation_uses_plugin_result_without_rendering_twice(
    transfer_context: TransferContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    使用插件最终路径检查重复层级，且变量和路径事件均只发送一次。
    """
    fileitem, meta, media, source_oper, _warning = transfer_context
    target = tmp_path / "media" / "乌海 (2021)"
    monkeypatch.setattr(settings, "MOVIE_RENAME_FORMAT", "原目录/{{title}}{{fileExt}}")
    events = []

    def rename(event_type: ChainEventType, event_data: object) -> Optional[Event]:
        """
        模拟插件将模板目录改为显式路径中已存在的电影目录。
        """
        events.append(event_type)
        if isinstance(event_data, TransferRenameEventData):
            event_data.updated = True
            event_data.updated_str = "乌海 (2021)/乌海.mkv"
            return Event(event_type=event_type.value, event_data=event_data)
        return None

    monkeypatch.setattr("app.modules.filemanager.transhandler.eventmanager.send_event", rename)

    with pytest.raises(TransferPlanningRejectedError, match="目标路径已包含重命名模板的目录层级"):
        FileManagerModule().plan_transfer(
            fileitem=fileitem, meta=meta, mediainfo=media,
            target_path=target, transfer_type="copy", source_oper=source_oper,
        )

    assert events == [ChainEventType.TransferRenameBuild, ChainEventType.TransferRename]
    assert source_oper.mock_calls == []
    assert not (tmp_path / "media").exists()


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize(
    ("root_name", "template", "expected"),
    [
        ("国漫", "{{title}} ({{year}})/Season {{season}}/{{season_episode}}{{fileExt}}",
         "吞噬星空 (2020)/Season 1/S01E236.mkv"),
        ("吞噬星空 (2020) 备份", "{{title}} ({{year}})/Season {{season}}/{{season_episode}}{{fileExt}}",
         "吞噬星空 (2020)/Season 1/S01E236.mkv"),
        ("吞噬星空 (2020)", "{{season_episode}}{{fileExt}}", "S01E236.mkv"),
    ],
)
def test_explicit_target_accepts_library_root_and_filename_only_template(
    transfer_context: TransferContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    root_name: str, template: str, expected: str, frozen: bool,
) -> None:
    """
    合法目标保持原有路径合同，已冻结快照可省略文件类型且不能被校验改写。
    """
    fileitem, _meta, media, source_oper, _warning = transfer_context
    media.type, media.title, media.year = MediaType.TV, "吞噬星空", "2020"
    monkeypatch.setattr(settings, "TV_RENAME_FORMAT", template)
    target = tmp_path / "media" / root_name
    planning_input = TransferPlanningInput(
        source_fileitem=fileitem.model_dump(mode="json", exclude={"type"}),
    ) if frozen else None
    fingerprint = planning_input.fingerprint if planning_input else None

    checkpoint = FileManagerModule().plan_transfer(
        fileitem=fileitem, meta=MetaInfo("Swallowed.Star.S01E236.mkv"), mediainfo=media,
        target_path=target, transfer_type="copy", source_oper=source_oper, planning_input=planning_input,
    )

    assert checkpoint.final_target_path == (target / expected).as_posix()
    assert checkpoint.items[0].target_path == checkpoint.final_target_path
    if planning_input:
        assert checkpoint.planning_input is planning_input
        assert planning_input.fingerprint == fingerprint
    assert source_oper.mock_calls == []
    assert not (tmp_path / "media").exists()


@pytest.mark.parametrize("preview", [False, True])
def test_explicit_directory_target_rejects_repeated_movie_directory(
    transfer_context: TransferContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview: bool,
) -> None:
    """
    整理整部电影目录时同样拒绝重复电影层级，实际规划只允许读取源目录。
    """
    fileitem, meta, media, source_oper, _warning = transfer_context
    source = Path(fileitem.path).parent
    directory_item = FileItem(storage="local", path=source.as_posix(), type="dir", name=source.name)
    source_oper.list.return_value = [fileitem]
    monkeypatch.setattr(settings, "MOVIE_RENAME_FORMAT", "{{title}} ({{year}})/{{title}}{{fileExt}}")
    target = tmp_path / "media" / "乌海 (2021)"

    with pytest.raises(TransferPlanningRejectedError, match="目标路径已包含重命名模板的目录层级"):
        FileManagerModule().plan_transfer(
            fileitem=directory_item, meta=meta, mediainfo=media,
            target_path=target, transfer_type="copy", source_oper=source_oper, preview=preview,
        )

    assert source_oper.mock_calls == ([] if preview else [call.list(directory_item)])
    assert not (tmp_path / "media").exists()
