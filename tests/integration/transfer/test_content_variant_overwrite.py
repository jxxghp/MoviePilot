"""
验证内容变体在 latest 版本清理与同名覆盖检查中的隔离保护。
"""

from pathlib import Path
from typing import Optional

from app.domain.context import MediaInfo
from app.domain.meta import customization as customization_module
from app.domain.metainfo import MetaInfo
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.file import FileItem
from app.schemas.types import MediaType


class _FakeStorageOper:
    """
    模拟目标存储适配器，用于隔离验证版本清理候选发现与删除行为。
    """

    def __init__(self, items: list[FileItem]) -> None:
        self._items = list(items)
        self.deleted: list[str] = []

    def get_item_strict(self, path: Path) -> Optional[FileItem]:
        """
        返回目标目录或目标文件的精确匹配项。
        """
        path_str = path.as_posix()
        for item in self._items:
            if item.path == path_str:
                return item
        return FileItem(storage="local", type="dir", path=path_str, name=path.name)

    def get_item(self, path: Path) -> Optional[FileItem]:
        """
        兼容旧同步删除路径的目录查询接口。
        """
        return self.get_item_strict(path)

    def list(self, parent: FileItem) -> list[FileItem]:
        """
        列出模拟目录内全部文件项。
        """
        return [item for item in self._items if item.type == "file"]

    def delete(self, item: FileItem) -> bool:
        """
        记录被删除的旧版本文件路径。
        """
        if item.path:
            self.deleted.append(item.path)
        return True


def _file_item(path: str, size: int = 1024) -> FileItem:
    """
    构造测试用视频文件项。
    """
    p = Path(path)
    return FileItem(
        storage="local",
        type="file",
        path=path,
        name=p.name,
        basename=p.stem,
        extension=p.suffix.lstrip("."),
        size=size,
    )


def test_latest_version_cleanup_isolates_main_and_variety_variants() -> None:
    """
    latest 模式下，正片、Plus、Pure、Extra 虽共享同季同集号，互不视为旧版本删除。
    """
    season_dir = "/media/奔跑吧 (2014)/Season 14"
    main_file = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0-ADWeb.mkv"
    plus_file = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Plus-ADWeb.mkv"
    pure_file = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Pure-ADWeb.mkv"
    extra_file = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Extra-ADWeb.mkv"

    oper = _FakeStorageOper(
        [
            _file_item(main_file),
            _file_item(plus_file),
            _file_item(pure_file),
            _file_item(extra_file),
        ]
    )

    find_versions = getattr(TransHandler, "_TransHandler__find_version_files")
    delete_versions = getattr(TransHandler, "_TransHandler__delete_version_files")

    assert find_versions(oper, Path(extra_file), source_variant="Extra") == []
    assert find_versions(oper, Path(main_file), source_variant=None) == []

    assert delete_versions(oper, Path(extra_file), source_variant="Extra") is True
    assert oper.deleted == []


def test_latest_version_cleanup_preserves_same_variant_and_hdr_upgrades(monkeypatch) -> None:
    """
    正片 SDR -> HDR 洗版（即便 HDR 在 Customization 中）及同变体 1080p -> 4K 洗版仍正常删旧。
    """
    monkeypatch.setattr(customization_module, "_customization_provider", lambda: [r"\b(HDR|DoVi)\b"])

    season_dir = "/media/奔跑吧 (2014)/Season 14"
    main_sdr = f"{season_dir}/奔跑吧 S14E01 1080p.WEB-DL.x264-ADWeb.mkv"
    main_hdr = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.HDR-ADWeb.mkv"
    plus_1080 = f"{season_dir}/奔跑吧 S14E01 1080p.WEB-DL.x264.Plus-ADWeb.mkv"
    plus_4k = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265.Plus-ADWeb.mkv"

    oper = _FakeStorageOper(
        [
            _file_item(main_sdr),
            _file_item(main_hdr),
            _file_item(plus_1080),
            _file_item(plus_4k),
        ]
    )

    find_versions = getattr(TransHandler, "_TransHandler__find_version_files")
    # 正片洗版 HDR：只删旧正片 SDR，不删任何 Plus 变体。
    main_candidates = find_versions(oper, Path(main_hdr), source_variant=None)
    assert [item.path for item in main_candidates] == [main_sdr]

    # Plus 变体洗版 4K：只删旧 Plus 1080p，不删正片。
    plus_candidates = find_versions(oper, Path(plus_4k), source_variant="Plus")
    assert [item.path for item in plus_candidates] == [plus_1080]


def test_latest_cleanup_protects_main_even_when_template_omits_variant() -> None:
    """
    即使用户模板未写 {{variant}}，只要源 meta 带 content_variant，也不得删除目标目录里的正片。
    """
    season_dir = "/media/奔跑吧 (2014)/Season 14"
    main_4k = f"{season_dir}/奔跑吧 S14E01 2160p.WEB-DL.x265-ADWeb.mkv"
    plus_without_suffix = f"{season_dir}/奔跑吧 S14E01 1080p.WEB-DL.x265-ADWeb.mkv"

    oper = _FakeStorageOper([_file_item(main_4k), _file_item(plus_without_suffix)])
    find_versions = getattr(TransHandler, "_TransHandler__find_version_files")

    assert find_versions(oper, Path(plus_without_suffix), source_variant="Plus") == []


def test_overwrite_check_blocks_cross_variant_same_path_clobber() -> None:
    """
    模板未包含 {{variant}} 导致衍生文件与正片落盘同名时，latest/always 应跳过覆盖而非毁掉正片。
    """
    handler = object.__new__(TransHandler)
    target_path = Path("/media/奔跑吧 (2014)/Season 14/奔跑吧 S14E01 2160p.WEB-DL.x265-ADWeb.mkv")
    oper = _FakeStorageOper([_file_item(target_path.as_posix(), size=8_000_000_000)])

    src_item = _file_item(
        "/data/奔跑吧.跑男的料.Keep.Running.S10E01.Extra.2026.2160p.WEB-DL.H265-ADWeb.mkv",
        size=300_000_000,
    )
    src_meta = MetaInfo(src_item.name or "")
    assert src_meta.content_variant == "Extra"

    resolve_overwrite = getattr(handler, "_TransHandler__resolve_overwrite")
    over_flag, delete_versions, transfer_info = resolve_overwrite(
        fileitem=src_item,
        meta=src_meta,
        mediainfo=MediaInfo(title="奔跑吧", type=MediaType.TV),
        target_oper=oper,
        target_storage="local",
        target_file=target_path,
        transfer_type="copy",
        overwrite_mode="latest",
        need_notify=False,
    )
    assert over_flag is False
    assert delete_versions is False
    assert transfer_info is not None
    assert transfer_info.overwrite_skipped is True
    assert "{{variant}}" in (transfer_info.message or "")
