"""
用独立解释器验证一次性进程的通信、背压、取消和退出约束。
"""

import json
import sys
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.adapters.external import anilist
from app.adapters.system.workers import process, protocol
from app.runtime.workers.manager import WorkerCancelled, WorkerManager, WorkerSpec
from app.startup.composition.workers import entry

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


def test_worker_channel_sequence() -> None:
    """
    逐帧核对握手和双向请求，重复响应不能冒充下一次调用的结果。
    """
    start = protocol.encode("job", "start", {"name": "localmedia.index", "request": {"root": "目录"}})
    response = protocol.encode("job", "response", {"items": []}, 1)
    output = BytesIO()
    channel = protocol.Channel(BytesIO(start + response + response), output)
    assert channel.start() == ("localmedia.index", {"root": "目录"})
    assert channel.request({"page": 1}) == {"items": []}
    with pytest.raises(OSError, match="顺序错误"):
        channel.request({"page": 2})
    output.seek(0)
    assert [protocol.decode(line, None) for line in output] == [
        ("", "hello", 0, {}),
        ("job", "request", 1, {"page": 1}),
        ("job", "request", 2, {"page": 2}),
    ]


@pytest.mark.parametrize("line", [b"invalid\n", b'{"version":0}\n', protocol.encode("job", "start", {}, -1),
                                  protocol.encode("job", "response", {})])
def test_worker_rejects_invalid_start(line: bytes) -> None:
    """
    损坏、版本不兼容、非法序号与方向错误的首帧均不得进入任务分派。
    """
    channel = protocol.Channel(BytesIO(line), BytesIO())
    with pytest.raises(OSError):
        channel.start()
    assert channel.key == ""


@pytest.mark.parametrize("legacy", [False, True])
def test_anilist_dispatch_builds_batched_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool) -> None:
    """
    从入口分派到真实构建器，跨块解析中文和过期时间，跨提交批次去重并分批读取命中项。
    """
    monkeypatch.setattr(anilist, "_CHUNK", 7)
    items = [{"id": key, "title": f"中文标题{key}"} for key in range(1, 502)]
    items.extend([{"id": 1, "title": "修订", "synonyms": ["乙", "甲"]}, {"id": "1", "title": "文本标识"}])
    source = tmp_path / "source.json"
    payload = {"expires_at": 123456789.125, "items": items} if legacy else items
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8-sig")
    request = dict(root=str(tmp_path), source=str(source), legacy=legacy, expiry=42)
    start = protocol.encode("job", "start", {"name": "anilist.index", "request": request})
    code, reply = _worker_reply(tmp_path, monkeypatch, start)
    assert code == 0 and reply[:3] == ("job", "result", 0)
    receipt = reply[3]
    target = tmp_path / "titles.sqlite"
    expiry = 123456789.125 if legacy else 42
    assert receipt == {"count": 502, "size": target.stat().st_size, "expiry": expiry}
    actual, titles = anilist.lookup(target, {"1", *range(1, 450), 999})
    assert actual == expiry
    assert set(titles) == {"1", *range(1, 450)}
    assert titles[1] == items[-2] and titles["1"] == items[-1] and titles[449] == items[448]


@pytest.mark.parametrize("source, legacy, error", [
    ('[{"id":1,"title":"坏数据"}', False, "结构异常"),
    ('[{"id":1,"title":"无效别名","synonyms":[1]}]', False, "没有有效记录"),
    ('[] extra', False, "多余内容"),
    ('{"items":[],"items":[]}', True, "重复"),
    ('{"items":[],"expires_at":null}', True, "过期时间"),
    ('[{"id":1,"title":"' + '长' * 100 + '"}]', False, "记录过长"),
])
def test_anilist_rejects_invalid_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       source: str, legacy: bool, error: str) -> None:
    """
    截断、无有效记录、尾随数据、异常旧快照和超长条目均不能生成成功回执。
    """
    monkeypatch.setattr(anilist, "_CHUNK", 8)
    monkeypatch.setattr(anilist, "_MAX_ITEM", 64)
    path = tmp_path / "source.json"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        anilist.build(dict(root=str(tmp_path), source=str(path), legacy=legacy, expiry=42))


def _worker_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: bytes) -> tuple[int, tuple]:
    """
    在独立文件描述符上运行真实入口，不重定向测试进程的标准流，验证握手与唯一终帧。
    """
    output = tmp_path / "protocol"
    with output.open("wb") as stdout, (tmp_path / "stderr").open("wb") as stderr:
        streams = SimpleNamespace(stdin=SimpleNamespace(buffer=BytesIO(start)), stdout=stdout, stderr=stderr)
        with monkeypatch.context() as patch:
            patch.setattr(entry, "sys", streams)
            code = entry.worker_main()
    hello, reply = output.read_bytes().splitlines(keepends=True)
    assert protocol.decode(hello, "") == ("", "hello", 0, {})
    return code, protocol.decode(reply, "job")


def test_worker_rejects_unknown_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    模块路径不能代替白名单任务名，错误回执只公开异常类型并返回失败退出码。
    """
    start = protocol.encode("job", "start", {"name": "app.adapters.external.anilist.build", "request": {}})
    assert _worker_reply(tmp_path, monkeypatch, start) == (1, ("job", "error", 0, {"code": "ValueError"}))
