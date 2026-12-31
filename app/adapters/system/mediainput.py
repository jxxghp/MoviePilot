"""
将单个已授权的共享文件或媒体服务器字节流临时提供给需要随机定位的媒体处理进程。
"""

import re
import select
import socket
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import Event
from typing import Any, Optional

from app.adapters.system.readonlystorage import StorageDirectory
from app.runtime.thread import ThreadHelper

# Linux 上过小的总发送缓冲会让回环写入频繁停顿，优先单独限制尚未发出的字节。
_LINUX_INPUT = sys.platform == "linux"
_INPUT_PENDING_BYTES = 16 * 1024


def _limit_read_ahead(connection: socket.socket) -> None:
    """
    让上游预读跟随解码进度，仅调整当前媒体子进程的回环连接。

    Linux 优先保留内核对已发出数据的缓冲管理。缺少选项时留出较大的回环发送空间，
    其余平台沿用原有缓冲大小。系统拒绝调节时仍可正常取流。

    :param connection: 已校验请求路径和字节范围的子进程连接
    """
    if _LINUX_INPUT and (lowat := getattr(socket, "TCP_NOTSENT_LOWAT", None)) is not None:
        with suppress(OSError):
            connection.setsockopt(socket.IPPROTO_TCP, lowat, _INPUT_PENDING_BYTES)
            return
    with suppress(OSError):
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024 if _LINUX_INPUT else _INPUT_PENDING_BYTES)


def _input_range(header: Optional[str], size: int) -> Optional[tuple[int, int]]:
    """
    只解析 FFmpeg 发出的单个正向字节范围。

    :param header: 子进程的定位请求头
    :param size: 已打开句柄的真实长度
    :return: 闭区间边界，越界或格式无效时返回空值
    """
    match = re.fullmatch(r"bytes=([0-9]{1,19})-([0-9]{0,19})", header or "bytes=0-")
    if not match:
        return None
    start = int(match[1])
    end = min(size - 1, int(match[2])) if match[2] else size - 1
    return (start, end) if start <= end else None


def _write_block(connection: socket.socket, server: HTTPServer, stopped: Event, block: bytes) -> bool:
    """
    区分正常解码背压与新定位。只有新请求到达或任务结束才终止旧读取。

    :param connection: 当前子进程连接
    :param server: 监听后续定位请求的回环服务
    :param stopped: 当前转换任务结束标记
    :param block: 本次读取的数据块
    :return: 是否完整写出数据块
    """
    pending = memoryview(block)
    while pending and not stopped.is_set():
        if select.select([server], [], [], 0)[0]:
            return False
        try:
            sent = connection.send(pending)
        except TimeoutError:
            continue
        if not sent:
            return False
        pending = pending[sent:]
    return not pending


@contextmanager
def _shutdown_signal() -> Iterator[tuple[socket.socket, socket.socket]]:
    """
    为单次媒体任务创建可与监听端口一起等待的本机通道，异常退出时一并回收。

    :yields: 读端供输入线程等待，主线程关闭写端即可唤醒空闲读者
    """
    reader, writer = socket.socketpair()
    with reader, writer:
        yield reader, writer


def _serve_input(server: HTTPServer, signal: socket.socket) -> None:
    """
    等待新定位或任务结束，收到退出信号时优先停止，不定时轮询。

    :param server: 一次探测或渲染使用的本机输入服务
    :param signal: 任务终止时可读的通知端
    """
    server.timeout = 0
    while signal not in select.select([server, signal], [], [])[0]:
        server.handle_request()


@contextmanager
def smb_input(directory: StorageDirectory, path: Path) -> Iterator[str]:
    """
    仅在本次探测或转码期间绑定回环随机端口。子进程拿不到共享地址、账号或宿主路径。

    :param directory: 已授权的存储实例和分库根目录
    :param path: 本次选中的原始文件
    :yields: 仅能读取当前文件的临时地址
    :raises OSError: 共享文件不可读取
    """
    if directory.kind != "smb":
        raise OSError("仅允许 SMB 共享")
    item = directory.get(path)
    opened = directory.reader().open_file_stream(item)
    if not opened:
        raise OSError("无法打开共享文件")
    stream, size = opened

    @contextmanager
    def open_range(header: str) -> Iterator[tuple[int, int, int, Iterable[bytes]]]:
        """
        按本次定位移动同一个共享文件句柄，由回环服务限制实际输出长度。

        :param header: 单段字节范围
        :yields: 起止位置、文件长度与分块读取器
        """
        bounds = _input_range(header, size)
        if bounds is None:
            raise ValueError("无效的共享文件范围")
        start, end = bounds
        stream.seek(start)

        def blocks() -> Iterator[bytes]:
            """
            限制共享端每次读取不超过当前字节范围，避免定位片尾时多读一整块。

            :yields: 从共享句柄依次得到的字节块
            """
            remaining = end - start + 1
            while remaining > 0:
                block = stream.read(min(remaining, 256 * 1024))
                if not block:
                    return
                remaining -= len(block)
                yield block

        yield start, end, size, blocks()

    with closing(stream), media_input(open_range) as location:
        yield location


@contextmanager
def media_input(
    open_range: Callable[[str], AbstractContextManager[tuple[int, int, int, Iterable[bytes]]]],
) -> Iterator[str]:
    """
    每次仅向子进程提供一个短期回环地址。定位、关闭或异常均释放上次读取。

    :param open_range: 绑定单个已授权媒体的读取操作，不能由子进程指定上游
    :yields: 不含真实路径、上游地址或身份凭据的地址
    """
    route = "/" + token_urlsafe(32)
    stopped = Event()

    class InputHandler(BaseHTTPRequestHandler):
        """
        串行处理 FFmpeg 对同一文件的字节定位，不解析真实文件名或其他 URL。
        """

        timeout = 3

        def log_message(self, format: str, *args: Any) -> None:
            """
            禁止将短期地址写入访问日志。

            :param format: 标准库提供的格式串
            :param args: 请求上下文
            """

        def do_GET(self) -> None:
            """
            响应单段读取。探测结束、跳转或子进程退出时及时停止预读。
            """
            if self.path != route:
                self.send_error(404)
                return
            header = self.headers.get("Range")
            byte_range = header or "bytes=0-"
            if not re.fullmatch(r"bytes=[0-9]{1,19}-[0-9]{0,19}", byte_range):
                self.send_error(416)
                return
            try:
                with open_range(byte_range) as (start, end, size, blocks):
                    if _input_range(byte_range, size) != (start, end):
                        self.send_error(416)
                        return
                    _limit_read_ahead(self.connection)
                    self.send_response(206 if header else 200)
                    self.send_header("Accept-Ranges", "bytes")
                    if header:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    remaining = end - start + 1
                    self.send_header("Content-Length", str(remaining))
                    self.end_headers()
                    # FFmpeg 在新定位成功后才关闭旧连接，旧写入不能阻塞下一次定位。
                    self.connection.settimeout(0.05)
                    for block in blocks:
                        data = block[:remaining]
                        if not _write_block(self.connection, server, stopped, data):
                            return
                        remaining -= len(data)
                        if not remaining:
                            return
            except ValueError:
                self.send_error(416)
            except OSError:
                # 跳转会主动断开上一次读取，由子进程判断是否需要重新请求。
                return

    with HTTPServer(("127.0.0.1", 0), InputHandler) as server, _shutdown_signal() as (signal, notify):
        worker = ThreadHelper().submit(_serve_input, server, signal)
        try:
            yield f"http://127.0.0.1:{server.server_port}{route}"
        finally:
            stopped.set()
            notify.close()
            if not worker.cancel():
                worker.result()
