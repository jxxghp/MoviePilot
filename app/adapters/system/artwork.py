"""
复用 Pillow 随附的 libwebp 增量解码接口，像素缓冲区由 Python 管理。
"""

import ctypes
from typing import BinaryIO


def convert_webp(source: BinaryIO, output: BinaryIO) -> bool:
    """
    静态大图只保留一份 RGBA 像素，按块喂给解码器，再由 Pillow 零复制封装并编码 PNG。
    动图和没有公开增量 API 的发行包交给原 Pillow 路径，不搜索系统动态库。
    """
    from PIL import Image

    try:
        from PIL import _webp

        library = ctypes.CDLL(_webp.__file__)
        probe = library.WebPGetInfo
        create = library.WebPINewRGB
        feed = library.WebPIAppend
        release = library.WebPIDelete
    except (ImportError, AttributeError, OSError):
        return False
    pointer = ctypes.c_void_p
    size = ctypes.c_size_t
    number = ctypes.c_int
    probe.argtypes = [ctypes.c_char_p, size, ctypes.POINTER(number), ctypes.POINTER(number)]
    probe.restype = number
    create.argtypes = [number, pointer, size, number]
    create.restype = pointer
    feed.argtypes = [pointer, ctypes.c_char_p, size]
    feed.restype = number
    release.argtypes = [pointer]
    release.restype = None
    width, height = number(), number()
    header = source.read(65536)
    length = source.seek(0, 2)
    source.seek(0)
    if header[:4] == b"RIFF" and int.from_bytes(header[4:8], "little") + 8 > length:
        raise ValueError("WebP 内容不完整")
    if len(header) > 20 and header[12:16] == b"VP8X" and header[20] & 2:
        return False
    if not probe(header, len(header), ctypes.byref(width), ctypes.byref(height)):
        return False
    pixels = width.value * height.value
    if pixels > 48_000_000:
        raise ValueError("图片超过像素限制")
    if pixels < 1_000_000:
        return False
    stride = 4 * width.value
    data = bytearray(stride * height.value)
    # MODE_RGBA = 1，外部缓冲区大小及行距同时交由解码器复核。
    decoder = create(1, ctypes.addressof(ctypes.c_ubyte.from_buffer(data)), len(data), stride)
    if not decoder:
        raise ValueError("无法分配 WebP 解码器")
    try:
        while chunk := source.read(65536):
            status = feed(decoder, chunk, len(chunk))
            if status == 0:
                break
            if status != 5:  # VP8_STATUS_SUSPENDED 表示还需要更多输入。
                raise ValueError("WebP 解码失败")
        else:
            raise ValueError("WebP 内容不完整")
    finally:
        release(decoder)
    with Image.frombuffer("RGBA", (width.value, height.value), data, "raw", "RGBA", 0, 1) as image:
        image.save(output, format="PNG")
    return True
