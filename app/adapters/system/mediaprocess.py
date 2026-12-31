"""
按已授权分片的实际请求数管理 FFmpeg，仅在所有请求都离开时终止对应进程。
"""

import subprocess
from concurrent.futures import Future
from contextlib import suppress
from threading import Lock


class MediaRender:
    """
    跟踪同一分片的请求和单个转码进程。已经取消的工作不能接受新请求。
    """

    def __init__(self, disconnect: Future[None] | None) -> None:
        """
        首个请求拥有一次转码。没有断连通知的调用方始终等待完整输出。

        :param disconnect: 仅由当前请求触发的断连信号
        """
        self._lock = Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._clients = 1
        self._watched = disconnect is not None
        if disconnect is not None:
            disconnect.add_done_callback(self._leave)

    def join(self, disconnect: Future[None] | None) -> bool:
        """
        与最后一次断连互斥，避免新请求等到已经终止的进程。

        :param disconnect: 加入者独立的断连信号
        :return: 是否可以安全复用本次转码
        """
        with self._lock:
            if not self._clients:
                return False
            self._clients += 1
        # 信号可能已经触发，回调会在当前线程立即执行。
        if disconnect is not None:
            disconnect.add_done_callback(self._leave)
        return True

    def _leave(self, _signal: Future[None]) -> None:
        """
        最后一位请求者离开时仅通知本任务的进程退出。工作线程负责等待退出和释放输入。

        :param _signal: 已结束的请求
        """
        with self._lock:
            self._clients -= 1
            process = self._process if not self._clients else None
        if process is not None:
            with suppress(OSError):
                process.kill()

    def check(self) -> None:
        """
        在等待配额、打开输入和提交缓存前检查是否仍有请求。

        :raises InterruptedError: 所有请求均已断开
        """
        with self._lock:
            if not self._clients:
                raise InterruptedError("分片请求已断开")

    def run(self, command: list[str], directory: str | None, timeout: float) -> bytes:
        """
        沿用原有超时和输出策略。断连发生在进程启动期间时也会停止并回收子进程。

        :param command: 已限定协议及输出上限的转码命令
        :param directory: 可选的隔离字幕目录
        :param timeout: 原有转码超时秒数
        :return: 正常退出后得到的完整媒体数据
        """
        if not self._watched:
            return subprocess.run(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  check=True, timeout=timeout).stdout
        self.check()
        with subprocess.Popen(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                with self._lock:
                    self._process = process
                self.check()
                data, _ = process.communicate(timeout=timeout)
                self.check()
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, command)
                return data
            except BaseException:
                process.kill()
                raise
            finally:
                with self._lock:
                    self._process = None
