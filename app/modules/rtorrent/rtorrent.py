"""
rTorrent XML-RPC 客户端及 SCGI 传输，负责下载器响应映射。
"""

import http.client
import io
import re
import socket
import traceback
import xmlrpc.client
from collections.abc import Buffer, Callable, Iterator, Sequence
from itertools import batched
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypedDict, Union, cast
from urllib.parse import urlparse

from app.runtime.log import logger


class TorrentData(TypedDict):
    """
    rTorrent 多调用结果映射，保留现有下载器字典字段。

    :ivar hash: 种子哈希，供任务操作和筛选使用
    :ivar name: 下载器中的任务名称
    :ivar total_size: 总字节数
    :ivar completed: 已下载字节数
    :ivar dlspeed: 当前下载速率，字节每秒
    :ivar upspeed: 当前上传速率，字节每秒
    :ivar state: 启动状态，0 为停止，1 为启动
    :ivar complete: 选中部分是否已全部下载，0 为未完成，1 为完成；由 ``d.complete`` 与 ``d.is_partially_done``
        合成，与 qBittorrent、Transmission 的"已完成"口径一致，见 ``Rtorrent.get_torrents``
    :ivar save_path: 保存目录
    :ivar tags: custom1 存储的逗号分隔标签
    :ivar is_active: 下载器返回的活动状态
    :ivar is_open: 下载器返回的文件打开状态
    :ivar ratio: 从千分比转换后的分享率
    :ivar content_path: 完整内容路径；下载器未提供时为 None，由调用端回退计算
    :ivar progress: 下载进度百分比，按全部数据计算（只选了部分文件的任务选中部分下完后也不到 100），零大小任务为 0
    """

    hash: str
    name: str
    total_size: Union[int, float]
    completed: Union[int, float]
    dlspeed: Union[int, float]
    upspeed: Union[int, float]
    state: Union[int, float]
    complete: Union[int, float]
    save_path: str
    tags: str
    is_active: Union[int, float]
    is_open: Union[int, float]
    ratio: float
    content_path: Optional[str]
    progress: float


class TorrentFileData(TypedDict):
    """
    rTorrent 文件索引和分块进度的字典合同。

    :ivar id: 文件在种子中的零基索引
    :ivar name: 种子内文件路径
    :ivar size: 文件字节数
    :ivar priority: 下载优先级，0 表示不下载
    :ivar progress: 按已完成分块计算的百分比
    """

    id: int
    name: str
    size: Union[int, float]
    priority: Union[int, float]
    progress: float


def _rpc_rows(value: object) -> Iterator[Sequence[object]]:
    """
    校验 XML-RPC 多调用的二维数组，异常仍由调用方原有错误分支处理。
    """
    if not isinstance(value, (list, tuple)):
        raise TypeError("rTorrent multicall response must be an array")
    for row in value:
        if not isinstance(row, (list, tuple)):
            raise TypeError("rTorrent multicall row must be an array")
        yield row


def _rpc_text(value: object) -> str:
    """
    校验外部返回的文本，不将意外对象强转为路径或标签。
    """
    if not isinstance(value, str):
        raise TypeError("rTorrent response field must be text")
    return value


def _rpc_optional_text(value: object) -> Optional[str]:
    """
    保留下载器空路径返回，使调用端继续回退到保存目录和任务名。
    """
    if value is None:
        return None
    return _rpc_text(value)


def _rpc_number(value: object) -> Union[int, float]:
    """
    保留 XML-RPC 数值原值，拒绝不能执行原有算术的字段。
    """
    if not isinstance(value, (int, float)):
        raise TypeError("rTorrent response field must be numeric")
    return value


def _rpc_integer(value: object) -> int:
    """
    保留比率和分块字段原有的 int 转换，兼容数字字符串。
    """
    if not isinstance(value, (str, bytes, bytearray, int, float)):
        raise TypeError("rTorrent response field must be convertible to int")
    return int(value)


def _complete(whole: object, partial: object, completed: object) -> bool:
    """
    全部完成或选中的文件确有数据且全部完成，未选择任何文件的空任务除外。
    """
    return _rpc_number(whole) == 1 or (_rpc_number(partial) == 1 and _rpc_number(completed) > 0)


class SCGITransport(xmlrpc.client.Transport):
    """
    通过 SCGI 传输 XML-RPC 报文，为 rTorrent 提供直连通道。
    """

    def single_request(
        self, host: Union[str, tuple[str, dict[str, str]]], handler: str,
        request_body: Buffer, verbose: bool = False,
    ) -> tuple[Any, ...]:
        """
        通过临时连接交换 SCGI 报文，并在解析响应前关闭连接。

        :param host: 目标主机及端口，省略端口时使用 5000
        :param handler: 为 XML-RPC 传输接口保留，实际请求路径固定为 /RPC2
        :param request_body: 已经编码的 XML-RPC 请求字节
        :param verbose: 是否启用标准库响应解析的调试输出
        :return: 标准库解码后的 XML-RPC 返回值；连接、协议和服务端故障由调用方处理
        """
        request_body = bytes(request_body)
        if isinstance(host, tuple):
            host = host[0]
        # 建立socket连接
        parsed = urlparse(f"scgi://{host}")
        sock = socket.create_connection(
            (parsed.hostname, parsed.port or 5000), timeout=60
        )
        try:
            # 构造SCGI请求头
            headers = (
                f"CONTENT_LENGTH\x00{len(request_body)}\x00"
                f"SCGI\x001\x00"
                f"REQUEST_METHOD\x00POST\x00"
                f"REQUEST_URI\x00/RPC2\x00"
            )
            # netstring格式: "len:headers,"
            netstring = f"{len(headers)}:{headers},".encode()
            sock.sendall(netstring + request_body)
            response = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
        finally:
            sock.close()

        # 跳过HTTP响应头
        header_end = response.find(b"\r\n\r\n")
        if header_end != -1:
            response = response[header_end + 4 :]

        # 解析XML-RPC响应
        self.verbose = verbose
        return self.parse_response(self._build_response(bytes(response)))

    @staticmethod
    def _build_response(data: bytes) -> http.client.HTTPResponse:
        """
        构造类文件对象用于parse_response。
        """
        class _FakeSocket(io.BytesIO):
            """
            为 HTTPResponse 提供内存 socket 接口，复用标准库 XML-RPC 解码。
            """

            def makefile(self, *args: object, **kwargs: object) -> io.BytesIO:
                """
                返回当前字节流供 HTTPResponse 读取。
                """
                return self

        raw = b"HTTP/1.0 200 OK\r\nContent-Type: text/xml\r\n\r\n" + data
        # HTTPResponse 只调用 makefile；内存适配器由上方实现该接口。
        response = http.client.HTTPResponse(cast(socket.socket, _FakeSocket(raw)))
        response.begin()
        return response


class Rtorrent:
    """
    Rtorrent 下载器客户端，封装连接、任务查询和管理操作。
    """

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        **kwargs: object,
    ) -> None:
        """
        根据显式配置连接 rTorrent；连接失败时保留待重连状态。

        :param host: HTTP 代理地址或 scgi:// 直连地址；缺少时不创建代理
        :param port: 可选端口，提供时追加到 host 后
        :param username: HTTP 代理认证用户名，SCGI 模式不使用
        :param password: HTTP 代理认证密码，SCGI 模式不使用
        :param kwargs: 为统一服务配置保留的额外参数，当前不读取
        """
        self._proxy = None
        self._host = ""
        if host and port:
            self._host = f"{host}:{port}"
        elif host:
            self._host = host
        else:
            logger.error("rTorrent配置不完整！")
            return
        self._username = username
        self._password = password
        self._proxy = self.__login_rtorrent()

    def __login_rtorrent(self) -> Optional[xmlrpc.client.ServerProxy]:
        """
        连接rTorrent。
        """
        if not self._host:
            return None
        try:
            url = self._host
            if url.startswith("scgi://"):
                # SCGI直连模式
                logger.info(f"正在通过SCGI连接 rTorrent：{url}")
                # ServerProxy 仅接受 HTTP 协议地址；该 URI 只用于解析地址，实际报文仍由 SCGITransport 发送。
                proxy_url = "http://" + url[len("scgi://"):]
                proxy = xmlrpc.client.ServerProxy(proxy_url, transport=SCGITransport())
            else:
                # HTTP模式 (通过nginx/ruTorrent代理)
                if not url.startswith("http"):
                    url = f"http://{url}"
                # 注入认证信息到URL
                if self._username and self._password:
                    parsed = urlparse(url)
                    url = f"{parsed.scheme}://{self._username}:{self._password}@{parsed.hostname}"
                    if parsed.port:
                        url += f":{parsed.port}"
                    url += parsed.path or "/RPC2"
                logger.info(
                    f"正在通过HTTP连接 rTorrent：{url.split('@')[-1] if '@' in url else url}"
                )
                proxy = xmlrpc.client.ServerProxy(url)

            proxy.system.client_version()
            return proxy
        except Exception as err:
            stack_trace = "".join(
                traceback.format_exception(None, err, err.__traceback__)
            )[:2000]
            logger.error(f"rTorrent 连接出错：{str(err)}\n{stack_trace}")
            return None

    def is_inactive(self) -> bool:
        """
        判断已配置的下载器是否需要重新连接。

        :return: 连接配置存在但客户端未建立时返回 True；缺少配置时返回 False
        """
        if not self._host:
            return False
        return True if not self._proxy else False

    def reconnect(self) -> None:
        """
        按当前连接配置重建客户端；失败时保留未连接状态。
        """
        self._proxy = self.__login_rtorrent()

    def _selected_rows(self, fields: list[str], hashes: set[str], tags: set[str],
                       completed: bool | None) -> Iterator[Sequence[object]]:
        """
        用哈希和标签筛选大列表，稀疏命中时分批获取详情。旧服务端可回到原多调用。
        """
        proxy = self._proxy
        if not proxy:
            raise ConnectionError("下载器未连接")
        if hashes and len(hashes) <= 32 and all(re.fullmatch("[A-F0-9]{40}", key) for key in hashes):
            try:
                yield from self._details(fields, sorted(hashes))
                return
            except xmlrpc.client.Fault:
                # 不支持 system.multicall 或目标在查询期间删除，以主视图重新确认。
                pass
        if hashes or tags or completed is not None:
            columns = ["d.hash=", "d.custom1="]
            if completed is not None:
                columns.extend(("d.complete=", "d.is_partially_done=", "d.completed_bytes="))
            summary = proxy.d.multicall2("", "main", *columns)
            if not isinstance(summary, (list, tuple)):
                raise TypeError("rTorrent multicall response must be an array")
            if summary and isinstance(summary[0], (list, tuple)) and len(summary[0]) == len(fields):
                yield from _rpc_rows(summary)
                return
            selected = list(self._select_hashes(summary, hashes, tags, completed))
            if not selected:
                return
            # 摘要已完成筛选，释放后再取详情。密集命中时避免数百次 RPC。
            sparse = len(selected) * 4 <= len(summary)
            del summary
            if len(selected) <= 512 or sparse:
                try:
                    yield from self._details(fields, selected)
                    return
                except xmlrpc.client.Fault:
                    # 已产生的结果在消费端按哈希去重。
                    pass
            del selected
        yield from _rpc_rows(proxy.d.multicall2("", "main", *fields))

    @staticmethod
    def _select_hashes(summary: object, hashes: set[str], tags: set[str], completed: bool | None) -> Iterator[str]:
        """
        精简字段先排除无关任务，部分选集仍按已完成的实际字节数判断，旧两列响应延后复核。
        """
        for row in _rpc_rows(summary):
            key, labels = _rpc_text(row[0]), _rpc_text(row[1])
            values = {label.strip() for label in labels.split(",") if label.strip()}
            if (hashes and key.upper() not in hashes) or not tags <= values:
                continue
            if completed and "已整理" in values:
                continue
            if completed is not None and len(row) == 5 and _complete(row[2], row[3], row[4]) != completed:
                continue
            yield key

    def _details(self, fields: list[str], hashes: list[str]) -> Iterator[Sequence[object]]:
        """
        每批最多 32 个任务，逐项核对返回数量、哈希和 RPC 错误。
        """
        if not self._proxy:
            raise ConnectionError("下载器未连接")
        for part in batched(hashes, 32):
            calls = [{"methodName": field.rstrip("="), "params": [key]} for key in part for field in fields]
            results = self._proxy.system.multicall(calls)
            if not isinstance(results, (list, tuple)) or len(results) != len(calls):
                raise ValueError("不完整的 rTorrent 批量响应")
            for key, group in zip(part, batched(results, len(fields)), strict=True):
                if any(not isinstance(value, (list, tuple)) or len(value) != 1 for value in group):
                    raise xmlrpc.client.Fault(-1, "批量调用不可用")
                row = [value[0] for value in group]
                if row[0] != key:
                    raise ValueError("rTorrent 任务标识不匹配")
                yield row

    def get_torrents(
        self,
        ids: Optional[Union[str, list[str]]] = None,
        status: Optional[str] = None,
        tags: Optional[Union[str, list[str]]] = None,
        *, transfer: bool = False,
    ) -> Tuple[List[TorrentData], bool]:
        """
        查询种子任务并按标识和标签筛选。

        :param ids: 种子哈希或哈希列表，省略时查询全部任务
        :param status: 保留的接口参数，当前实现不按此参数筛选
        :param tags: 必须同时包含的标签；字符串按逗号分隔，省略时不按标签筛选
        :return: 任务列表和错误标志；未连接或查询失败时返回空列表及 True，查询无匹配项时错误标志为 False
        """
        if not self._proxy:
            return [], True
        try:
            return list(self.iter_torrents(ids, tags, transfer)), False
        except Exception as err:
            logger.error(f"获取种子列表出错：{str(err)}")
            return [], True

    def iter_transfer(self, tags: str | None) -> Iterator[TorrentData]:
        """
        详情返回后再次确认选中部分已完成，再交付整理。
        """
        for row in self.iter_torrents(None, tags, True):
            if row["complete"] == 1:
                yield row

    def iter_torrents(self, ids: str | list[str] | None, tags: str | list[str] | None,
                      transfer: bool, *, downloading: bool = False) -> Iterator[TorrentData]:
        """
        逐批校验并转换 RPC 返回值，不额外保留整张任务字典列表。
        """
        # 使用d.multicall2获取种子列表
        fields = [
            "d.hash=",
            "d.name=",
            "d.size_bytes=",
            "d.completed_bytes=",
            "d.down.rate=",
            "d.up.rate=",
            "d.state=",
            "d.complete=",
            "d.directory=",
            "d.custom1=",
            "d.is_active=",
            "d.is_open=",
            "d.ratio=",
            "d.base_path=",
            "d.is_partially_done=",
        ]
        hashes = {ids.upper()} if isinstance(ids, str) and ids else {key.upper() for key in ids or ()}
        required = {t.strip() for t in tags.split(",")} if isinstance(tags, str) and tags else set(tags or [])
        seen: set[str] = set()
        completed = False if downloading else True if transfer else None
        for r in self._selected_rows(fields, hashes, required, completed):
            key = _rpc_text(r[0]).upper()
            if key in seen or (hashes and key not in hashes):
                continue
            labels = {label.strip() for label in _rpc_text(r[9]).split(",") if label.strip()}
            if not required <= labels or (transfer and "已整理" in labels):
                continue
            seen.add(key)
            torrent: TorrentData = {
                "hash": _rpc_text(r[0]),
                "name": _rpc_text(r[1]),
                "total_size": _rpc_number(r[2]),
                "completed": _rpc_number(r[3]),
                "dlspeed": _rpc_number(r[4]),
                "upspeed": _rpc_number(r[5]),
                "state": _rpc_number(r[6]),
                "complete": _rpc_number(r[7]),
                "save_path": _rpc_text(r[8]),
                "tags": _rpc_text(r[9]),
                "is_active": _rpc_number(r[10]),
                "is_open": _rpc_number(r[11]),
                "ratio": _rpc_integer(r[12]) / 1000.0 if r[12] else 0,
                "progress": 0,
                "content_path": _rpc_optional_text(r[13]),
            }
            if torrent["total_size"] > 0:
                torrent["progress"] = (
                    torrent["completed"] / torrent["total_size"] * 100
                )
            else:
                torrent["progress"] = 0
            # rTorrent 的 d.complete 只在整个种子的全部分块都完成时才为 1（libtorrent FileList::is_done）。
            # 只选了部分文件的任务，选中部分下完后只有 d.is_partially_done 为 1（需要的分块已全部完成），
            # d.complete 一直是 0：不合成的话，只下几集的任务永远进不了下载器整理。没有任何已下载数据时
            # （例如全部文件都设为不下载）不算完成。
            # 进度仍按全部数据计算，不改成 100：未选中的文件可能因与选中文件共用分块被写入部分数据，工作流
            # "下载完成后整理整个目录"、移动整理后删除任务等按进度 100 判断"目录里的文件都已下完"的地方
            # 不能把这类任务当成已下完。
            if _complete(torrent["complete"], r[14], torrent["completed"]):
                torrent["complete"] = 1

            yield torrent

    def get_completed_torrents(
        self, ids: Optional[Union[str, list[str]]] = None, tags: Optional[Union[str, list[str]]] = None,
        *, transfer: bool = False,
    ) -> Optional[List[TorrentData]]:
        """
        获取已完成的种子任务。

        :param ids: 种子哈希或哈希列表，省略时不限任务
        :param tags: 必须同时包含的标签；字符串按逗号分隔，省略时不按标签筛选
        :return: 匹配的任务列表；未连接或查询失败时返回 None，无匹配项时返回空列表
        """
        if not self._proxy:
            return None
        torrents, error = self.get_torrents(ids=ids, tags=tags, transfer=transfer)
        if error:
            return None
        return [t for t in torrents if t.get("complete") == 1]

    def get_downloading_torrents(
        self, ids: Optional[Union[str, list[str]]] = None, tags: Optional[Union[str, list[str]]] = None
    ) -> Optional[List[TorrentData]]:
        """
        获取尚未完成的种子任务。

        :param ids: 种子哈希或哈希列表，省略时不限任务
        :param tags: 必须同时包含的标签；字符串按逗号分隔，省略时不按标签筛选
        :return: 匹配的任务列表；未连接或查询失败时返回 None，无匹配项时返回空列表
        """
        if not self._proxy:
            return None
        try:
            rows = self.iter_torrents(ids, tags, False, downloading=True)
            return [row for row in rows if row["complete"] == 0]
        except Exception as err:
            logger.error(f"获取正在下载的种子列表出错：{err}")
            return None

    def add_torrent(
        self,
        content: Union[str, bytes],
        is_paused: Optional[bool] = False,
        download_dir: Optional[str] = None,
        tags: Optional[List[str]] = None,
        cookie: Optional[str] = None,
        **kwargs: object,
    ) -> bool:
        """
        通过 XML-RPC 添加种子任务。

        :param content: 种子文件字节、磁力链接或 URL；磁力链接的字节形式先解码为字符串
        :param is_paused: 是否以暂停状态添加
        :param download_dir: 下载器保存目录，省略时不覆盖下载器配置
        :param tags: 写入 d.custom1 的标签列表
        :param cookie: 兼容统一下载接口的站点 Cookie，当前实现不使用
        :param kwargs: 兼容统一调用的额外参数，当前实现不使用
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy or not content:
            return False
        try:
            commands = []
            if download_dir:
                commands.append(f'd.directory.set="{download_dir}"')
            if tags:
                tag_str = ",".join(tags)
                commands.append(f'd.custom1.set="{tag_str}"')

            if isinstance(content, bytes):
                # 检查是否为磁力链接（bytes形式）
                if content.startswith(b"magnet:"):
                    content = content.decode("utf-8", errors="replace")
                else:
                    # 种子文件内容，使用load.raw
                    raw = xmlrpc.client.Binary(content)
                    if is_paused:
                        self._proxy.load.raw("", raw, *commands)
                    else:
                        self._proxy.load.raw_start("", raw, *commands)
                    return True

            # URL或磁力链接
            if is_paused:
                self._proxy.load.normal("", content, *commands)
            else:
                self._proxy.load.start("", content, *commands)
            return True
        except Exception as err:
            logger.error(f"添加种子出错：{str(err)}")
            return False

    def start_torrents(self, ids: Union[str, list[str]]) -> bool:
        """
        启动指定种子任务。

        批量操作按任务依次发送，后续失败不会撤销此前已完成的请求。

        :param ids: 种子哈希或哈希列表
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        try:
            if isinstance(ids, str):
                ids = [ids]
            for tid in ids:
                self._proxy.d.start(tid)
            return True
        except Exception as err:
            logger.error(f"启动种子出错：{str(err)}")
            return False

    def resume_torrents(self, ids: Union[str, list[str]]) -> bool:
        """
        恢复被 ``d.pause`` 暂停的种子任务（``d.resume``）；对已在运行的任务没有影响。

        ``d.start`` 只把任务放进 started 视图，已在该视图中、被暂停的任务不会因此恢复。
        批量操作按任务依次发送，后续失败不会撤销此前已完成的请求。

        :param ids: 种子哈希或哈希列表
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        try:
            for tid in [ids] if isinstance(ids, str) else ids:
                self._proxy.d.resume(tid)
            return True
        except Exception as err:
            logger.error(f"恢复种子出错：{str(err)}")
            return False

    def stop_torrents(self, ids: Union[str, list[str]]) -> bool:
        """
        暂停指定种子任务。

        批量操作按任务依次发送，后续失败不会撤销此前已完成的请求。

        :param ids: 种子哈希或哈希列表
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        try:
            if isinstance(ids, str):
                ids = [ids]
            for tid in ids:
                self._proxy.d.stop(tid)
            return True
        except Exception as err:
            logger.error(f"停止种子出错：{str(err)}")
            return False

    def delete_torrents(self, delete_file: bool, ids: Union[str, list[str]],
                        *, path_mapper: Optional[Callable[[Path], str]] = None) -> bool:
        """
        删除指定种子任务，并按选项删除下载文件。

        先将rTorrent内容路径映射到MoviePilot本地文件系统，文件清理成功后才移除任务。
        清理失败或映射为远程存储时保留任务，以便用户核对和重试。

        :param delete_file: 是否同时删除下载文件
        :param ids: 种子哈希或哈希列表
        :param path_mapper: 将下载器内容路径映射为宿主本地路径；省略时保留直接客户端调用合同
        :return: 文件清理及任务删除均完成时返回 True，失败时返回 False
        """
        if not self._proxy:
            return False
        if not ids:
            return False
        try:
            if isinstance(ids, str):
                ids = [ids]
            for tid in ids:
                if delete_file:
                    base_path = self._proxy.d.base_path(tid)
                    if not base_path:
                        logger.warning("下载器未返回文件路径，保留任务以便人工处理")
                        return False
                    path = Path(_rpc_text(base_path))
                    mapped = path_mapper(path) if path_mapper else path.as_posix()
                    # 云存储URI不能交给本地Path删除；下载器任务也保留以便核对。
                    if ":" in mapped and not (len(mapped) > 2 and mapped[1] == ":"):
                        logger.warning("下载器文件映射为远程存储，拒绝本地删除")
                        return False
                    path = Path(mapped)
                    if path.is_dir():
                        import shutil
                        shutil.rmtree(path)
                    elif path.exists():
                        path.unlink()
                self._proxy.d.erase(tid)
            return True
        except Exception as err:
            logger.error(f"删除种子出错：{str(err)}")
            return False

    def get_files(self, tid: str) -> Optional[List[TorrentFileData]]:
        """
        读取任务的文件大小、下载优先级和完成进度。

        :param tid: 种子哈希
        :return: 文件字典列表；size 单位为字节，progress 为 0 至 100 的百分比；
            哈希为空、未连接或查询失败时返回 None
        """
        if not self._proxy:
            return None
        if not tid:
            return None
        try:
            files = self._proxy.f.multicall(
                tid,
                "",
                "f.path=",
                "f.size_bytes=",
                "f.priority=",
                "f.completed_chunks=",
                "f.size_chunks=",
            )
            result: list[TorrentFileData] = []
            for idx, f in enumerate(_rpc_rows(files)):
                result.append(
                    {
                        "id": idx,
                        "name": _rpc_text(f[0]),
                        "size": _rpc_number(f[1]),
                        "priority": _rpc_number(f[2]),
                        "progress": _rpc_integer(f[3]) / _rpc_integer(f[4]) * 100 if _rpc_integer(f[4]) > 0 else 0,
                    }
                )
            return result
        except Exception as err:
            logger.error(f"获取种子文件列表出错：{str(err)}")
            return None

    def set_files(
        self, torrent_hash: Optional[str] = None, file_ids: Optional[Union[list[int], list[str]]] = None, priority: int = 0
    ) -> bool:
        """
        批量设置文件优先级并通知任务更新优先级。

        rTorrent 的 ``f.priority.set`` 写入后要调用 ``d.update_priorities`` 才会生效。逐个写入中途
        失败时，此前已写入的优先级仍会被尽力刷新，避免它们停留在"读出来已选中、实际未生效"的
        状态；此时仍返回 False，由调用方重新读取实际状态。

        :param torrent_hash: 种子哈希，不接受空值
        :param file_ids: 种子内部的非空文件索引列表
        :param priority: 文件优先级，0 表示不下载，1 表示普通下载
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        if not torrent_hash or not file_ids:
            return False
        written = False
        try:
            for file_id in file_ids:
                self._proxy.f.priority.set(f"{torrent_hash}:f{file_id}", priority)
                written = True
            self._proxy.d.update_priorities(torrent_hash)
            return True
        except Exception as err:
            logger.error(f"设置种子文件状态出错：{str(err)}")
            if written:
                self.update_priorities(torrent_hash)
            return False

    def update_priorities(self, torrent_hash: str) -> bool:
        """
        让任务已写入的文件优先级生效（``d.update_priorities``），重复调用不会改变优先级本身。

        :param torrent_hash: 种子哈希，不接受空值
        :return: 请求完成时返回 True；未连接或请求失败时返回 False
        """
        if not self._proxy or not torrent_hash:
            return False
        try:
            self._proxy.d.update_priorities(torrent_hash)
            return True
        except Exception as err:
            logger.error(f"刷新种子文件优先级出错：{str(err)}")
            return False

    def is_hash_checking(self, torrent_hash: str) -> Optional[bool]:
        """
        查询任务是否正在校验数据（``d.is_hash_checking``）；校验期间任务处于不活动状态。

        :param torrent_hash: 种子哈希，不接受空值
        :return: 正在校验返回 True，未在校验返回 False；未连接或查询失败返回 None
        """
        if not self._proxy or not torrent_hash:
            return None
        try:
            return str(self._proxy.d.is_hash_checking(torrent_hash)) not in ("0", "", "False")
        except Exception as err:
            logger.error(f"查询种子校验状态出错：{str(err)}")
            return None

    def set_torrents_tag(
        self, ids: Union[str, list[str]], tags: List[str], overwrite: bool = False
    ) -> bool:
        """
        将任务标签写入 rTorrent 的 d.custom1 字段。

        :param ids: 种子哈希或哈希列表
        :param tags: 待写入的标签列表
        :param overwrite: 是否覆盖已有标签；默认合并并去重
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        if not ids:
            return False
        try:
            if isinstance(ids, str):
                ids = [ids]
            for tid in ids:
                if overwrite:
                    self._proxy.d.custom1.set(tid, ",".join(tags))
                else:
                    existing = self._proxy.d.custom1(tid)
                    existing_tags = (
                        [t.strip() for t in _rpc_text(existing).split(",") if t.strip()]
                        if existing
                        else []
                    )
                    merged = list(set(existing_tags + tags))
                    self._proxy.d.custom1.set(tid, ",".join(merged))
            return True
        except Exception as err:
            logger.error(f"设置种子Tag出错：{str(err)}")
            return False

    def remove_torrents_tag(self, ids: Union[str, list[str]], tag: Union[str, list[str]]) -> bool:
        """
        移除指定任务的标签，保留其他标签。

        :param ids: 种子哈希或哈希列表
        :param tag: 待移除的单个标签或标签列表
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy:
            return False
        if not ids:
            return False
        try:
            if isinstance(ids, str):
                ids = [ids]
            if isinstance(tag, str):
                tag = [tag]
            for tid in ids:
                existing = self._proxy.d.custom1(tid)
                existing_tags = (
                    [t.strip() for t in _rpc_text(existing).split(",") if t.strip()]
                    if existing
                    else []
                )
                new_tags = [t for t in existing_tags if t not in tag]
                self._proxy.d.custom1.set(tid, ",".join(new_tags))
            return True
        except Exception as err:
            logger.error(f"移除种子Tag出错：{str(err)}")
            return False

    def get_torrent_tags(self, ids: str) -> List[str]:
        """
        读取单个种子在 d.custom1 中保存的标签。

        :param ids: 单个种子哈希
        :return: 标签列表；未连接、标签为空或查询失败时返回空列表
        """
        if not self._proxy:
            return []
        try:
            existing = self._proxy.d.custom1(ids)
            return (
                [t.strip() for t in _rpc_text(existing).split(",") if t.strip()]
                if existing
                else []
            )
        except Exception as err:
            logger.error(f"获取种子标签出错：{str(err)}")
            return []

    def get_torrent_id_by_tag(
        self, tags: Union[str, list[str]], status: Optional[str] = None
    ) -> Optional[str]:
        """
        通过临时标签查找新任务，找到后尝试移除查询标签。

        每次查询前等待 3 秒；移除临时标签失败不影响返回已找到的哈希。

        :param tags: 需要同时匹配的临时标签；字符串按单个标签处理
        :param status: 保留的兼容参数，当前不参与筛选
        :return: 首个匹配任务的哈希；最多查询 9 次仍未找到时返回 None
        """
        import time

        if isinstance(tags, str):
            tags = [tags]
        torrent_id = None
        for i in range(1, 10):
            time.sleep(3)
            if not self._proxy:
                continue
            try:
                summary = self._proxy.d.multicall2("", "main", "d.hash=", "d.custom1=")
                torrent_id = next(self._select_hashes(summary, set(), set(tags), None), None)
                del summary
            except Exception as err:
                logger.error(f"查询临时标签出错：{err}")
                continue
            if torrent_id:
                for tag in tags:
                    self.remove_torrents_tag(ids=torrent_id, tag=[tag])
                break
        return torrent_id

    @staticmethod
    def __build_throttle_name(torrent_hash: str) -> str:
        """
        生成单任务限速组名称。
        """
        return f"mp_{torrent_hash.lower()[:16]}"

    def change_torrent(
            self,
            hash_string: str,
            upload_limit: Optional[float] = None,
            download_limit: Optional[float] = None,
    ) -> bool:
        """
        修改单个种子的上传和下载限速。

        :param hash_string: 种子Hash
        :param upload_limit: 上传限速，单位 KB/s，0 表示不限速
        :param download_limit: 下载限速，单位 KB/s，0 表示不限速
        :return: 是否修改成功
        """
        if not self._proxy or not hash_string:
            return False
        try:
            throttle_name = self.__build_throttle_name(hash_string)
            if download_limit is not None:
                self._proxy.throttle.down.max.set(
                    throttle_name,
                    int(float(download_limit) * 1024),
                )
            if upload_limit is not None:
                self._proxy.throttle.up.max.set(
                    throttle_name,
                    int(float(upload_limit) * 1024),
                )
            self._proxy.d.throttle_name.set(hash_string, throttle_name)
            return True
        except Exception as err:
            logger.error(f"设置种子限速出错：{str(err)}")
            return False

    def set_torrent_location(self, hash_string: str, location: str) -> bool:
        """
        修改种子任务的保存目录。

        仅修改 rTorrent 的目录配置，不负责移动已有文件。

        :param hash_string: 种子哈希
        :param location: 下载器可访问的新目录路径，不接受空值
        :return: 请求完成时返回 True；未连接或请求失败时返回 False，不代表任务已完成该动作
        """
        if not self._proxy or not hash_string or not location:
            return False
        try:
            self._proxy.d.directory.set(hash_string, location)
            return True
        except Exception as err:
            logger.error(f"设置种子保存目录出错：{str(err)}")
            return False

    def transfer_info(self) -> Optional[Dict[str, object]]:
        """
        获取下载器全局传输统计。

        :return: 包含上下行速度（字节/秒）与累计传输量（字节）的字典；未连接或查询失败时返回 None
        """
        if not self._proxy:
            return None
        try:
            return {
                "dl_info_speed": self._proxy.throttle.global_down.rate(),
                "up_info_speed": self._proxy.throttle.global_up.rate(),
                "dl_info_data": self._proxy.throttle.global_down.total(),
                "up_info_data": self._proxy.throttle.global_up.total(),
            }
        except Exception as err:
            logger.error(f"获取传输信息出错：{str(err)}")
            return None
