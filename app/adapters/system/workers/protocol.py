"""
私有管道的一次性任务协议。严格区分任务、调用序号和消息方向，不传递可执行对象。
"""

from typing import Any, BinaryIO

from pydantic_core import from_json, to_json

# 兼容大目录的直接子项及媒体库清单。超过单帧预算的数据通过工作目录交付。
MAX_FRAME = 32 * 1024 * 1024
VERSION = 1


def encode(key: str, kind: str, data: dict[str, Any], seq: int = 0) -> bytes:
    """
    序列化单个有界帧，先验证长度再写入管道。
    """
    line: bytes = to_json(dict(version=VERSION, task=key, type=kind, seq=seq, data=data)) + b"\n"
    if len(line) > MAX_FRAME:
        raise OSError("子进程消息超限")
    return line


def decode(line: bytes, key: str | None) -> tuple[str, str, int, dict[str, Any]]:
    """
    只接受完整、同版本的对象消息，禁止将原始内容插入异常文本。
    """
    if len(line) > MAX_FRAME or not line.endswith(b"\n"):
        raise OSError("子进程消息不完整或超限")
    try:
        value = from_json(line, cache_strings=False)
    except ValueError:
        raise OSError("子进程消息无法解析") from None
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != VERSION:
        raise OSError("子进程协议不兼容")
    task, kind, seq, data = (value.get(field) for field in ("task", "type", "seq", "data"))
    if not isinstance(task, str) or (key is not None and task != key):
        raise OSError("子进程任务标识错误")
    if not isinstance(kind, str) or type(seq) is not int or seq < 0 or not isinstance(data, dict):
        raise OSError("子进程消息结构错误")
    return task, kind, seq, data


class Channel:
    """
    子进程端的串行会话，每次最多有一个宿主请求在途。
    """

    def __init__(self, source: BinaryIO, output: BinaryIO) -> None:
        """
        绑定专用管道，首帧握手不携带参数。
        """
        self.source = source
        self.output = output
        self.key = ""
        self.seq = 0

    def send(self, kind: str, data: dict[str, Any], seq: int = 0) -> None:
        """
        每帧立即刷新，保证宿主及时获知状态。
        """
        self.output.write(encode(self.key, kind, data, seq))
        self.output.flush()

    def start(self) -> tuple[str, dict[str, Any]]:
        """
        确认版本后接收唯一任务标识与参数。
        """
        self.send("hello", {})
        key, kind, seq, data = decode(self.source.readline(MAX_FRAME + 1), None)
        if not key or kind != "start" or seq or not isinstance(data.get("request"), dict):
            raise OSError("任务启动消息无效")
        self.key = key
        return data["name"], data["request"]

    def request(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        请求一次受限宿主调用，严格匹配响应序号。
        """
        self.seq += 1
        self.send("request", data, self.seq)
        _, kind, seq, result = decode(self.source.readline(MAX_FRAME + 1), self.key)
        if kind != "response" or seq != self.seq:
            raise OSError("宿主响应顺序错误")
        return result
