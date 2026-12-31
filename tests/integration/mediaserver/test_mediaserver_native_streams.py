"""
验证原生播放器按媒体服务器条目优先选流，单文件票据只读取本地媒体。
"""

import asyncio
from contextlib import aclosing, nullcontext
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from plexapi.video import Movie

from app.adapters import mediastream
from app.adapters.system import locallibrary as files
from app.api.dependencies.auth import get_current_active_user
from app.api.endpoints import mediaserver
from app.application.playback import PlaybackSessionRegistry
from app.application.storage import StorageHelper
from app.chain.storage import StorageChain
from app.modules.emby.emby import Emby
from app.modules.jellyfin.jellyfin import Jellyfin
from app.modules.navidrome import NavidromeModule
from app.modules.plex.plex import Plex
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.schemas.file import FileItem
from app.schemas.mediaserver import MediaServerItem, MediaServerItemDetail, MediaServerMediaSource
from app.schemas.system import StorageConf
from app.schemas.token import TokenPayload


@pytest.fixture
def playback_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """
    连接实际流路由和离线媒体服务器替身，本地与上游内容使用不同字节。

    :param monkeypatch: 自动还原路由和媒体服务器替身
    :param tmp_path: 隔离媒体文件目录
    :yield: 测试客户端、服务器链替身和本地媒体路径
    """
    path = tmp_path / "episode.mkv"
    path.write_bytes(b"local-file")
    item = MediaServerItem(item_id="episode-1", item_type="Episode", title="第一集", path=str(path))
    chain = Mock()
    chain.find_item.return_value = ("Emby-客厅", item)
    chain.get_stream_url.return_value = "http://media.test/stream?server_key=synthetic-only"
    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_args, **_kwargs: {"media.test"})
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    app.dependency_overrides[mediaserver.verify_token] = lambda: TokenPayload(sub=17)
    app.dependency_overrides[mediaserver.verify_media_stream_token] = lambda: TokenPayload(sub=17)
    with TestClient(app) as client:
        yield client, chain, path


@pytest.fixture
def storage_streams(monkeypatch, playback_client):
    """
    通过真实存储链、插件能力调度、票据加密和 HTTP 路由连接两个离线账号。
    """
    accounts = [StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(accounts)))
    monkeypatch.setattr(mediastream, "get_runtime_setting", lambda _key: "synthetic-storage-ticket-secret")
    calls, rotate = [], []
    contents = {"nas-home": b"home-movie-bytes", "nas-backup": b"back-movie-bytes"}

    class Streams:
        """
        明确声明实例能力的内存插件，记录实际账号并可在直链失败后触发改序。
        """

        supports_storage_instances = True

        @staticmethod
        def get_name():
            """
            返回本用例的离线提供方名称。
            """
            return "storage-stream-fixture"

        @staticmethod
        def get_priority():
            """
            保持单个离线提供方的稳定调度顺序。
            """
            return 1

        def supports_file_stream(self, storage):
            """
            声明两个受测账号的流式能力，不访问外部文件。
            """
            return storage in contents

        def get_file_stream_url(self, fileitem):
            """
            模拟没有 HTTP 直链，并可在回退前改变配置顺序。
            """
            calls.append(("url", fileitem.storage, StorageHelper().get_storage_id("smb")))
            if rotate:
                rotate.clear()
                accounts.reverse()
            return None

        def open_file_stream(self, fileitem):
            """
            按精确账号返回可寻址内存句柄，两账号同路径的内容不同。
            """
            calls.append(("open", fileitem.storage, StorageHelper().get_storage_id("smb")))
            value = contents[fileitem.storage]
            return BytesIO(value), len(value)

    provider = Streams()
    errors = Mock()
    chain = object.__new__(StorageChain)
    chain._module_dispatcher = ModuleInvocationDispatcher(
        module_catalog=SimpleNamespace(get_running_modules=lambda _method: []),
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: {("streams", "离线流插件"): {
            method: getattr(provider, method) for method in ("supports_file_stream", "get_file_stream_url", "open_file_stream")
        }}), plugin_error_handler=errors,
        system_error_handler=errors, rate_limit_handler=errors,
    )
    monkeypatch.setattr(mediaserver, "StorageChain", lambda: chain)
    client = playback_client[0]
    client.app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id=17, is_superuser=True)
    return client, accounts, calls, rotate, errors


@pytest.mark.parametrize("invalidated", ["deleted", "retyped"])
def test_encrypted_instance_tickets_survive_reorder_and_invalidated_account_never_falls_back(storage_streams, invalidated):
    """
    两个同路径文件的真实加密票据固定账号，改序不换内容，删除后不回落兄弟账号。
    """
    client, accounts, calls, _rotate, errors = storage_streams
    tickets = []
    for storage in ("smb", "nas-backup"):
        response = client.post("/api/v1/mediaserver/stream-ticket", json={
            "file": {"storage": storage, "path": "/share/movie.mp4", "type": "file"}, "media_type": "video",
        })
        assert response.status_code == 200
        tickets.append(response.json()["data"]["item_id"])
    assert [mediastream._resolve_storage_file_stream_ticket(ticket, 17)[0].storage for ticket in tickets] == ["nas-home", "nas-backup"]
    accounts.reverse()
    for ticket, content in zip(tickets, (b"home", b"back")):
        response = client.get("/api/v1/mediaserver/stream", params={"itemid": ticket}, headers={"Range": "bytes=0-3"})
        assert response.status_code == 206 and response.content == content
    assert [call[1] for call in calls] == ["nas-home", "nas-home", "nas-backup", "nas-backup"]
    accounts[:] = [account for account in accounts if account.id != "nas-home"]
    if invalidated == "retyped":
        accounts.append(StorageConf(id="nas-home", type="alipan"))
    calls.clear()
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": tickets[0]})
    assert response.status_code == 404 and calls == []
    response = client.head("/api/v1/mediaserver/stream", params={"itemid": tickets[1]})
    assert response.status_code == 200 and response.headers["content-length"] == "16"
    errors.assert_not_called()


def test_ticket_identity_remains_bound_between_resolution_and_storage_dispatch(storage_streams, monkeypatch):
    """
    加密账号校验后再删除账号，实际流调用仍依据已核验快照拒绝副作用。
    """
    client, accounts, calls, _rotate, errors = storage_streams
    response = client.post("/api/v1/mediaserver/stream-ticket", json={
        "file": {"storage": "nas-home", "path": "/share/movie.mp4", "type": "file"}, "media_type": "video",
    })
    ticket = response.json()["data"]["item_id"]
    playback_source = mediaserver._playback_source

    def invalidate(*args, **kwargs):
        """
        在票据解码完成后、流提供方开始之前移除原账号。
        """
        accounts[:] = [account for account in accounts if account.id != "nas-home"]
        return playback_source(*args, **kwargs)

    monkeypatch.setattr(mediaserver, "_playback_source", invalidate)
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": ticket})
    assert response.status_code == 501 and calls == []
    errors.assert_not_called()


def test_legacy_type_ticket_keeps_entry_account_between_url_and_handle_fallback(storage_streams):
    """
    旧票据按入口首项读取，直链失败期间改序也不改变后续句柄账号和插件类型索引。
    """
    client, accounts, calls, rotate, errors = storage_streams
    ticket = mediastream._create_storage_file_stream_ticket(FileItem(storage="smb", path="/share/movie.mp4"), 17)
    rotate.append(True)
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": ticket}, headers={"Range": "bytes=0-3"})
    assert response.status_code == 206 and response.content == b"home"
    assert calls == [("url", "nas-home", "nas-home"), ("open", "nas-home", "nas-home")]
    assert accounts[0].id == "nas-backup" and StorageHelper().get_storage_id("smb") == "nas-backup"
    errors.assert_not_called()


@pytest.mark.parametrize("storage", ["nas-home", "nas-backup"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("storage_headers,expected_agent", [
    ({}, "MoviePilot-Storage-Test/1.0"),
    ({"user-agent": "Storage-Signed-UA/1.0"}, "Storage-Signed-UA/1.0"),
])
def test_storage_ticket_stream_preserves_account_and_user_agent(
    monkeypatch, storage_streams, storage, method, storage_headers, expected_agent,
):
    """
    两账号的真实票据流均透传播放器 UA，并优先保留提供方签链 UA。

    :param monkeypatch: 自动恢复离线网络与直链替身
    :param storage_streams: 真实路由、存储链和隔离账号
    :param storage: 本次票据绑定的精确账号
    :param method: 普通读取或只读探测
    :param storage_headers: 提供方要求的直链请求头
    :param expected_agent: 上游实际应收到的 UA
    """
    client, _accounts, calls, _rotate, errors = storage_streams
    bound_accounts = []

    def direct_url(fileitem):
        """
        记录流请求经过冻结身份绑定后的账号，仅替换外部直链获取。

        :param fileitem: 真实票据和账号作用域解析后的文件
        :return: 离线直链及签链头
        """
        bound_accounts.append(fileitem.storage)
        return f"http://media.test/{fileitem.storage}/movie.mp4", storage_headers

    monkeypatch.setattr(mediaserver.StorageChain(), "get_file_stream_url", direct_url)
    request = upstream_response(monkeypatch, 206)
    monkeypatch.setattr(mediastream, "_validate_stream_url", lambda url, **_kwargs: url)
    ticket_response = client.post("/api/v1/mediaserver/stream-ticket", json={
        "file": {"storage": storage, "path": "/share/movie.mp4", "type": "file"}, "media_type": "video",
    })
    assert ticket_response.status_code == 200
    ticket = ticket_response.json()["data"]["item_id"]
    response = client.request(method, "/api/v1/mediaserver/stream", params={"itemid": ticket}, headers={
        "Range": "bytes=2-5", "User-Agent": "MoviePilot-Storage-Test/1.0",
    })
    assert response.status_code == 206
    assert response.content == (b"mote" if method == "GET" else b"")
    assert bound_accounts == [storage] and calls == []
    headers = {key.lower(): value for key, value in request.get_stream.call_args.kwargs["headers"].items()}
    assert headers["user-agent"] == expected_agent
    assert headers["range"] == "bytes=2-5"
    errors.assert_not_called()


def upstream_response(monkeypatch: pytest.MonkeyPatch, status_code: int, content_type: str = "video/mp4") -> Mock:
    """
    提供带 Range 响应头的离线 HTTP 上游，并保留请求以检查转发范围。

    :param monkeypatch: 自动恢复网络出口
    :param status_code: 上游响应码
    :param content_type: 上游媒体类型
    :return: HTTP 请求工具替身
    """
    response = Mock(status_code=status_code)
    response.headers = {
        "Content-Type": content_type, "Content-Length": "4",
        "Content-Range": "bytes 2-5/10", "Accept-Ranges": "bytes",
    }
    response.iter_content.return_value = [b"mote"]
    request = Mock()
    request.get_stream.return_value = nullcontext(response)
    monkeypatch.setattr(mediastream, "RequestUtils", Mock(return_value=request))
    return request


@pytest.mark.parametrize("local_file_exists", [True, False])
def test_library_stream_uses_server_before_local_file(
    monkeypatch: pytest.MonkeyPatch, playback_client, local_file_exists: bool
) -> None:
    """
    媒体服务器条目在本地有无同名文件时都优先读取上游，且不向 App 暴露服务凭据。
    """
    client, chain, path = playback_client
    if not local_file_exists:
        path.unlink()
    request = upstream_response(monkeypatch, 206)
    manifest_response = client.get(
        "/api/v1/mediaserver/stream-info", params={"itemid": "episode-1", "server": "Emby-客厅"}
    )
    assert manifest_response.status_code == 200
    manifest = manifest_response.json()["data"]
    response = client.get(manifest["content_url"], headers={"Range": "bytes=2-5"})
    assert response.status_code == 206
    assert response.content == b"mote"
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert "server_key" not in manifest_response.text
    assert str(path) not in manifest_response.text
    assert parse_qs(urlsplit(manifest["content_url"]).query) == {
        "itemid": ["episode-1"], "server": ["Emby-客厅"],
    }
    assert chain.find_item.call_args.kwargs["server"] == "Emby-客厅"
    chain.get_stream_url.assert_called_with("Emby-客厅", "episode-1", "Episode")
    assert request.get_stream.call_args.kwargs["headers"]["Range"] == "bytes=2-5"


@pytest.mark.asyncio
async def test_segment_watcher_only_listens_until_response() -> None:
    """
    只有分片读取监听断开通知，客户端断开触发回收，正常返回时没有遗留的接收任务。
    """
    queue: asyncio.Queue[dict] = asyncio.Queue()
    scope = {"type": "http", "method": "GET", "query_string": b"segment=1.ts", "app": FastAPI()}
    for overrides in ({"method": "HEAD"}, {"query_string": b"quality=720.m3u8"}):
        ignored = Request({**scope, **overrides}, queue.get)
        async with aclosing(mediaserver.watch_segment(ignored)) as dependency:
            await anext(dependency)
            assert not hasattr(ignored.state, "segment_disconnect")

    request = Request(scope, queue.get)
    async with aclosing(mediaserver.watch_segment(request)) as dependency:
        await anext(dependency)
        signal = request.state.segment_disconnect
        queue.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        await asyncio.sleep(0)
        assert queue.empty() and not signal.done()
        queue.put_nowait({"type": "http.disconnect"})
        await asyncio.sleep(0)
        assert not signal.done()
        await asyncio.wait_for(asyncio.wrap_future(signal), 2)

    complete = Request(scope, queue.get)
    async with aclosing(mediaserver.watch_segment(complete)) as dependency:
        await anext(dependency)
        await asyncio.sleep(0)
    queue.put_nowait({"type": "http.disconnect"})
    await asyncio.sleep(0)
    assert queue.qsize() == 1 and complete.state.segment_disconnect.done()


def test_web_hls_binds_original_and_proxies_only_requested_segment(playback_client, monkeypatch):
    """
    保留原画版本与会话，按实际版本时长切片。通过真实回环验证上游范围与会话头，不读取同名文件。
    """
    client, chain, path = playback_client
    registry = PlaybackSessionRegistry()
    monkeypatch.setattr(mediaserver, "get_playback_session_registry", lambda: registry)
    monkeypatch.setattr(files, "conversion_capabilities", lambda: {"libx264", "aac", "scale", "format"})
    chain.item_detail.return_value = MediaServerItemDetail(
        item_id="episode-1", title="剧集", duration_ms=40000, resume_position_ms=6000,
        media_sources=[MediaServerMediaSource(id="first"),
                       MediaServerMediaSource(id="cut", container="mkv", duration_ms=8200)],
    )
    chain.prepare_playback_session.return_value = {
        "play_session_id": "viewer-session", "media_source_id": "cut",
        "stream_headers": {"X-Playback": "secret-header"},
    }
    upstream = upstream_response(monkeypatch, 206)
    params = {"server": "Emby-客厅", "itemid": "episode-1", "media_source_id": "cut"}
    endpoint = "/api/v1/mediaserver/stream-info"
    assert "compatible_url" not in client.get(endpoint, params=params).json()["data"]
    info = client.get(endpoint, params={**params, "web_playback": 1}).json()["data"]
    assert info["resume_position_ms"] == 6000 and info["media_source_id"] == "cut"
    assert "transcode" not in info["content_url"]
    master = info["compatible_url"]
    assert client.head(master).content == b""
    response = client.get(master)
    assert response.headers["content-type"] == "application/vnd.apple.mpegurl"
    assert response.headers["cache-control"] == "private, no-store"
    assert "secret-header" not in response.text and "server_key" not in response.text
    assert "720.m3u8" in response.text and "480.m3u8" in response.text
    playlist = urljoin(master, response.text.splitlines()[-1])
    body = client.get(playlist).text
    assert "#EXTINF:2.200000," in body
    segment = urljoin(playlist, body.splitlines()[-2])
    assert "segment=1.ts" in segment
    assert client.head(segment).status_code == 200
    assert client.get(segment.replace("1.ts", "2.ts")).status_code == 404
    assert client.get(segment.replace("480.m3u8", "999.m3u8")).status_code == 404
    state, skip, _ = registry.begin_progress_event(
        play_session_id="viewer-session", user_id=17, username=None, server="Emby-客厅", server_type="emby",
        item_id="episode-1", media_source_id="first", state="playing", seq=2, client_id=None,
        platform="Web", app_version=None, device_name=None, play_method="Transcode",
    )
    assert skip and state.media_source_id == "cut"
    assert client.get(segment.replace("cut", "first")).status_code == 403
    assert client.get(segment.replace("viewer-session", "expired")).status_code == 403
    client.app.dependency_overrides[mediaserver.verify_media_stream_token] = lambda: TokenPayload(sub=99)
    assert client.get(segment).status_code == 403
    client.app.dependency_overrides[mediaserver.verify_media_stream_token] = lambda: TokenPayload(sub=17)
    upstream.get_stream.assert_not_called()

    def convert(_job, command, _directory, timeout):
        """
        代替 FFmpeg 从回环输入定位，验证不向子进程传递密钥、上游地址或文件名。

        :param _job: 本次转码任务
        :param command: 实际生成的 FFmpeg 参数
        :param _directory: 可选工作目录
        :param timeout: 当前命令超时秒数
        :return: 模拟的分片输出
        """
        assert command[command.index("-ss") + 1] == "6"
        assert float(command[command.index("-t") + 1]) == pytest.approx(2.2)
        assert "1150k" in command and "libx264" in command and "aac" in command
        assert timeout == 45 and str(path) not in str(command)
        assert "secret-header" not in str(command) and "server_key" not in str(command)
        target = urlsplit(command[command.index("-i") + 1])
        assert target.hostname == "127.0.0.1"
        connection = HTTPConnection(target.hostname, target.port, timeout=3)
        try:
            connection.request("GET", target.path, headers={"Range": "bytes=2-5"})
            result = connection.getresponse()
            assert result.status == 206 and result.read() == b"mote"
        finally:
            connection.close()
        return b"video-segment"

    monkeypatch.setattr(files.MediaRender, "run", convert)
    rendered = client.get(segment)
    assert rendered.content == b"video-segment" and rendered.headers["content-type"] == "video/mp2t"
    assert chain.get_stream_url.call_args.kwargs["media_source_id"] == "cut"
    assert chain.get_stream_url.call_args.kwargs["play_session_id"] == "viewer-session"
    headers = upstream.get_stream.call_args.kwargs["headers"]
    assert headers["Range"] == "bytes=2-5" and headers["X-Playback"] == "secret-header"
    upstream.close.assert_called_once()
    state.stopped_reported = True
    assert client.get(segment).status_code == 403


@pytest.mark.parametrize("duration,enabled", [(None, True), (43200001, True), (60000, False)])
def test_web_transcode_requires_bounded_duration_and_ffmpeg(playback_client, monkeypatch, duration, enabled):
    """
    无可靠时间轴或缺少编码器时仍能播放原画，拼接参数不能启用未授权的转码。
    """
    client, chain, _ = playback_client
    registry = PlaybackSessionRegistry()
    monkeypatch.setattr(mediaserver, "get_playback_session_registry", lambda: registry)
    features = {"libx264", "aac", "scale", "format"} if enabled else set()
    monkeypatch.setattr(files, "conversion_capabilities", lambda: features)
    chain.item_detail.return_value = MediaServerItemDetail(item_id="episode-1", title="剧集", duration_ms=duration)
    params = {"server": "Emby-客厅", "itemid": "episode-1", "web_playback": 1}
    info = client.get("/api/v1/mediaserver/stream-info", params=params).json()["data"]
    assert "compatible_url" not in info
    assert client.get(info["content_url"] + "&transcode=auto").status_code == 403


def test_server_without_raw_stream_falls_back_to_local_file(playback_client) -> None:
    """
    适配器未实现原始文件流时，保留已授权条目的本地 Range 播放。
    """
    client, chain, _ = playback_client
    chain.get_stream_url.return_value = None
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": "episode-1"}, headers={"Range": "bytes=0-4"})
    assert response.status_code == 206
    assert response.content == b"local"
    chain.get_stream_url.assert_called_once_with("Emby-客厅", "episode-1", "Episode")


@pytest.mark.parametrize("upstream_status", [404, 405, 501, 200])
def test_unsupported_server_stream_falls_back_to_local_range(
    monkeypatch: pytest.MonkeyPatch, playback_client, upstream_status: int
) -> None:
    """
    上游明确无流接口或忽略 Range 时，在响应发送前回退本地文件相同字节范围。
    """
    client, _, _ = playback_client
    upstream_response(monkeypatch, upstream_status)
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": "episode-1"}, headers={"Range": "bytes=0-4"})
    assert response.status_code == 206
    assert response.content == b"local"
    assert response.headers["content-range"] == "bytes 0-4/10"


@pytest.mark.parametrize("upstream_status", [401, 403, 500, 416])
def test_authentication_or_server_errors_do_not_change_source(
    monkeypatch: pytest.MonkeyPatch, playback_client, upstream_status: int
) -> None:
    """
    鉴权、服务器错误与越界范围不被误判为缺少文件流接口。
    """
    client, _, _ = playback_client
    upstream_response(monkeypatch, upstream_status)
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": "episode-1"}, headers={"Range": "bytes=0-4"})
    assert response.status_code == (416 if upstream_status == 416 else 502)
    assert response.content != b"local"


@pytest.mark.parametrize("content_type", ["text/html", "application/json", "application/xhtml+xml"])
def test_server_page_is_not_used_as_a_media_stream(
    monkeypatch: pytest.MonkeyPatch, playback_client, content_type: str
) -> None:
    """
    媒体服务器返回网页或 JSON 而非文件流时，不把错误页面送给播放器。
    """
    client, _, _ = playback_client
    upstream_response(monkeypatch, 206, content_type)
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": "episode-1"}, headers={"Range": "bytes=0-4"})
    assert response.status_code == 206
    assert response.content == b"local"


def test_explicit_local_ticket_never_queries_media_server(monkeypatch: pytest.MonkeyPatch, playback_client) -> None:
    """
    文件管理和整理记录的单文件票据仅解析本地路径，即使存在同名媒体服务器条目。
    """
    client, chain, path = playback_client
    monkeypatch.setattr(mediaserver, "_resolve_file_stream_ticket", lambda *_args: path)
    monkeypatch.setattr(mediaserver, "_file_stream_ticket_media_type", lambda *_args: "video")
    response = client.get("/api/v1/mediaserver/stream", params={"itemid": "file.synthetic-ticket"}, headers={"Range": "bytes=0-4"})
    assert response.status_code == 206
    assert response.content == b"local"
    chain.find_item.assert_not_called()
    chain.get_stream_url.assert_not_called()


def test_music_metadata_mapping_can_stream_without_local_file(playback_client) -> None:
    """
    音乐元数据映射为服务器单曲后，无需 MoviePilot 挂载媒体服务器的磁盘路径。
    """
    client, chain, _ = playback_client
    chain.media_exists.return_value = SimpleNamespace(server="Navidrome", itemid="track-1")
    chain.iteminfo.return_value = MediaServerItem(item_id="track-1", item_type="音乐", title="单曲")
    response = client.post("/api/v1/mediaserver/stream-info/music", json={
        "media_source": "musicbrainz", "media_id": "recording-1", "title": "单曲", "artists": ["歌手"],
    })
    assert response.status_code == 200
    manifest = response.json()["data"]
    assert manifest["server"] == "Navidrome"
    assert manifest["media_type"] == "audio"
    assert manifest["lyrics_url"] is None
    assert manifest["subtitles"] == []
    chain.get_stream_url.assert_called_once_with("Navidrome", "track-1", "音乐")


@pytest.mark.parametrize("client_class,prefix", [(Emby, "/emby"), (Jellyfin, "")])
@pytest.mark.parametrize("item_type,route", [("Episode", "Videos"), ("Audio", "Audio"), ("音乐", "Audio")])
def test_emby_family_uses_actual_source_id_for_static_stream(
    monkeypatch: pytest.MonkeyPatch, client_class, prefix: str, item_type: str, route: str
) -> None:
    """
    Emby 与 Jellyfin 原始流使用实际媒体源 ID 和静态流参数，不构造网页播放地址。
    """
    service = client_class.__new__(client_class)
    service._host = "http://media.test/"
    service._apikey = "synthetic-key"
    service.user = "test-user"
    response = Mock(status_code=200)
    response.json.return_value = {"MediaSources": [{"Id": "actual-source-9"}]}
    request = Mock(get_res=Mock(return_value=response))
    monkeypatch.setattr(f"{client_class.__module__}.RequestUtils", Mock(return_value=request))
    url = service.get_stream_url("item-1", item_type)
    assert urlsplit(url).path == f"{prefix}/{route}/item-1/stream"
    query = parse_qs(urlsplit(url).query)
    assert query["static"] == ["true"]
    assert query["MediaSourceId"] == ["actual-source-9"]
    assert len(query["PlaySessionId"][0]) == 32
    assert query["api_key"] == ["synthetic-key"]
    assert request.get_res.call_args.args[0].endswith("/Items/item-1/PlaybackInfo")


def test_navidrome_module_accepts_unified_music_media_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Navidrome 使用统一中文音乐类型时仍返回 Subsonic 签名文件流。
    """
    module = NavidromeModule.__new__(NavidromeModule)
    service = Mock(get_play_url=Mock(return_value="https://music.test/rest/stream?id=track-1"))
    monkeypatch.setattr(module, "get_instance", Mock(return_value=service))

    assert module.mediaserver_stream_url("Navidrome", "track-1", "音乐") == (
        "https://music.test/rest/stream?id=track-1"
    )
    service.get_play_url.assert_called_once_with("track-1")


def test_plex_uses_original_part_url_instead_of_web_or_transcoding_page() -> None:
    """
    Plex 读取唯一媒体文件部分的原始地址，不使用跳转页或转码链路。
    """
    service = Plex.__new__(Plex)
    service._host = "http://media.test/"
    service._token = "synthetic"
    item = Mock(spec=Movie)
    item.iterParts.return_value = [SimpleNamespace(key="/library/parts/17/file.mkv")]
    service._plex = Mock()
    service._plex.fetchItem.return_value = item
    assert service.get_stream_url("/library/metadata/9") == (
        "http://media.test/library/parts/17/file.mkv?X-Plex-Token=synthetic"
    )
    service._plex.fetchItem.assert_called_once_with("/library/metadata/9")


def test_emby_strm_item_exposes_direct_strm_url_without_server_key(
    monkeypatch: pytest.MonkeyPatch, playback_client
) -> None:
    """
    验证 Emby 系 STRM 条目通过详情与 PlaybackInfo 提取客户端直链，且绝不泄露服务端 api_key。
    """
    from app.modules._base.embybrowse import EmbyBrowseConfig, emby_item_detail, emby_stream_url

    item_payload = {
        "Id": "strm-ep-1",
        "Name": "云盘直链第一集",
        "Type": "Episode",
        "Path": "/media/tv/Show/S01E01.strm",
        "MediaSources": [
            {
                "Id": "strm-src-1",
                "Container": "strm",
                "Protocol": "File",
                "Path": "/media/tv/Show/S01E01.strm",
                "MediaStreams": [],
            }
        ],
    }
    playback_payload = {
        "MediaSources": [
            {
                "Id": "strm-src-1",
                "Container": "mkv",
                "Protocol": "Http",
                "Path": "https://cdn.example.test/d/115/Show S01E01.mkv?sign=abc|User-Agent=Mozilla",
            }
        ]
    }

    def fake_get_res(url: str, _params: dict[str, object]) -> Mock:
        """
        按端点返回条目详情或播放信息，保持本例的 HTTP 交互完全离线。
        """
        resp = Mock(status_code=200)
        resp.json.return_value = playback_payload if url.endswith("/PlaybackInfo") else item_payload
        return resp

    cfg = EmbyBrowseConfig(
        host="http://emby.test/",
        api_key="secret-emby-key",
        user_id="u-1",
        server_type="emby",
        request_factory=lambda: Mock(get_res=Mock(side_effect=fake_get_res)),
    )
    detail = emby_item_detail(cfg, "strm-ep-1")
    assert detail is not None
    assert detail.media_sources[0].direct_url == "https://cdn.example.test/d/115/Show%20S01E01.mkv?sign=abc"
    assert emby_stream_url(cfg, "strm-ep-1", "Episode") == "https://cdn.example.test/d/115/Show%20S01E01.mkv?sign=abc"

    client, chain, _ = playback_client
    chain.find_item.return_value = (
        "Emby-客厅",
        MediaServerItem(item_id="strm-ep-1", item_type="Episode", title="云盘直链第一集", path="/media/tv/Show/S01E01.strm"),
    )
    chain.item_detail.return_value = detail
    chain.get_stream_url.return_value = None

    manifest_response = client.get(
        "/api/v1/mediaserver/stream-info", params={"itemid": "strm-ep-1", "server": "Emby-客厅"}
    )
    assert manifest_response.status_code == 200
    manifest = manifest_response.json()["data"]
    assert manifest["strm_url"] == "https://cdn.example.test/d/115/Show%20S01E01.mkv?sign=abc"
    assert "secret-emby-key" not in manifest_response.text
    assert "/media/tv/Show" not in manifest_response.text
