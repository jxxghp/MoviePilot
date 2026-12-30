"""
启动独立解释器，双向传输控制帧，验证唯一回执及真实退出状态。
"""

import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import psutil

from app.adapters.system.workers.protocol import MAX_FRAME, decode, encode
from app.runtime.workers.manager import Execution

type Payload = dict[str, Any]


@contextmanager
def workspace(base: Path, prefix: str) -> Iterator[Path]:
    """
    由宿主控制创建位置和释放时间，允许在子进程退出后继续流式消费结果。
    """
    with TemporaryDirectory(prefix=prefix, dir=base) as directory:
        yield Path(directory)


def _command() -> list[str]:
    """
    只使用宿主解释器和预定义入口，命令行不携带运行参数。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker"]
    return [sys.executable, "-m", "app.startup.composition.workers.entry"]


class _Session:
    """
    同步泵送单次任务的私有管道，读写等待均检查取消与运行时限。
    """

    def __init__(self, task: Execution, process: subprocess.Popen[bytes]) -> None:
        """
        保存本轮句柄和采样状态，不缓存历史帧。
        """
        if process.stdin is None or process.stdout is None:
            raise OSError("子进程管道不可用")
        self.task = task
        self.source = process.stdout.fileno()
        self.target = process.stdin.fileno()
        self.pid = process.pid
        self.sample_at = 0.0
        self.ready = False
        self.seq = 0
        os.set_blocking(self.source, False)
        os.set_blocking(self.target, False)

    def _check(self) -> None:
        """
        采样失败不改变任务结果。握手单独设限，长扫描允许无进度。
        """
        self.task.check()
        now = time.monotonic()
        if not self.ready and self.task.started and now - self.task.started > 30:
            raise TimeoutError("子进程握手超时")
        if now >= self.sample_at:
            self.sample_at = now + 0.25
            try:
                self.task.peak = max(self.task.peak, psutil.Process(self.pid).memory_info().rss)
            except psutil.Error:
                pass

    def _send(self, kind: str, data: Payload, seq: int = 0) -> None:
        """
        处理短写和背压，避免子进程停止消费时宿主卡在阻塞写入。
        """
        view = memoryview(encode(self.task.key, kind, data, seq))
        while view:
            self._check()
            try:
                count = os.write(self.target, view[:65536])
            except BlockingIOError:
                count = 0
            if count:
                view = view[count:]
            else:
                time.sleep(0.01)

    def _frames(self) -> Iterator[bytes]:
        """
        按行拆帧并限制未完成消息的空间。Windows 匿名管道不能注册选择器。
        """
        pending = bytearray()
        with selectors.DefaultSelector() as selector:
            if os.name != "nt":
                selector.register(self.source, selectors.EVENT_READ)
            while True:
                self._check()
                try:
                    chunk = os.read(self.source, 65536)
                except BlockingIOError:
                    if os.name == "nt":
                        time.sleep(0.01)
                    else:
                        selector.select(0.1)
                    continue
                if not chunk:
                    break
                start = len(pending)
                pending.extend(chunk)
                while (end := pending.find(b"\n", start)) >= 0:
                    frame = bytes(memoryview(pending)[:end + 1])
                    del pending[:end + 1]
                    start = 0
                    yield frame
                if len(pending) >= MAX_FRAME:
                    raise OSError("子进程消息超限")
        if pending:
            raise OSError("子进程消息被截断")

    def exchange(self, request: Payload, progress: Callable[..., None] | None,
                 handler: Callable[[Payload], Payload] | None) -> Payload:
        """
        仅允许握手后提交进度、串行请求和唯一结果，禁止未授权反向调用。
        """
        frames = self._frames()
        if decode(next(frames, b""), "")[1:] != ("hello", 0, {}):
            raise OSError("子进程握手失败")
        self.ready = True
        self._send("start", dict(name=self.task.spec.name, request=request))
        result = None
        for line in frames:
            _, kind, seq, data = decode(line, self.task.key)
            if result is not None:
                raise OSError("子进程重复提交")
            if kind == "progress" and seq == 0:
                if progress:
                    progress(**data)
            elif kind == "request" and handler and seq == self.seq + 1:
                self.seq = seq
                self._send("response", handler(data), seq)
            elif kind == "result" and seq == 0:
                result = data
            else:
                raise OSError("子进程执行失败或消息无效")
        if result is None:
            raise OSError("子进程缺少完成回执")
        return result


def run_process(task: Execution, request: Payload, progress: Callable[..., None] | None = None,
                handler: Callable[[Payload], Payload] | None = None) -> Payload:
    """
    启动一次受管执行。只有管道结束且退出码为零时才能使用候选结果。
    """
    task.check()
    directory = None if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[4]
    with subprocess.Popen(_command(), cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            task.check()
            result = _Session(task, process).exchange(request, progress, handler)
            if process.wait(timeout=5):
                raise OSError("子进程异常退出")
            task.check()
            return result
        except subprocess.TimeoutExpired:
            raise TimeoutError("子进程未按期退出") from None
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
