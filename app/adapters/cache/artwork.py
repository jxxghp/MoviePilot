"""
本地媒体卡片的可再生图片缓存。文件名不保留媒体路径或账号，按分区限制磁盘容量。
"""

import hashlib
import os
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from app.runtime.settings import get_runtime_setting

# 64 个独立分区，总计最多 512 MiB。预热不驱逐已缓存图片，真实访问可以置换冷图。
_BUCKET_BYTES = 8 * 1024 * 1024
_MAX_IMAGE = 2 * 1024 * 1024
_LOCK = Lock()


def location(key: str, width: int) -> Path:
    """
    按已验证源文件的内部摘要和尺寸选择缓存位置，分区目录不接受客户端输入。

    :param key: 授权图片与源文件版本的摘要
    :param width: 缓存像素宽度
    :return: 本地缓存文件路径
    """
    digest = hashlib.sha256(f"poster-v1:{key}:{width}".encode()).hexdigest()
    root = Path(get_runtime_setting("CONFIG_PATH")) / "cache" / "local-artwork"
    return root / f"{int(digest[:2], 16) % 64:02x}" / f"{digest}.thumb"


def read(path: Path) -> bytes | None:
    """
    校验单份缓存并按小时更新热度。空内容表示原图更合适。损坏视作未命中。

    :param path: 按源版本定位的缓存文件
    :return: 缩略图字节，空字节沿用原图，缺失或损坏返回 None
    """
    try:
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
            return None
        with path.open('rb') as handle:
            digest = handle.read(32)
            content = handle.read(_MAX_IMAGE + 1)
            if len(content) > _MAX_IMAGE or hashlib.sha256(content).digest() != digest:
                return None
            if time.time() - os.fstat(handle.fileno()).st_mtime > 3600:
                with suppress(OSError):
                    os.utime(path, follow_symlinks=False)
            return content
    except OSError:
        return None


def save(path: Path, content: bytes, *, warm: bool) -> bool:
    """
    串行核算一个小分区的文件并原子替换，容量不足或只读时不影响浏览和索引。

    :param path: 缓存目标路径
    :param content: 缩略图或空字节标记
    :param warm: 预热写入不驱逐已缓存图片
    :return: 是否完成原子写入
    """
    if len(content) > _MAX_IMAGE or len(content) + 32 > _BUCKET_BYTES:
        return False
    try:
        with _LOCK:
            if path.parent.is_symlink() or path.parent.parent.is_symlink():
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = [(entry.lstat(), entry) for entry in path.parent.glob('*.thumb') if entry != path]
            total = sum(info.st_size for info, _ in rows) + len(content) + 32
            if total > _BUCKET_BYTES or len(rows) >= 256:
                if warm:
                    return False
                for count, (info, entry) in enumerate(sorted(rows, key=lambda row: row[0].st_mtime), 1):
                    entry.unlink(missing_ok=True)
                    total -= info.st_size
                    if total <= _BUCKET_BYTES and len(rows) - count < 256:
                        break
            temporary = None
            try:
                with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(hashlib.sha256(content).digest())
                    handle.write(content)
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            return True
    except OSError:
        return False
