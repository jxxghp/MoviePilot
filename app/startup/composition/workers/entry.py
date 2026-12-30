"""
单任务子进程入口。在握手后仅导入指定处理器，隔离普通标准输出。
"""

import os
import sys
from typing import Any

from app.adapters.system.workers.protocol import Channel


def dispatch(name: str, request: dict[str, Any], channel: Channel) -> dict[str, Any]:
    """
    严格按宿主内置名称分派，禁止从载荷解析模块或执行路径。
    """
    if name in ("snapshot.migrate", "snapshot.rebuild"):
        from app.adapters.system import snapshotindex

        return snapshotindex.build(request, migrate=name == "snapshot.migrate")
    if name == "anilist.index":
        from app.adapters.external import anilist

        return anilist.build(request)
    if name == "localmedia.index":
        from app.startup.composition.localindex import build

        return build(request, channel)
    raise ValueError("未知的子进程任务")


def worker_main() -> int:
    """
    仅通过专用管道发送协议消息，异常时不回传业务内容或路径。
    """
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        channel = Channel(sys.stdin.buffer, output)
        try:
            name, request = channel.start()
            result = dispatch(name, request, channel)
            channel.send("result", result)
        except Exception as exc:
            channel.send("error", {"code": type(exc).__name__})
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(worker_main())
