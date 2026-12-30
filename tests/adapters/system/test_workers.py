"""
用独立解释器验证一次性进程的通信、背压、取消和退出约束。
"""

import sys
from pathlib import Path
from threading import Event

import pytest

from app.adapters.system.workers import process, protocol
from app.runtime.workers.manager import WorkerCancelled, WorkerManager, WorkerSpec

_CHILD = """
import sys, time
from app.adapters.system.workers.protocol import Channel
c = Channel(sys.stdin.buffer, sys.stdout.buffer)
name, data = c.start()
if name == 'cancel':
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    c.send('progress', {'value': 1})
    time.sleep(30)
if name == 'sleep':
    time.sleep(30)
if name == 'partial':
    print('{', end='')
    sys.exit(0)
if name == 'empty':
    sys.exit(0)
c.send('progress', {'value': 25})
if name == 'call':
    data = c.request(data)
c.send('result', data)
if name == 'duplicate':
    c.send('result', {})
if name == 'exit':
    sys.exit(1)
"""


def test_worker_exchange_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    真实管道双向传输跨缓冲区的大消息，工作目录保留到宿主消费完毕。
    """
    monkeypatch.setattr(process, "_command", lambda: [sys.executable, "-c", _CHILD])
    manager = WorkerManager()
    events = []
    with process.workspace(tmp_path, "task-") as root:
        with manager.reserve(WorkerSpec("call")) as task:
            data = {"value": "测试" * 20000}
            result = process.run_process(task, data, lambda value: events.append(value), lambda msg: dict(reply=msg))
        assert result == {"reply": data} and events == [25]
        assert root.is_dir() and manager.history()[-1]["status"] == "success"
    assert not root.exists()


@pytest.mark.parametrize("name", ["partial", "duplicate", "empty", "exit", "call", "sleep", "cancel"])
def test_worker_failure_releases_quota(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """
    截断、重复、缺回执、异常退出、越权反向调用、超时与取消都不能提交或占住下一任务。
    """
    monkeypatch.setattr(process, "_command", lambda: [sys.executable, "-c", _CHILD])
    manager = WorkerManager()
    cancel = Event()
    error = {"sleep": TimeoutError, "cancel": WorkerCancelled}.get(name, OSError)
    with pytest.raises(error), manager.reserve(WorkerSpec(name, timeout=0.25 if name == "sleep" else 5),
                                              cancel=cancel) as task:
        process.run_process(task, {}, lambda **_: cancel.set() if name == "cancel" else None)
    with manager.reserve(WorkerSpec("ok", wait=1)) as task:
        assert process.run_process(task, {}) == {}
    assert manager.stop()


def test_worker_admission_and_shutdown() -> None:
    """
    重任务串行，大内存模式允许一个轻任务并行。关闭超时保留在途执行权。
    """
    manager = WorkerManager()
    with pytest.raises(WorkerCancelled), manager.reserve(WorkerSpec("first", heavy=True)) as first:
        with pytest.raises(TimeoutError), manager.reserve(WorkerSpec("heavy", heavy=True, wait=0.01), parallel=True):
            pytest.fail("重型任务不应同时运行")
        with manager.reserve(WorkerSpec("light", wait=1), parallel=True):
            with pytest.raises(TimeoutError), manager.reserve(WorkerSpec("third", wait=0.01), parallel=True):
                pytest.fail("超出进程限额")
        assert not manager.stop(timeout=0)
        first.check()
    assert manager.stop()
    with pytest.raises(WorkerCancelled), manager.reserve(WorkerSpec("closed")):
        pytest.fail("停止后不应接收新任务")
    assert manager.reopen()
    with manager.reserve(WorkerSpec("restarted")) as task:
        task.check()


def test_unregistered_and_malformed(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    产品入口拒绝未知分派，协议拒绝标识不符和超长帧。
    """
    with pytest.raises(OSError), WorkerManager().reserve(WorkerSpec("unknown", timeout=5)) as task:
        process.run_process(task, {})
    with pytest.raises(OSError):
        protocol.decode(protocol.encode("wrong", "progress", {}), "expected")
    monkeypatch.setattr(protocol, "MAX_FRAME", 10)
    with pytest.raises(OSError):
        protocol.encode("task", "result", {})


@pytest.mark.parametrize("local", [True, False])
def test_cold_worker_avoids_host_imports(local: bool) -> None:
    """
    在全新解释器中检查默认本机扫描和中文构建依赖，避免意外装载宿主和无关提供方。
    """
    import subprocess

    probe = """
import sys
from app.startup.composition.workers import entry
if sys.argv[1] == 'True':
    from app.startup.composition.localindex import _configure
    _configure({}, [])
    from app.modules.localmedia.library import LocalCatalog
else:
    from app.adapters.external import anilist
    assert 'app.modules.localmedia.library' not in sys.modules
for name in ('app.runtime.config', 'app.agent', 'app.scheduler', 'app.main', 'app.db',
             'app.modules.filemanager', 'app.adapters.network.http', 'sqlalchemy', 'fastapi', 'PIL'):
    assert name not in sys.modules, name
"""
    subprocess.run([sys.executable, "-c", probe, str(local)], check=True, timeout=30)
