"""
有界读取 JSON 容器，允许调用方选择逐项解析的嵌套层级。
"""

import json
from collections.abc import Iterator
from typing import Any, TextIO


class JsonStream:
    """
    逐块消费 UTF-8 文本，限制一次解码的值长度。
    """

    def __init__(self, stream: TextIO, limit: int = 1024 * 1024):
        """
        绑定输入流，单条值默认至多一百万个字符左右。
        """
        self.stream = stream
        self.limit = limit
        self.buffer = ""
        self.offset = 0
        self.decoder = json.JSONDecoder()

    def _read(self) -> bool:
        """
        仅保留尚未消费的后缀。
        """
        if len(self.buffer) - self.offset > self.limit:
            raise ValueError("JSON 单条内容过长")
        chunk = self.stream.read(65536)
        self.buffer = self.buffer[self.offset:] + chunk
        self.offset = 0
        return bool(chunk)

    def peek(self) -> str:
        """
        跳过空白并预读分隔符，文件结束返回空字符串。
        """
        while True:
            while self.offset < len(self.buffer):
                token = self.buffer[self.offset]
                if token not in " \t\r\n":
                    return token
                self.offset += 1
            if not self._read():
                return ""

    def _take(self, token: str) -> None:
        """
        强制匹配结构字符，拒绝截断数据。
        """
        if self.peek() != token:
            raise ValueError("JSON 分隔符错误")
        self.offset += 1

    def value(self) -> Any:
        """
        跨块解码一个值，数值需要读到分隔符才能确定边界。
        """
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.offset)
            except json.JSONDecodeError:
                if not self._read():
                    raise
                continue
            if end - self.offset > self.limit:
                raise ValueError("JSON 单条内容过长")
            if type(value) in (int, float) and self.buffer[end:end + 1] not in (",", "}", "]", " ", "\n", "\r", "\t"):
                if self._read():
                    continue
                raise ValueError("JSON 数字不完整")
            self.offset = end
            return value

    def keys(self) -> Iterator[str]:
        """
        顺序返回对象键，调用方须在继续迭代前消费对应值。
        """
        self._take("{")
        if self.peek() != "}":
            while True:
                if self.peek() != '"':
                    raise ValueError("JSON 键必须是字符串")
                key = self.value()
                self._take(":")
                yield key
                if self.peek() != ",":
                    break
                self._take(",")
        self._take("}")

    def items(self) -> Iterator[Any]:
        """
        逐条返回数组元素。
        """
        self._take("[")
        if self.peek() != "]":
            yield self.value()
            while self.peek() == ",":
                self._take(",")
                yield self.value()
        self._take("]")

    def finish(self) -> None:
        """
        拒绝单一容器后的杂项数据。
        """
        if self.peek():
            raise ValueError("JSON 末尾有多余数据")
