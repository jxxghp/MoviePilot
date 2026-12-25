"""
在 Docker 构建阶段分离指定 CPython 扩展的调试信息，保留可独立导出的符号和原始安装记录。
"""

import base64
import csv
import filecmp
import hashlib
import shutil
import subprocess
import sysconfig
from pathlib import Path
from tempfile import TemporaryDirectory

# 只处理已审查的发行包及当前 ABI 的扩展，不改写插件、随包共享库或独立可执行文件。
PACKAGES = frozenset({
    "aiohttp", "asyncpg", "brotli", "cbor2", "chardet", "frozenlist", "greenlet",
    "lxml", "multidict", "pillow", "psycopg_c", "pyyaml", "regex", "sqlalchemy", "xxhash", "zstandard",
})


def _split_extension(source: Path, debug: Path) -> bool:
    """
    分离 DWARF 信息并校验可加载节的内容，避免改写扩展的运行数据。

    :param source: 已安装的 CPython 扩展
    :param debug: 独立调试文件的目标路径
    :return: 是否替换了原始扩展
    :raises RuntimeError: 分离前后的可加载内容不一致
    """
    sections = subprocess.check_output(["readelf", "-SW", source])
    if b".debug_info " not in sections and b".zdebug_info " not in sections:
        return False

    debug.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=source.parent) as work:
        candidate = Path(work) / source.name
        subprocess.run(["objcopy", "--only-keep-debug", source, debug], check=True)
        subprocess.run(["objcopy", "--strip-debug", f"--add-gnu-debuglink={debug}", source, candidate], check=True)
        # objcopy 的二进制输出只包含加载到内存的节，忽略调试节和文件偏移变化。
        before, after = Path(work) / "before", Path(work) / "after"
        for binary, output in ((source, before), (candidate, after)):
            subprocess.run(["objcopy", "-O", "binary", binary, output], check=True)
        if not filecmp.cmp(before, after, shallow=False):
            raise RuntimeError(f"扩展的可加载内容发生变化：{source}")
        if candidate.stat().st_size >= source.stat().st_size:
            debug.unlink()
            return False
        # uv 可以硬链接缓存中的文件，必须替换目录项，不能原地改写。
        candidate.replace(source)
    return True


def split_debug(site: Path, symbols: Path) -> None:
    """
    按 wheel 安装清单筛选扩展，只更新实际变化的哈希与大小。

    :param site: 当前解释器的第三方扩展安装目录
    :param symbols: 最终运行镜像之外的调试文件目录
    """
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    symbols.mkdir(parents=True, exist_ok=True)
    for record in sorted(site.glob("*.dist-info/RECORD")):
        if record.parent.name.partition("-")[0].lower() not in PACKAGES:
            continue
        with record.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
        changed = False
        for row in rows:
            relative = Path(row[0])
            if not relative.name.endswith(suffix) or relative.is_absolute() or ".." in relative.parts:
                continue
            source = site / relative
            if source.is_symlink() or not source.resolve().is_relative_to(site.resolve()):
                continue
            if not _split_extension(source, symbols / f"{relative}.debug"):
                continue
            with source.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").digest()
            encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
            row[1:] = [f"sha256={encoded}", str(source.stat().st_size)]
            changed = True
        if changed:
            shutil.copyfile(record, symbols / f"{record.parent.name}.RECORD")
            updated = record.with_suffix(".new")
            with updated.open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, lineterminator="\n").writerows(rows)
            updated.replace(record)


if __name__ == "__main__":
    split_debug(Path(sysconfig.get_path("platlib")), Path("/python-debug"))
