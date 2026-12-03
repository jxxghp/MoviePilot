"""
验证 TransHandler latest 旧版本发现与清理的 SxxEyy 预检优化与安全回退边界。
"""

from pathlib import Path
from typing import Optional
from unittest.mock import patch

from app.domain.metainfo import MetaInfoPath
from app.modules.filemanager import transhandler as transhandler_module
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.file import FileItem


class _SeasonStorageOper:
    """
    模拟包含大量剧集的 Season 目录，用于验证预检跳过与精确删除。
    """

    def __init__(self, files: list[FileItem]) -> None:
        self._files = files
        self.deleted: list[str] = []

    def get_item_strict(self, path: Path) -> Optional[FileItem]:
        """
        返回模拟目录项。
        """
        return FileItem(storage="local", type="dir", path=path.as_posix(), name=path.name)

    def get_item(self, path: Path) -> Optional[FileItem]:
        """
        兼容旧同步删除路径的目录查询。
        """
        return self.get_item_strict(path)

    def list(self, parent: FileItem) -> list[FileItem]:
        """
        返回目录内全部视频文件项。
        """
        return list(self._files)

    def delete(self, item: FileItem) -> bool:
        """
        记录被删除的旧版本路径。
        """
        if item.path:
            self.deleted.append(item.path)
        return True


def _item(path: str) -> FileItem:
    """
    构造测试视频文件项。
    """
    p = Path(path)
    return FileItem(
        storage="local",
        type="file",
        path=path,
        name=p.name,
        basename=p.stem,
        extension=p.suffix.lstrip("."),
    )


def test_latest_version_scan_skips_metainfo_parse_for_other_episodes() -> None:
    """
    100 集同季目录中入库 S01E42 新版时，应只对目标与同集旧版调用 MetaInfoPath，跳过其余 99 集。
    """
    season_dir = "/media/Show (2026)/Season 01"
    files = [_item(f"{season_dir}/Show S01E{ep:02d} 1080p-Group.mkv") for ep in range(1, 101)]
    new_target = Path(f"{season_dir}/Show S01E42 2160p-Group.mkv")
    files.append(_item(new_target.as_posix()))

    oper = _SeasonStorageOper(files)
    find_versions = getattr(TransHandler, "_TransHandler__find_version_files")
    delete_versions = getattr(TransHandler, "_TransHandler__delete_version_files")

    with patch.object(transhandler_module, "MetaInfoPath", wraps=MetaInfoPath) as spy_parse:
        candidates = find_versions(oper, new_target)
        # 仅解析新目标本身 + 唯一同集旧版 E42（2 次），跳过其余 99 集
        assert spy_parse.call_count == 2
        assert [c.path for c in candidates] == [f"{season_dir}/Show S01E42 1080p-Group.mkv"]

    with patch.object(transhandler_module, "MetaInfoPath", wraps=MetaInfoPath) as spy_del:
        assert delete_versions(oper, new_target) is True
        assert spy_del.call_count == 2
        assert oper.deleted == [f"{season_dir}/Show S01E42 1080p-Group.mkv"]


def test_latest_version_prefilter_falls_back_on_multi_episode_and_explicit_tags() -> None:
    """
    多集区间（S01E01-E02）、非标准命名和显式 {[...]} 标签必须回退完整 MetaInfoPath 识别。
    """
    target_meta = MetaInfoPath(Path("/media/Show/Season 01/Show S01E01 2160p-Group.mkv"))
    skip = TransHandler._can_skip_version_candidate_by_name  # noqa: SLF001

    assert skip(target_meta, "Show S01E02 1080p-Group") is True
    assert skip(target_meta, "Show S01E01 1080p-Group") is False
    assert skip(target_meta, "Show S01E01-E02 1080p-Group") is False
    assert skip(target_meta, "Show S01E02 {[s=1;e=1]} 1080p-Group") is False
    assert skip(target_meta, "Show [01] 1080p-Group") is False

    movie_meta = MetaInfoPath(Path("/media/Inception (2010)/Inception.2010.2160p.mkv"))
    assert skip(movie_meta, "Show S01E02 1080p-Group") is False


def test_fast_path_stem_and_redundant_slash_self_exclusion() -> None:
    """
    纯字符串 stem 提取应与 Path.stem 一致，且非规范路径表示的目标自身仍会被准确排除。
    """
    fast_stem = TransHandler._fast_path_stem  # noqa: SLF001
    assert fast_stem("/media/Show/Season 01/Show S01E42.1080p.mkv") == "Show S01E42.1080p"
    assert fast_stem("/media/Show/Season 01/.hidden") == ".hidden"
    assert fast_stem("/media/Show/Season 01/foo.") == "foo"
    assert fast_stem("/media/Show/Season 01/..mkv") == "..mkv"
    assert fast_stem(r"C:\media\Show\Show S01E01.mkv") == "Show S01E01"

    season_dir = "/media/Show (2026)/Season 01"
    target = Path(f"{season_dir}/Show S01E42 2160p-Group.mkv")
    # 存储返回带双斜杠的目标自身路径时，仍须经 Path 归一化判等排除，不得误删自己
    files = [
        _item(f"{season_dir}//Show S01E42 2160p-Group.mkv"),
        _item(f"{season_dir}/Show S01E42 1080p-Group.mkv"),
    ]
    oper = _SeasonStorageOper(files)
    find_versions = getattr(TransHandler, "_TransHandler__find_version_files")
    candidates = find_versions(oper, target)
    assert [c.path for c in candidates] == [f"{season_dir}/Show S01E42 1080p-Group.mkv"]

