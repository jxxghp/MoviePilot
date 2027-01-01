"""
本地库集成回归。仅使用临时目录及内存用户配置，不连接外部媒体服务器。
"""

import base64
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urljoin

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.system import locallibrary as files
from app.adapters.web.security import access
from app.api.dependencies.auth import get_auth_service
from app.api.endpoints import mediaserver
from app.application import localrefresh, localwatch, service
from app.modules.localmedia import LocalMediaModule, library
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.schemas.token import TokenPayload


@pytest.fixture
def home(tmp_path, monkeypatch):
    """
    以两个授权成员、一名访客和两个版本的同一部电影驱动真实路由。

    :param tmp_path: 独立的测试目录
    :param monkeypatch: 替换进程配置、用户数据和外部探测器
    :return: 当前登录用户、模拟客户端和库目录
    """
    root = tmp_path.resolve() / "video"
    root.mkdir()
    directory = tmp_path / "media-libraries.json"
    directory.write_text(json.dumps([dict(id="family", root=str(root), users=[1, 2], name="家庭", convert=True)]))
    (root / "A.2023.1080p.mp4").write_bytes(b"123456")
    (root / "A.2023.2160p.mkv").write_bytes(b"abcdef")
    (root / "A.2023.2160p.zh.srt").write_bytes(b"hello")
    (root / "A.2023.2160p-poster.jpg").write_bytes(b"image")
    (root / "A.2023.1080p.nfo").write_text("<movie><genre>剧情</genre><plot>简介</plot></movie>")
    (root / "Show_S01E02.mkv").touch()
    (root / "Show.S02E01.mkv").touch()
    outside = tmp_path / "private.mp4"
    outside.write_bytes(b"private")
    (root / "external.mp4").symlink_to(outside)
    store = {}
    config = SimpleNamespace(get=lambda user, key: store.get((user, key)),
                             get_many=Mock(side_effect=lambda user, keys: {
                                 key: store[user, key] for key in keys if (user, key) in store
                             }),
                             upsert_many=lambda user, values: store.update({(user, k): v for k, v in values.items()}),
                             set=lambda user, key, value: store.update({(user, key): value}))
    # 这个路由夹具没有启动宿主。不能让同一分片内其他测试装配的扫描队列异步读取下一用例的目录。
    # 有后台队列时的手动刷新、定时任务和扫描中浏览由 test_local_service 独立验证。
    monkeypatch.setattr(localrefresh, "_queue", None)
    monkeypatch.setattr(localwatch, "get_configured_user_configuration", lambda: config)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "conversion_capabilities", lambda: frozenset(
        {"libx264", "scale", "format", "aac", "zscale", "tonemap"}))
    monkeypatch.setattr(files, "_probe", lambda *_: {
        "format": {"duration": "18.1", "bit_rate": "1800000"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                    {"codec_type": "audio", "codec_name": "dts", "tags": {"language": "zho"}}],
    })
    monkeypatch.setattr(files, "render", lambda _path, offset, mode, *_, **_options: f"{mode}@{offset}".encode())
    user = TokenPayload(sub=1, username="first")
    module = LocalMediaModule()
    modules = [module]

    def providers(method: str) -> list:
        """
        只选择当前测试注册且实现该能力的模块。

        :param method: 本次请求的模块方法
        :return: 供真实分发器排序的候选模块
        """
        return [candidate for candidate in modules if hasattr(candidate, method)]

    monkeypatch.setattr(service, "_module_loader", lambda _: modules)
    monkeypatch.setattr(service, "_config_loader", lambda *_: [])
    chain = object.__new__(mediaserver.MediaServerChain)
    chain._module_dispatcher = ModuleInvocationDispatcher(
        module_catalog=SimpleNamespace(get_running_modules=providers),
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: {}),
        plugin_error_handler=Mock(), system_error_handler=Mock(), rate_limit_handler=Mock(),
    )
    chain.eventmanager = Mock()
    chain.media_server_repository = SimpleNamespace(local_page=lambda _: None, get_browse_initials=lambda *_: {})
    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr("app.api.dependencies.locallibrary.MediaServerChain", lambda: chain)
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    for dependency in (mediaserver.require_library_image, mediaserver.require_library_stream, mediaserver.require_library):
        app.dependency_overrides[dependency] = lambda: user
    app.dependency_overrides[access.verify_token] = lambda: user
    app.dependency_overrides[mediaserver.get_optional_mediaserver_favorite_service] = lambda: None
    with TestClient(app, base_url="http://testserver/api/v1/mediaserver/") as client:
        yield SimpleNamespace(user=user, root=root, client=client, config=directory, history=config, records=store,
                              chain=chain, modules=modules)
    library._index.cache_clear()
    files.scan.cache_clear()
    files._nfo.cache_clear()


def test_latest_shows_local_year_and_overview(home):
    """
    最近入库应保留电影和整剧各自的年份与简介，缺少元数据时不借用其他条目的内容。

    :param home: 具有本地媒体库访问权的成员及临时媒体目录
    """
    member = SimpleNamespace(is_active=True, is_superuser=False, permissions={"library": True})
    home.client.app.dependency_overrides[get_auth_service] = lambda: SimpleNamespace(get_user_by_id=lambda _: member)
    (home.root / "tvshow.nfo").write_text(
        "<tvshow><title>剧集</title><premiered>2021-03-02</premiered><plot>整剧简介</plot></tvshow>"
    )
    (home.root / "Show.S02E01.nfo").write_text("<episodedetails><plot>单集简介</plot></episodedetails>")
    (home.root / "Bare.mp4").touch()

    response = home.client.get("latest", params={"server": library.SERVER})
    assert response.status_code == 200
    rows = {row["title"]: row for row in response.json()["data"]}
    assert (rows["A"]["year"], rows["A"]["overview"]) == ("2023", "简介")
    assert (rows["剧集"]["year"], rows["剧集"]["overview"]) == ("2021", "整剧简介")
    assert rows["剧集"]["unplayed_count"] == 2
    assert rows["Bare"]["year"] is None and rows["Bare"].get("overview") is None


def test_browse_versions_range_and_revoke(home):
    """
    火线撤权、分季、同片选版、断点读取、字幕和预览应共享同一个授权边界。

    :param home: 临时库环境
    """
    client = home.client
    server = {"server": library.SERVER}
    page = client.get("browse", params=server).json()["data"]
    assert page["total_count"] == 2
    movie = next(item for item in page["items"] if item["item_type"] == "Movie")
    series = next(item for item in page["items"] if item["item_type"] == "Series")
    assert series["child_count"] == series["unplayed_count"] == 2
    assert client.get("browse", params={**server, "parent_id": series["item_id"]}).json()["data"]["total_count"] == 2
    assert client.get("filters", params=server).json()["data"]["genres"] == ["剧情"]
    query = dict(itemid=movie["item_id"], **server)
    detail = client.get("detail", params=query).json()["data"]
    assert detail["overview"] == "简介"
    assert [s["container"] for s in detail["media_sources"]] == ["mp4", "mkv"] + ["hls"] * 6
    for source in detail["media_sources"][:2]:
        assert source["compatible_source_id"] == source["id"] + "_auto"
    assert client.get("http://testserver" + movie["poster"]).content == b"image"
    query["media_source_id"] = detail["media_sources"][1]["id"]
    info = client.get("stream-info", params=query).json()["data"]
    url = info["content_url"]
    assert str(home.root) not in json.dumps(info)
    assert client.head(url).headers["Content-Length"] == "6"
    response = client.get(url, headers={"Range": "bytes=1-3"})
    assert response.status_code == 206 and response.content == b"bcd"
    assert client.get(info["subtitles"][0]["url"]).content == b"hello"
    assert info["chapters"][0]["preview_only"] is True
    assert client.get(info["chapters"][0]["image_url"]).content == b"preview@0.0"
    assert client.get("stream", params={**query, "media_source_id": "../invalid"}).status_code == 404
    home.user.sub = 3
    assert client.get(url).status_code == 404
    assert client.get(info["subtitles"][0]["url"]).status_code == 404
    home.user.sub = 1
    home.config.write_text("[]")
    assert client.get(url).status_code == 404


def test_progress_separates_family_and_rejects_stale_events(home):
    """
    成员间进度彼此隔离。换设备、已看、停止后拒绝旧序号。

    :param home: 临时库环境
    """
    client = home.client
    item = library.LocalLibrary(home.user).home(1, item_type="Movie")[0]
    query = {"server": library.SERVER, "itemid": item.item_id}
    info = client.get("stream-info", params=query).json()["data"]
    event = dict(item_id=item.item_id, server=library.SERVER, position_ms=5000, duration_ms=18100, seq=8,
                 media_source_id=info["media_source_id"], play_session_id=info["play_session_id"])
    assert client.post("progress", json=event).json()["data"]["reported"]
    assert not client.post("progress", json=event).json()["data"]["reported"]
    home.user.sub, home.user.username = 2, "second"
    assert not library.LocalLibrary(home.user).home(1, resume=True)
    assert not client.post("progress", json=event).json()["data"]["reported"]
    home.user.sub, home.user.username = 1, "first"
    assert library.LocalLibrary(home.user).home(1, resume=True)[0].item_id == item.item_id
    new = client.get("stream-info", params=query).json()["data"]
    assert new["resume_position_ms"] == 5000
    event.update(seq=9, position_ms=18000, state="stopped")
    assert not client.post("progress", json=event).json()["data"]["reported"]
    event.update(play_session_id=new["play_session_id"], duration_ms=None)
    started = dict(event, seq=7, position_ms=0, state="started")
    assert client.post("progress", json=started).json()["data"]["reported"]
    assert not client.post("progress", json=dict(event, seq=6)).json()["data"]["reported"]
    assert client.post("progress", json=event).json()["data"]["reported"]
    event.update(seq=10, position_ms=2000)
    assert not client.post("progress", json=event).json()["data"]["reported"]
    assert library.LocalLibrary(home.user).require(item.item_id).played


@pytest.mark.parametrize(("state", "credits", "boundary"), [
    ("playing", 85_000, 85_000),
    ("paused", 96_000, 96_000),
    ("stopped", 0, 90_000),
])
def test_video_completion_updates_episode_counts_and_resume(
    home: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, state: str, credits: int, boundary: int,
) -> None:
    """
    在片尾起点前后经真实接口核对续播、分季、整剧与首页卡片。彩蛋和退出回调不能重新建立断点。

    :param home: 两季各有一集的成员媒体库
    :param monkeypatch: 隔离当前版本的探测结果
    :param state: 首次抵达片尾的上报类型
    :param credits: 内封片尾章节的毫秒起点，零表示没有有效标记
    :param boundary: 本次预计标记已看的毫秒位置
    """
    chapters = [{"start_time": "1", "tags": {"title": "Credits"}},
                {"start_time": "80", "tags": {"title": "片尾结束"}}]
    if credits:
        chapters.append({"start_time": str(credits / 1000), "tags": {"title": " End Credits "}})
    monkeypatch.setattr(files, "_probe", lambda *_: {"format": {"duration": "100"}, "chapters": chapters})
    episode = next(row for row in library.LocalLibrary(home.user).items.values() if row.item_type == "Episode")
    client = home.client
    server = {"server": library.SERVER}
    query = dict(server, itemid=episode.item_id)
    stream = client.get("stream-info", params=query).json()["data"]
    assert stream["completion_position_ms"] == boundary
    event = dict(server, item_id=episode.item_id, media_source_id=stream["media_source_id"],
                 play_session_id=stream["play_session_id"])
    before = dict(event, seq=1, position_ms=boundary - 1, state="playing")
    assert client.post("progress", json=before).json()["data"]["reported"]
    assert [row["item_id"] for row in client.get("playing", params=server).json()["data"]] == [episode.item_id]
    assert client.get("detail", params=dict(server, itemid=episode.series_id)).json()["data"]["unplayed_count"] == 2

    reached = dict(event, seq=2, position_ms=boundary, state=state)
    assert client.post("progress", json=reached).json()["data"]["reported"]
    assert client.get("playing", params=server).json()["data"] == []
    assert client.get("detail", params=query).json()["data"]["played"]
    for key, remaining in ((episode.season_id, 0), (episode.series_id, 1)):
        parent = client.get("detail", params=dict(server, itemid=key)).json()["data"]
        assert (parent["unplayed_count"], parent["played"]) == (remaining, remaining == 0)
    latest = mediaserver.latest(library.SERVER, userinfo=home.user, favorite_service=None)
    assert next(row for row in latest if row.item_id == episode.series_id).unplayed_count == 1
    page = client.get("browse", params=server).json()["data"]
    assert next(row for row in page["items"] if row["item_id"] == episode.series_id)["unplayed_count"] == 1
    assert not client.post("progress", json=before).json()["data"]["reported"]
    if state != "stopped":
        for seq, action, position in ((3, "playing", 98_000), (4, "paused", 20_000), (5, "stopped", 0)):
            report = dict(event, seq=seq, state=action, position_ms=position)
            assert client.post("progress", json=report).json()["data"]["reported"]
    assert client.get("playing", params=server).json()["data"] == []
    assert client.get("stream-info", params=query).json()["data"]["resume_position_ms"] == 0
    assert client.get("detail", params=query).json()["data"]["played"]
    home.user.sub, home.user.username = 2, "second"
    assert client.get("detail", params=dict(server, itemid=episode.series_id)).json()["data"]["unplayed_count"] == 2


def test_completion_follows_selected_version_and_new_playback(home: SimpleNamespace,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """
    不同剪辑不共用片尾。新会话可从头重看，时长未知时等播放器补报后再判断。

    :param home: 含两个视频版本的成员媒体库
    :param monkeypatch: 单独指定各版时长和章节
    """
    view = library.LocalLibrary(home.user)
    movie = view.home(1, item_type="Movie")[0]
    original, other, *_ = view.detail(movie.item_id).media_sources
    original.duration_ms = 100_000
    original.chapters = [library.media.MediaServerChapter(start_ms=80_000, title="片尾曲")]
    other.duration_ms = None
    monkeypatch.setattr(files, "source", lambda _path, key: original if key == original.id else other)
    query = dict(itemid=movie.item_id, server=library.SERVER)
    stream = home.client.get("stream-info", params=dict(query, media_source_id=original.id + "_720")).json()["data"]
    assert stream["completion_position_ms"] == 80_000
    event = dict(server=library.SERVER, item_id=movie.item_id, position_ms=80_000, seq=1,
                 play_session_id=stream["play_session_id"])
    assert home.client.post("progress", json=event).json()["data"]["reported"]
    assert view.history.read(movie.item_id)["played"]
    stream = home.client.get("stream-info", params=dict(query, media_source_id=other.id)).json()["data"]
    assert "completion_position_ms" not in stream and not stream["resume_position_ms"]
    event.update(play_session_id=stream["play_session_id"], position_ms=95_000)
    assert home.client.post("progress", json=event).json()["data"]["reported"]
    assert library.LocalLibrary(home.user).home(1, resume=True)[0].item_id == movie.item_id
    event.update(seq=2, duration_ms=100_000)
    assert home.client.post("progress", json=event).json()["data"]["reported"]
    assert not localwatch.watch_order(view.history.read(movie.item_id))[1]
    assert not library.LocalLibrary(home.user).home(1, resume=True)


def test_compatibility_stream_is_private_and_time_bounded(home):
    """
    转换播放列表不回显查询凭据，每个片段重新检查当前成员。

    :param home: 临时库环境
    """
    view = library.LocalLibrary(home.user)
    item = view.home(1, item_type="Movie")[0]
    source = view.detail(item.item_id).media_sources[-1]
    query = dict(server=library.SERVER, itemid=item.item_id, media_source_id=source.id)
    client = home.client
    info = client.get("stream-info", params=query).json()["data"]
    assert info["file_name"].endswith(".m3u8")
    url = info["content_url"]
    manifest = client.get(url + "&ignored=private").text
    assert "private" not in manifest and "#EXT-X-ENDLIST" in manifest
    segments = [urljoin(url, line) for line in manifest.splitlines() if line.startswith("stream?")]
    assert len(segments) == 4
    assert client.get(segments[2]).content == b"720@12"
    assert client.get(url + "&segment=4.ts").status_code == 404
    home.config.write_text("invalid")
    assert client.get(segments[1]).status_code == 404


def test_local_user_visibility_and_season_watch_state(home, monkeypatch):
    """
    完整调用客户端发现和已看标记路由，确保父项统计按成员和分集更新。

    :param home: 测试成员和目录
    :param monkeypatch: 隔离宿主媒体服务器配置
    """
    monkeypatch.setattr(service, "_config_loader", lambda *_: [])
    assert home.client.get("clients").json()["data"] == [{"type": "local", "name": library.SERVER}]
    view = library.LocalLibrary(home.user)
    series = view.home(1, item_type="Series")[0]
    body = dict(server=library.SERVER, item_id=series.item_id, played=True)
    assert home.client.post("played", json=body).json()["success"]
    assert library.LocalLibrary(home.user).require(series.item_id).unplayed_count == 0
    season = next(item for item in view.items.values() if item.item_type == "Season")
    assert home.client.post("played", json=dict(body, item_id=season.item_id, played=False)).json()["success"]
    assert library.LocalLibrary(home.user).require(series.item_id).unplayed_count == 1
    for target, total in ((series, 2), (season, 1)):
        detail = home.client.get("detail", params=dict(server=library.SERVER, itemid=target.item_id)).json()["data"]
        assert (detail["episode_count"], detail["unplayed_count"], detail["played"]) == (total, 1, False)
    home.user.sub = 3
    assert home.client.get("clients").json()["data"] == []


def test_adaptive_manifest_and_burn_access(home, monkeypatch):
    """
    两个自适应子清单的时间轴一致，凭据不外泄。切换版本或移除字幕必须重新校验。

    :param home: 成员和多版本电影
    :param monkeypatch: 模拟可用烧录滤镜
    """
    monkeypatch.setattr(files, "conversion_capabilities", lambda: {"libx264", "scale", "format", "aac", "ass", "setpts"})
    view = library.LocalLibrary(home.user)
    movie = view.home(1, item_type="Movie")[0]
    sources = view.detail(movie.item_id).media_sources
    adaptive = next(src for src in sources if src.id.endswith("_auto"))
    burn = next(src for src in sources if "_burn" in src.id)
    client = home.client
    query = dict(server=library.SERVER, itemid=movie.item_id, media_source_id=adaptive.id)
    url = client.get("stream-info", params=query).json()["data"]["content_url"]
    master = client.get(url + "&ignored=secret")
    assert master.status_code == 200 and "secret" not in master.text
    assert "no-store" in master.headers["Cache-Control"]
    assert client.head(url).headers["content-length"] == str(len(master.content))
    assert client.get(url + "&segment=0.ts").status_code == 404
    assert client.get(url + "&quality=4k.m3u8").status_code == 404
    variants = [urljoin(url, line) for line in master.text.splitlines() if line.startswith("stream?")]
    assert len(variants) == 2
    for quality, child in zip(("720", "480"), variants):
        assert child.endswith(f"quality={quality}.m3u8")
        body = client.get(child).text
        fragments = [urljoin(child, line) for line in body.splitlines() if line.startswith("stream?")]
        assert len(fragments) == 4
        assert client.get(fragments[1]).text == quality + "@6"
        assert client.head(fragments[1]).status_code == 200
    query["media_source_id"] = burn.id
    burned = client.get("stream-info", params=query).json()["data"]
    assert not burned["subtitles"]
    assert client.get(burned["content_url"] + "&quality=480.m3u8").status_code == 404
    assert client.get(burned["content_url"] + "&segment=0.ts").status_code == 200
    (home.root / "A.2023.2160p.zh.srt").unlink()
    assert client.get(burned["content_url"]).status_code == 404
    home.user.sub = 3
    assert client.get(variants[0]).status_code == 404


def test_real_chapter_named_like_preview(home, monkeypatch):
    """
    同名内嵌章节仍然允许跳转，预览接口仍能读取它的缩略图。

    :param home: 临时库环境
    :param monkeypatch: 替换探测结果
    """
    probe = files._probe

    def with_chapter(*args):
        """
        模拟与分钟采样点同名的内嵌章节。

        :param args: 原始探测参数
        :return: 带有内嵌章节的媒体信息
        """
        return {**probe(*args), "chapters": [{"start_time": "0", "tags": {"title": "预览 0 分钟"}}]}

    monkeypatch.setattr(files, "_probe", with_chapter)
    page = home.client.get("browse", params={"server": library.SERVER}).json()["data"]
    movie = next(item for item in page["items"] if item["item_type"] == "Movie")
    info = home.client.get("stream-info", params={"server": library.SERVER, "itemid": movie["item_id"]}).json()["data"]
    chapter, = info["chapters"]
    assert chapter["title"] == "预览 0 分钟"
    assert chapter["preview_only"] is False
    assert home.client.get(chapter["image_url"]).content == b"preview@0.0"


def test_member_rating_filters_versions_and_rechecks_stream(home):
    """
    白名单按版本生效。撤销分级后，以前签发的流和缩略图也必须不可读。

    :param home: 临时库环境
    """
    config = json.loads(home.config.read_text())
    config[0]["allowed_ratings"] = {"2": [" G ", "pg"]}
    home.config.write_text(json.dumps(config))
    nfo = home.root / "A.2023.1080p.nfo"
    nfo.write_text("<movie><mpaa>PG</mpaa></movie>")
    (home.root / "A.2023.2160p.nfo").write_text("<movie><mpaa>R</mpaa><plot>restricted</plot></movie>")
    (home.root / "movie.nfo").write_text("<movie><mpaa>G</mpaa></movie>")
    server = {"server": library.SERVER}
    first_page = home.client.get("browse", params=server).json()["data"]
    movie = next(item for item in first_page["items"] if item["item_type"] == "Movie")
    query = dict(itemid=movie["item_id"], **server)
    versions = home.client.get("detail", params=query).json()["data"]["media_sources"]
    assert len(versions) == 8
    blocked = home.client.get("stream-info", params=dict(query, media_source_id=versions[1]["id"])).json()["data"]
    home.user.sub = 2
    page = home.client.get("browse", params=server).json()["data"]
    assert page["total_count"] == 1
    assert page["items"][0]["item_id"] == movie["item_id"]
    detail = home.client.get("detail", params=query).json()["data"]
    assert "restricted" not in str(detail)
    assert all(source["id"].startswith(versions[0]["id"]) for source in detail["media_sources"])
    assert home.client.get(blocked["content_url"]).status_code == 404
    assert home.client.get(blocked["subtitles"][0]["url"]).status_code == 404
    assert home.client.get(blocked["chapters"][0]["image_url"]).status_code == 404
    allowed = home.client.get("stream-info", params=query).json()["data"]
    assert home.client.get(allowed["content_url"]).content == b"123456"
    nfo.write_text("<movie><mpaa>R</mpaa></movie>")
    assert home.client.get(allowed["content_url"], headers={"Range": "bytes=0-1"}).status_code == 404
    assert home.client.get(allowed["chapters"][0]["image_url"]).status_code == 404
    assert home.client.get("browse", params=server).json()["data"]["total_count"] == 0
    home.user.sub = 1
    assert home.client.get(blocked["content_url"]).content == b"abcdef"


def test_restricted_member_episode_counts_and_missing_ratings(home):
    """
    未明确授权的单集不进入季集计数。多重分级、错误 NFO 和空白名单均不放行。

    :param home: 临时库环境
    """
    config = json.loads(home.config.read_text())
    config[0]["allowed_ratings"] = {"1": ["TV-Y"], "2": []}
    home.config.write_text(json.dumps(config))
    nfo = home.root / "Show_S01E02.nfo"
    nfo.write_text("<episodedetails><mpaa>TV-Y</mpaa></episodedetails>")
    (home.root / "Show.S02E01.nfo").write_text("<episodedetails><mpaa>TV-Y</mpaa><mpaa>R</mpaa></episodedetails>")
    series, = home.client.get("browse", params={"server": library.SERVER}).json()["data"]["items"]
    assert series["item_type"] == "Series"
    assert series["child_count"] == 1
    home.user.sub = 2
    assert not library.LocalLibrary(home.user).items
    home.user.sub = 1
    nfo.write_text("<episodedetails><mpaa>TV-Y")
    assert not library.LocalLibrary(home.user).items
    home.user.super_user = True
    assert library.LocalLibrary(home.user).items


def test_merge_movie_versions_enforces_source_grants(home):
    """
    组内同一部电影支持跨库选版。每个版本保留原目录的授权、转码权限及资源归属。

    :param home: 两名成员共用的第一目录
    """
    client = home.client
    second = home.root.parent / "second"
    second.mkdir()
    (home.root / "A.2023.1080p.nfo").write_text("<movie><tmdbid>321</tmdbid><title>电影</title></movie>")
    (second / "B.1080p.mkv").write_bytes(b"second")
    (second / "B.1080p.nfo").write_text('<movie><uniqueid type="tmdb">321</uniqueid><title>Movie</title></movie>')
    (second / "B.1080p.zh.srt").write_bytes(b"subB")
    folders = json.loads(home.config.read_text())
    folders.append(dict(id="second", name="备用", root=str(second), users=[1], convert=False))
    home.config.write_text(json.dumps(folders))
    separate = library.LocalLibrary(home.user)
    rows = separate.browse(offset=0, limit=10, item_type="Movie").items
    assert len(rows) == 3
    first = next(item for item in rows if item.title == "电影")
    other = next(item for item in rows if item.title == "Movie")
    previous = client.get("stream-info", params={"server": library.SERVER, "itemid": first.item_id}).json()["data"]
    event = dict(server=library.SERVER, item_id=first.item_id, position_ms=7100, duration_ms=18100,
                 media_source_id=previous["media_source_id"], play_session_id=previous["play_session_id"], seq=2)
    assert client.post("progress", json=event).json()["data"]["reported"]
    for folder in folders:
        folder["merge_group"] = "home"
    home.config.write_text(json.dumps(folders))
    merged = library.LocalLibrary(home.user)
    page = merged.browse(offset=0, limit=1, item_type="Movie")
    assert page.total_count == 2 and page.next_start_index == 1
    movie = merged.require(first.item_id)
    assert merged.require(other.item_id) is movie
    assert movie.resume_position_ms == 7100
    assert merged.browse(offset=0, limit=2, library_id="second").items[0].item_id == movie.item_id
    assert merged.libraries()[1].item_count == 1
    assert not client.post("progress", json=dict(event, seq=3)).json()["data"]["reported"]
    detail = merged.detail(movie.item_id)
    assert len(detail.media_sources) == 5
    assert detail.media_sources[1].name == "备用 · B.1080p"
    second_id = detail.media_sources[1].id
    assert sum(source.id.startswith(second_id) for source in detail.media_sources) == 1
    query = dict(server=library.SERVER, itemid=movie.item_id, media_source_id=second_id)
    assert client.get("stream", params=dict(query, media_source_id=f"{second_id}_720")).status_code == 404
    info = client.get("stream-info", params=query).json()["data"]
    assert info["resume_position_ms"] == 7100
    assert client.get(info["content_url"]).content == b"second"
    assert client.get(info["subtitles"][0]["url"]).content == b"subB"
    assert client.get(info["chapters"][0]["image_url"]).content == b"preview@0.0"
    event.update(item_id=movie.item_id, media_source_id=second_id, play_session_id=info["play_session_id"], seq=5,
                 position_ms=2200)
    assert client.post("progress", json=event).json()["data"]["reported"]
    assert not client.post("progress", json=dict(event, seq=None, position_ms=7600)).json()["data"]["reported"]
    assert library.LocalLibrary(home.user).home(1, resume=True)[0].item_id == movie.item_id
    home.config.write_text(json.dumps(folders[:1]))
    assert library.LocalLibrary(home.user).require(movie.item_id).resume_position_ms == 2200
    assert client.get(info["content_url"]).status_code == 404
    assert client.get(info["subtitles"][0]["url"]).status_code == 404
    assert client.get(info["chapters"][0]["image_url"]).status_code == 404
    assert not client.post("progress", json=dict(event, seq=6)).json()["data"]["reported"]
    assert client.get("detail", params={"server": library.SERVER, "itemid": other.item_id}).status_code == 404
    home.user.sub, home.user.username = 2, "second"
    assert library.LocalLibrary(home.user).require(movie.item_id).resume_position_ms == 0


def test_merge_series_by_show_identity_and_episode_coordinates(home):
    """
    各库翻译不同的同一部剧按整剧 TMDB 合并，季集去重并按实际授权计数。

    :param home: 临时库环境
    """
    extra = home.root.parent / "series"
    extra.mkdir()
    (extra / "Other.S01E02.mp4").touch()
    (extra / "Other.S03E01.mp4").touch()
    (extra / "Other.S04E01.mp4").touch()
    (extra / "Other.S04E01.nfo").write_text("<episodedetails><showtmdbid>444</showtmdbid></episodedetails>")
    for root in (home.root, extra):
        (root / "tvshow.nfo").write_text("<tvshow><tmdbid>777</tmdbid></tvshow>")
    folders = json.loads(home.config.read_text())
    folders[0]["merge_group"] = "family"
    folders.append(dict(id="bonus", name="其它", root=str(extra), merge_group="family", users=[1]))
    home.config.write_text(json.dumps(folders))
    merged = library.LocalLibrary(home.user)
    shows = merged.browse(offset=0, limit=10, item_type="Series").items
    assert len(shows) == 2
    show = next(item for item in shows if item.title == "Show")
    assert show.season_count == show.child_count == show.episode_count == 3
    assert show.unplayed_count == 3
    first = next(item for item in merged.items.values() if item.item_type == "Episode" and item.season_number == 1)
    assert len(merged.paths[first.item_id]) == 2
    assert len(merged.browse(offset=0, limit=10, library_id="bonus", parent_id=show.item_id).items) == 2
    merged.mark_played(show.item_id, True)
    assert library.LocalLibrary(home.user).require(show.item_id).unplayed_count == 0
    home.user.sub, home.user.username = 2, "second"
    limited = library.LocalLibrary(home.user)
    assert limited.require(show.item_id).unplayed_count == 2
    assert len(limited.paths[first.item_id]) == 1


def test_restricted_strm_cannot_delegate_to_unrated_file(home, monkeypatch):
    """
    限制成员只能读取同样获准的本地指针目标，不能借已分级的 STRM 读取另一个版本。

    :param home: 临时库环境
    :param monkeypatch: 监视全库清单调用
    """
    config = json.loads(home.config.read_text())
    config[0]["allowed_ratings"] = {"1": ["G"]}
    home.config.write_text(json.dumps(config))
    (home.root / "Pointer.strm").write_text("A.2023.2160p.mkv")
    (home.root / "Pointer.nfo").write_text("<movie><mpaa>G</mpaa></movie>")
    item, = library.LocalLibrary(home.user).items.values()
    inventory = Mock(wraps=files.inventory)
    monkeypatch.setattr(files, "inventory", inventory)
    query = {"server": library.SERVER, "itemid": item.item_id}
    assert home.client.get("stream", params=query).status_code == 404
    (home.root / "A.2023.2160p.nfo").write_text("<movie><mpaa>G</mpaa></movie>")
    assert home.client.get("stream", params=query).content == b"abcdef"
    (home.root / "A.2023.2160p.mkv").unlink()
    assert home.client.get("stream", params=query).status_code == 404
    inventory.assert_not_called()


def test_managed_library_lifecycle(home, tmp_path, monkeypatch):
    """
    管理员按版本保存与移除，过期写入、嵌套目录和无效授权均不能改变已有文件。
    """
    client = home.client
    client.app.dependency_overrides[mediaserver._local_members] = lambda: {1: "甲", 2: "乙"}
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: config)
    initial = client.get("local-libraries").json()["data"]
    assert initial["folders"] == [] and initial["enabled"] is False
    command = dict(action="save", revision=initial["revision"], name="电影", root=str(home.root),
                   users=[1], allowed_ratings={"1": ["PG", "G"]}, convert=True, merge_group="family")
    saved = client.post("local-libraries", json=command).json()["data"]
    assert not saved["enabled"] and not files.settings_present()
    assert not client.get("library", params={"server": library.SERVER}).json()["data"]
    saved = client.post("local-libraries", json=dict(action="set_enabled", revision=saved["revision"], enabled=True)).json()["data"]
    assert saved["enabled"] and files.settings_present()
    assert saved["scan"]["state"] == "idle"
    folder = saved["folders"][0]
    assert folder["allowed_ratings"] == {"1": ["G", "PG"]}
    assert client.post("local-libraries", json=command).status_code == 409
    command.update(revision=saved["revision"], name="第二个")
    child = home.root / "nested"
    child.mkdir()
    for root in (child, config, tmp_path, tmp_path / "missing", Path("/")):
        assert client.post("local-libraries", json=dict(command, root=str(root))).status_code == 422
    command.update(id=folder["id"])
    assert client.post("local-libraries", json=dict(command, users=[3])).status_code == 422
    updated = client.post("local-libraries", json=dict(command, allowed_ratings={})).json()["data"]
    assert updated["folders"][0]["id"] == folder["id"]
    assert client.get("library", params={"server": library.SERVER}).json()["data"][0]["name"] == "第二个"
    home.user.sub = 2
    assert not client.get("library", params={"server": library.SERVER}).json()["data"]
    remove = dict(revision=updated["revision"], id=folder["id"], action="remove")
    assert client.post("local-libraries", json=remove).json()["data"]["folders"] == []
    assert not files.settings_present()
    assert (home.root / "A.2023.1080p.mp4").read_bytes() == b"123456"


def test_reject_corrupt_settings_and_disallow_members(home, monkeypatch):
    """
    非管理员无法读取配置，文件损坏或写入失败时保留原文。
    """
    client = home.client
    roles = SimpleNamespace(is_superuser=False, is_active=True)
    from app.api.dependencies.auth import get_current_active_user_async

    client.app.dependency_overrides[get_current_active_user_async] = lambda: roles
    client.app.dependency_overrides[mediaserver.get_user_service] = lambda: None
    assert client.get("local-libraries").status_code == 403
    client.app.dependency_overrides[mediaserver._local_members] = lambda: {}
    saved = home.config.read_bytes()
    revision = client.get("local-libraries").json()["data"]["revision"]
    monkeypatch.setattr(files.os, "replace", lambda *_: pytest.fail("不允许覆盖损坏的配置"))
    home.config.write_bytes(b"{")
    assert client.post("local-libraries", json=dict(action="remove", revision=revision, id="family")).status_code == 422
    assert home.config.read_bytes() == b"{"
    home.config.write_bytes(saved)


def test_local_index_favorites_and_refresh(home):
    """
    首字母位置与实际分页一致，撤权后的收藏不会返回旧标题，手动刷新立即识别新增文件。
    """
    client = home.client
    query = {"server": library.SERVER, "sort_order": "desc"}
    page = client.get("browse", params=dict(query, sort_by="name")).json()["data"]
    entries = client.get("browse/index", params=query).json()["data"]["entries"]
    assert {entry["letter"] for entry in entries} == {"A", "S"}
    for entry in entries:
        assert page["items"][entry["offset"]]["item_id"] == entry["item_id"]
    item = page["items"][0]
    assert item["title"]
    record = SimpleNamespace(server=library.SERVER, item_id=item["item_id"], title="旧标题")
    stale = SimpleNamespace(server=library.SERVER, item_id="removed")
    client.app.dependency_overrides[mediaserver.get_mediaserver_favorite_service] = lambda: SimpleNamespace(
        list_favorites=lambda *_args, **_kwargs: [stale, record])
    cards = client.get("favorites", params=dict(server=library.SERVER, count=1)).json()["data"]
    assert cards[0]["title"] == item["title"] and cards[0]["favorite"]
    (home.root / "B.mp4").touch()
    client.app.dependency_overrides[mediaserver._local_members] = lambda: {}
    revision = client.get("local-libraries").json()["data"]["revision"]
    assert client.post("local-libraries", json=dict(action="refresh", revision=revision)).status_code == 200
    assert client.get("browse", params=query).json()["data"]["total_count"] == 3
    home.user.sub = 3
    assert not client.get("favorites").json()["data"]
    assert not client.get("browse/index", params=query).json()["data"]["entries"]


def test_local_metadata_artwork_sorting_and_episodes(home: SimpleNamespace) -> None:
    """
    本地库支持多类型、评分、背景图、单集缩略图、按评分/上映日排序及统一搜索的剧集查询。
    """
    client = home.client
    season = home.root / "Show (2024)" / "Season 1"
    season.mkdir(parents=True)
    (home.root / "Show (2024)" / "tvshow.nfo").write_text(
        "<tvshow><title>测试剧</title><year> 2024 </year><rating>8.8</rating>"
        "<genre>剧情</genre><genre>悬疑</genre><premiered>2024-05-01</premiered></tvshow>"
    )
    (home.root / "Show (2024)" / "fanart.jpg").write_bytes(b"backdrop-bytes")
    (home.root / "Show (2024)" / "poster.jpg").write_bytes(b"poster-bytes")
    (season / "Show.S01E01.mkv").touch()
    (season / "Show.S01E01.nfo").write_text(
        "<episodedetails><title>第一集</title><runtime>45</runtime></episodedetails>"
    )
    (season / "Show.S01E01-thumb.jpg").write_bytes(b"thumb-bytes")
    (home.root / "Low.2022.mp4").touch()
    (home.root / "Low.2022.nfo").write_text(
        "<movie><title>旧片</title><year>2022</year><rating>6.1</rating><premiered>2022-01-01</premiered></movie>"
    )
    files.scan.cache_clear()
    files._nfo.cache_clear()
    library._index.cache_clear()

    query = dict(server=library.SERVER)
    page = client.get("browse", params={**query, "sort_by": "rating", "sort_order": "desc"}).json()["data"]
    assert [row["title"] for row in page["items"][:2]] == ["测试剧", "旧片"]
    series = page["items"][0]
    assert series["rating"] == 8.8
    assert series["backdrop"] and "index=-2" in series["backdrop"]
    series_detail = client.get("detail", params={**query, "itemid": series["item_id"]}).json()["data"]
    assert series_detail["genres"] == ["剧情", "悬疑"]

    movies_only = client.get("browse", params={**query, "item_type": "电影"}).json()["data"]["items"]
    assert all(row["item_type"] == "Movie" for row in movies_only)

    episodes = client.get("season-episodes", params={**query, "itemid": series["item_id"], "season": 1}).json()["data"]
    assert len(episodes) == 1
    assert episodes[0]["thumb"] and "index=-3" in episodes[0]["thumb"]
    assert episodes[0]["duration_ms"] == 45 * 60000
    assert client.get("chapter-image", params={**query, "itemid": series["item_id"], "index": -2}).content == b"backdrop-bytes"
    assert client.get("chapter-image", params={**query, "itemid": episodes[0]["item_id"], "index": -3}).content == b"thumb-bytes"

    ep_map = client.get("episodes", params={**query, "itemid": series["item_id"]}).json()["data"]
    assert ep_map == {"1": {"1": episodes[0]["item_id"]}}
    season_map = client.get(f"episodes/{series['item_id']}/1", params=query).json()["data"]
    assert season_map == {"1": episodes[0]["item_id"]}

    fav_service = SimpleNamespace(
        list_favorite_keys=lambda *_args, **_kwargs: {(library.SERVER, series["item_id"])},
    )
    latest_items = mediaserver.latest(server=library.SERVER, userinfo=home.user, favorite_service=fav_service)
    matched = next(row for row in latest_items if row.item_id == series["item_id"])
    assert matched.favorite is True
    module = LocalMediaModule()
    assert module.get_instances() == {}
    assert module.get_instance() is None
    assert module.get_instance(library.SERVER) is None


def test_history_one_batch_and_target_scope(home: SimpleNamespace) -> None:
    """
    目录浏览按用户批读一次，单个资源只查询对应编号。已撤权成员及后台同步不触碰历史。
    """
    for number in range(120):
        (home.root / f"电影{number}.mp4").touch()
    view = library.LocalLibrary(home.user)
    assert len(view.paths) == 123
    home.history.get_many.assert_called_once_with("first", {"LibraryWatch." + key for key in view.paths})
    selected = next(iter(view.paths))
    key = "LibraryWatch." + selected
    home.records["first", key] = {"position": 7, "duration": 19}
    home.records["second", key] = {"position": 15, "duration": 19}
    home.history.get_many.reset_mock()
    assert library.LocalLibrary(home.user, selected).require(selected).resume_position_ms == 7
    home.history.get_many.assert_called_once_with("first", {key})
    home.history.get_many.reset_mock()
    assert not library.LocalLibrary(TokenPayload(sub=999, username="guest")).items
    library.LocalLibrary(home.user, history=False)
    assert not home.history.get_many.called


def test_web_play_link_preserves_local_type_and_old_episode_links(home: SimpleNamespace) -> None:
    """
    从 HTTP 响应读取本地播放类型和规范编号，无服务器参数的旧剧集链接也只读获授权的目录。
    """
    client = home.client
    rows = library.LocalLibrary(home.user, history=False).items.values()
    series = next(row for row in rows if row.item_type == "Series")
    film = next(row for row in rows if row.item_type == "Movie")
    result = client.get(f"play/{film.item_id}", params={"server": library.SERVER}).json()
    assert result["data"] == {
        "server_id": library.SERVER, "server_type": "local", "item_id": film.item_id,
        "url": f"/media-library/play?item={film.item_id}",
    }
    episode_ids = client.get("episodes", params={"itemid": series.item_id}).json()["data"]
    assert episode_ids == client.get("episodes", params={"itemid": series.item_id, "server": library.SERVER}).json()["data"]
    assert set(episode_ids) == {"1", "2"}
    episode = episode_ids["1"]["2"]
    assert client.get(f"play/{episode}").json()["data"]["url"] == f"/media-library/play?item={episode}"
    home.user.sub = 999
    assert client.get("episodes", params={"itemid": series.item_id, "server": library.SERVER}).status_code == 404
    assert not client.get(f"play/{episode}", params={"server": library.SERVER}).json()["success"]


def test_private_wallpapers_and_accepted_play_events(home, monkeypatch) -> None:
    """
    壁纸地址仍需资源鉴权，播放事件仅发送已经入账的状态，禁止传播用户凭据和物理路径。
    """
    from app.schemas.types import EventType

    monkeypatch.setattr(mediaserver, "get_chain_runtime_config_snapshot", lambda: SimpleNamespace(wallpaper="mediaserver"))
    monkeypatch.setattr(mediaserver.WallpaperHelper, "get_wallpapers", lambda _self: [])
    response = home.client.get("wallpapers")
    assert "no-store" in response.headers["Cache-Control"]
    image, = response.json()["data"]
    assert home.client.get("http://testserver" + image).content == b"image"
    movie = library.LocalLibrary(home.user).home(1, item_type="Movie")[0]
    params = {"server": library.SERVER, "itemid": movie.item_id}
    stream = home.client.get("stream-info", params=params).json()["data"]
    report = dict(item_id=movie.item_id, server=library.SERVER, seq=1, state="stopped", position_ms=5000,
                  duration_ms=10000, media_source_id=stream["media_source_id"], play_session_id=stream["play_session_id"])
    bus = Mock()
    chain = mediaserver.MediaServerChain()
    monkeypatch.setattr(chain, "eventmanager", bus)
    monkeypatch.setattr("app.api.dependencies.locallibrary.MediaServerChain", lambda: chain)
    assert home.client.post("progress", json=report).json()["data"]["reported"]
    assert not home.client.post("progress", json=report).json()["data"]["reported"]
    bus.send_event.assert_called_once()
    name, payload = bus.send_event.call_args.args
    assert name == EventType.WebhookMessage and payload.event == "playback.stop" and payload.percentage == 50
    assert not payload.item_path and not payload.user_name and not payload.item_name
    assert report["play_session_id"] not in payload.model_dump_json()
    home.user.sub = 99
    assert home.client.get("wallpapers").json()["data"] == []
    assert home.client.get("http://testserver" + image).status_code == 404


def test_authorized_audio_stream_and_lyrics(home, monkeypatch) -> None:
    """
    已授权音频按版本直读，关闭音乐或撤权后原清单和同名歌词立刻失效。
    """
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    path = home.root / "Example - Song.mp3"
    path.write_bytes(b"sample")
    path.with_suffix(".lrc").write_text("[00:01.00]test")
    view = library.LocalLibrary(home.user)
    item = next(row for row in view.items.values() if row.item_type == "Audio")
    params = {"server": library.SERVER, "itemid": item.item_id}
    info = home.client.get("stream-info", params=params).json()["data"]
    assert info["media_type"] == "audio" and not info["danmaku_enabled"] and not info["subtitles"]
    assert "completion_position_ms" not in info
    event = dict(server=library.SERVER, item_id=item.item_id, play_session_id=info["play_session_id"],
                 position_ms=17_900, duration_ms=18_100)
    assert home.client.post("progress", json=event).json()["data"]["reported"]
    assert not view.history.read(item.item_id)["played"]
    assert home.client.post("progress", json=dict(event, state="stopped")).json()["data"]["reported"]
    assert view.history.read(item.item_id)["played"]
    assert home.client.get(info["content_url"], headers={"Range": "bytes=0-2"}).content == b"sam"
    assert home.client.get(info["lyrics_url"]).text == "[00:01.00]test"
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    assert home.client.get(info["content_url"]).status_code == 404
    assert home.client.get(info["lyrics_url"]).status_code == 404
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    home.user.sub = 999
    assert home.client.get(info["content_url"]).status_code == 404


@pytest.mark.parametrize("path", ["episodes/{item}/1", "episode-metadata"])
def test_single_season_old_links_use_visible_local_identity(home, monkeypatch, path: str) -> None:
    """
    省略来源的单季选集和集元数据与整剧列表使用相同身份，明确指定外部服务器时禁止跨库命中。
    """
    rows = library.LocalLibrary(home.user, history=False)
    series = next(row for row in rows.items.values() if row.item_type == "Series")
    lookup = Mock(return_value=None)
    monkeypatch.setattr(home.chain, "find_item", lookup)
    url = path.format(item=series.item_id)
    params = {"itemid": series.item_id, "season": 1} if path == "episode-metadata" else {}
    current = home.client.get(url, params=dict(params, server=library.SERVER))
    assert current.status_code == 200
    legacy = home.client.get(url, params=params)
    assert legacy.status_code == 200 and legacy.json()["data"] == current.json()["data"]
    lookup.assert_not_called()
    assert home.client.get(url, params=dict(params, server="guest")).status_code == 404
    assert lookup.call_args.kwargs["server"] == "guest"
    home.user.sub = 999
    lookup.reset_mock()
    assert home.client.get(url, params=dict(params, server=library.SERVER)).status_code == 404
    lookup.assert_not_called()


def test_library_switch_access_and_resume(home, monkeypatch):
    """
    已有目录默认开放。关闭后隐藏内建服务，旧播放链接、分库刷新和观看上报均不可用，重开恢复原进度。
    """
    client = home.client
    client.app.dependency_overrides[mediaserver._local_members] = lambda: {1: "甲", 2: "乙"}
    external = {"name": "独立服务", "type": "emby", "enabled": True}
    reserved = {"name": library.SERVER, "type": "plex", "enabled": True}
    monkeypatch.setattr(service, "_config_loader", lambda _, model: [model(**row) for row in (external, reserved)])
    snapshot = client.get("local-libraries").json()["data"]
    assert snapshot["enabled"] and client.get("clients").json()["data"] == [
        {"name": "独立服务", "type": "emby"}, {"name": library.SERVER, "type": "local"}
    ]
    key = library.LocalLibrary(home.user).home(1, item_type="Movie")[0].item_id
    query = {"server": library.SERVER, "itemid": key}
    info = client.get("stream-info", params=query).json()["data"]
    event = dict(item_id=key, server=library.SERVER, position_ms=5000, duration_ms=18100, seq=8,
                 media_source_id=info["media_source_id"], play_session_id=info["play_session_id"])
    assert client.post("progress", json=event).json()["data"]["reported"]
    before = dict(home.records)
    command = dict(action="set_enabled", revision=snapshot["revision"])
    for invalid in ({}, {"enabled": "false"}, {"enabled": 0}, {"id": "family", "enabled": False}):
        assert client.post("local-libraries", json={**command, **invalid}).status_code == 422
    command["enabled"] = False
    off = client.post("local-libraries", json=command).json()["data"]
    assert not off["enabled"] and off["folders"] == snapshot["folders"] and off["scan"]["state"] == "idle"
    assert client.post("local-libraries", json=command).status_code == 409
    assert client.post("local-libraries", json=dict(action="refresh", revision=off["revision"])).status_code == 422
    assert client.get("clients").json()["data"] == [{"name": "独立服务", "type": "emby"}]
    assert client.get("browse", params={"server": library.SERVER}).json()["data"]["total_count"] == 0
    assert client.get("stream-info", params=query).status_code == 404
    assert client.get(info["content_url"]).status_code == 404
    assert client.post("progress", json={**event, "seq": 9, "position_ms": 9000}).status_code == 404
    assert before == home.records
    reopened = client.post("local-libraries", json=dict(command, enabled=True, revision=off["revision"])).json()["data"]
    assert reopened["enabled"] and reopened["folders"] == off["folders"]
    assert client.get("stream-info", params=query).json()["data"]["resume_position_ms"] == 5000


def test_member_access_keeps_same_id_sources_separate(home: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    两项来源使用同一编号时，搜索、详情与删除按来源隔离，撤权后禁止跨库回退或读取外部凭据。
    """
    from app.schemas.mediaserver import MediaServerItemDetail, MediaServerPlayItem

    member = library.LocalLibrary(home.user, history=False)
    film = next(item for item in member.items.values() if item.item_type == "Movie")
    remote = MediaServerPlayItem(item_id=film.item_id, server="影院", title="外部电影", type="电影")
    detail = MediaServerItemDetail(item_id=film.item_id, server="影院", title="外部电影")
    search = Mock(return_value=[remote])
    lookup = Mock(return_value=detail)
    binding = Mock(return_value=None)
    home.modules.append(SimpleNamespace(get_priority=lambda: 1, get_name=lambda: "影院",
                                        mediaserver_search=search, mediaserver_item_detail=lookup))
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", binding)
    client = home.client
    local = {"server": library.SERVER}
    query = {"keyword": film.title, "type": "电影"}
    assert [row["server"] for row in client.get("search", params=query).json()["data"]] == [library.SERVER, "影院"]
    assert search.call_count == 1
    search.reset_mock()
    assert client.get("search", params={**query, **local}).json()["data"][0]["item_id"] == film.item_id
    assert client.get("detail", params={**local, "itemid": film.item_id}).json()["data"]["title"] == film.title
    assert client.post("delete", json={**local, "item_id": film.item_id}).status_code == 400
    home.user.sub = 999
    assert client.get("search", params={**query, **local}).json()["data"] == []
    assert client.get("detail", params={**local, "itemid": film.item_id}).status_code == 404
    search.assert_not_called()
    lookup.assert_not_called()
    binding.assert_not_called()
    assert client.get("detail", params={"server": "影院", "itemid": film.item_id}).json()["data"]["title"] == "外部电影"
    assert lookup.call_args.kwargs["server"] == "影院"
    assert binding.call_count == 1


def test_library_cover_lifecycle(home: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    封面随配置提交，旧客户端编辑保留封面，撤权、替换、移除后旧地址不可访问。
    """
    client = home.client
    client.app.dependency_overrides[mediaserver._local_members] = lambda: {1: "甲", 2: "乙"}
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: config)
    image = BytesIO()
    Image.new("RGB", (1800, 900), "red").save(image, "PNG")
    encoded = base64.b64encode(image.getvalue()).decode()
    command = dict(action="save", name="电影", root=str(home.root), users=[1])

    def save(**changes: object) -> dict:
        """
        按最新版本提交一次分库修改。
        """
        revision = client.get("local-libraries").json()["data"]["revision"]
        return client.post("local-libraries", json={**command, "revision": revision, **changes}).json()["data"]

    saved = save(cover_data=encoded)
    folder = saved["folders"][0]
    command.update(id=folder["id"])
    url = folder["cover_url"]
    assert encoded not in (config / "media-libraries.json").read_text()
    assert client.get(urljoin(str(client.base_url), url)).status_code == 404
    save(action="set_enabled", id="", enabled=True)
    assert client.get("library", params={"server": library.SERVER}).json()["data"][0]["image"] == url
    response = client.get(urljoin(str(client.base_url), url))
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(response.content)) as thumb:
        assert thumb.size == (1600, 800)
    home.user.sub = 2
    assert client.get(urljoin(str(client.base_url), url)).status_code == 404
    home.user.sub = 1
    unchanged = save(name="重命名")
    assert unchanged["folders"][0]["cover_url"] == url
    for invalid in ("invalid", "YWJj"):
        payload = dict(command, revision=unchanged["revision"], cover_data=invalid)
        assert client.post("local-libraries", json=payload).status_code == 422
    with monkeypatch.context() as patcher:
        patcher.setattr(files, "_save_settings", Mock(side_effect=files.StaleLibrarySettings))
        payload = dict(command, revision=unchanged["revision"], cover_data=encoded)
        assert client.post("local-libraries", json=payload).status_code == 409
    assert client.get(urljoin(str(client.base_url), url)).status_code == 200
    fresh = save(cover_data=encoded)["folders"][0]["cover_url"]
    assert fresh != url and client.get(urljoin(str(client.base_url), url)).status_code == 404
    assert len(list(config.glob("library-cover-*.jpg"))) == 1
    assert not save(cover_data="")["folders"][0]["cover_url"]
    assert client.get(urljoin(str(client.base_url), fresh)).status_code == 404
    assert not list(config.glob("library-cover-*.jpg"))
    save(cover_data=encoded)
    save(action="remove")
    assert not list(config.glob("library-cover-*.jpg"))


def test_local_poster_authorization_and_original_range(home):
    """
    缩略图命中也必须通过当前成员校验，原图和范围请求保持原文件字节。

    :param home: 含本地媒体库和分库权限的客户端
    """
    from io import BytesIO

    from PIL import Image

    poster = home.root / "A.2023.2160p-poster.jpg"
    Image.effect_noise((980, 1440), 40).convert("RGB").save(poster, quality=90)
    rows = home.client.get("browse", params={"server": library.SERVER}).json()["data"]["items"]
    url = "http://testserver" + next(row["poster"] for row in rows if row["item_type"] == "Movie")
    card = url + "&poster_width=512"
    result = home.client.get(card)
    assert result.status_code == 200 and Image.open(BytesIO(result.content)).width == 512
    assert home.client.get(url).content == poster.read_bytes()
    partial = home.client.get(card, headers={"Range": "bytes=0-511"})
    assert partial.status_code == 206 and partial.content == poster.read_bytes()[:512]
    home.user.sub = 3
    assert home.client.get(card).status_code == 404


def test_controlled_local_playback(home, monkeypatch):
    """受控清单、Range、HLS、成员归属与撤销使用相同授权。"""
    from app.api.dependencies import locallibrary
    from app.application.playbackcontrol import LocalPlaybackControl, PlaybackDecision

    now = [10.0]
    control = LocalPlaybackControl(lambda: now[0])
    monkeypatch.setattr(locallibrary, "local_playback", control)
    monkeypatch.setattr(mediaserver, "local_playback", control)
    control.configure("family", frozenset({1}), lambda _: PlaybackDecision(3000, "今日已到上限"))
    client = home.client
    server = {"server": library.SERVER}
    items = client.get("browse", params=server).json()["data"]["items"]
    movie = next(item for item in items if item["item_type"] == "Movie")
    params = {**server, "itemid": movie["item_id"]}
    assert client.get("stream-info", params=params).headers["X-MP-Playback-Error"] == "playback_upgrade_required"
    assert client.get("stream", params=params).status_code == 403
    info = client.get("stream-info", params={**params, "playback_control": 1}).json()["data"]
    assert info["playback_lease"]["remaining_ms"] == 3000
    url = info["content_url"]
    assert client.head(url).status_code == 200
    assert client.get(url, headers={"Range": "bytes=1-3"}).status_code == 206
    session = info["play_session_id"]
    home.user.sub = 2
    command = {"sequence": 1, "action": "renew"}
    assert client.post(f"playback/{session}", json=command).status_code == 403
    assert client.get(url).status_code == 403
    assert client.get("stream", params=params).status_code == 200
    home.user.sub = 1
    assert client.post(f"playback/{session}", json=command).json()["data"]["state"] == "playing"
    assert control.terminate(session, "管理员已停播")
    assert client.get(f"playback/{session}").json()["data"]["reason"] == "管理员已停播"
    assert client.get(url).status_code == 403
    detail = client.get("detail", params=params).json()["data"]
    source = next(source for source in detail["media_sources"] if source["id"].endswith("_auto"))
    info = client.get("stream-info", params={**params, "playback_control": 1, "media_source_id": source["id"]}).json()["data"]
    playlist = client.get(info["content_url"])
    resource = next(line for line in playlist.text.splitlines() if line and not line.startswith("#"))
    assert f'play_session_id={info["play_session_id"]}' in resource
    variant = urljoin(info["content_url"], resource)
    variant_playlist = client.get(variant)
    assert variant_playlist.is_success
    segment = next(line for line in variant_playlist.text.splitlines() if line.startswith("stream?"))
    assert f'play_session_id={info["play_session_id"]}' in segment
    segment_url = urljoin(variant, segment)
    assert client.get(segment_url).is_success
    now[0] = 14.0
    assert client.get(segment_url).status_code == 403
    assert client.get(variant).status_code == 403

    info = client.get("stream-info", params={**params, "playback_control": 1}).json()["data"]
    home.config.write_text("[]")
    result = client.post(f'playback/{info["play_session_id"]}', json=command).json()["data"]
    assert result["state"] == "stopped"
    assert result["reason"] == "此媒体的分库授权已失效"


def test_library_revocation_blocks_existing_media_credentials(home):
    """
    同一令牌下撤销权限后，浏览、原生流、资源 Cookie 及最近入库都必须立即拒绝新请求。

    :param home: 含本地库及有效账号的 HTTP 夹具
    """
    overrides = home.client.app.dependency_overrides
    overrides[mediaserver.get_mediaserver_query_service] = lambda: None
    for dependency in (mediaserver.require_library, mediaserver.require_library_image, mediaserver.require_library_stream):
        del overrides[dependency]
    for dependency in (access.verify_token, access.verify_resource_token, access.verify_media_stream_token):
        overrides[dependency] = lambda: home.user
    member = SimpleNamespace(is_active=True, is_superuser=False, permissions={"library": True})
    overrides[get_auth_service] = lambda: SimpleNamespace(get_user_by_id=lambda _: member)
    assert home.client.get("library", params={"server": library.SERVER}).status_code == 200
    member.permissions = {"discovery": True, "subscribe": True, "admin": True, "library": False}
    for path in ("library", "latest", "stream", "stream-info", "chapter-image", "play/123", "exists", "clients"):
        assert home.client.get(path).status_code == 403, path
    assert home.client.head("stream").status_code == 403
    member.is_superuser = True
    assert home.client.get("library", params={"server": library.SERVER}).status_code == 200


def test_fmp4_direct_stream_manifest_segments_and_mode_isolation(home, monkeypatch):
    """
    启用 mp4 复用器时原画关联 fMP4 直通源，保留外挂字幕，并严格隔离 .m4s / init.mp4 与 .ts 分片请求。

    :param home: 含本地媒体库与授权成员的 HTTP 夹具
    :param monkeypatch: 模拟 4K HEVC HDR + EAC3 探测结果与关键帧边界
    """
    monkeypatch.setattr(files, "conversion_capabilities", lambda: frozenset(
        {"libx264", "scale", "format", "aac", "zscale", "tonemap", "mp4"}))
    monkeypatch.setattr(files, "_probe", lambda *_: {
        "format": {"duration": "18.1", "bit_rate": "42000000"},
        "streams": [
            {
                "index": 0, "codec_type": "video", "codec_name": "hevc",
                "profile": "Main 10", "pix_fmt": "yuv420p10le", "avg_frame_rate": "24000/1001",
                "width": 3840, "height": 2160, "color_transfer": "smpte2084",
            },
            {"index": 1, "codec_type": "audio", "codec_name": "eac3", "tags": {"language": "eng"}},
        ],
    })
    monkeypatch.setattr(files, "boundaries", lambda _path, _stamp, _duration, copy_video: (
        (0.0, 6.006, 12.012, 18.1) if copy_video else (0, 6, 12, 18.1)
    ))
    captured: list[tuple[str, float, dict[str, object]]] = []

    def fake_render(_path, offset, mode, *_, **options):
        """
        记录传入渲染层的模式与直通轨道参数。
        """
        captured.append((mode, offset, options))
        return f"{mode}@{offset}".encode()

    monkeypatch.setattr(files, "render", fake_render)

    client = home.client
    server = {"server": library.SERVER}
    page = client.get("browse", params=server).json()["data"]
    movie = next(item for item in page["items"] if item["item_type"] == "Movie")
    detail = client.get("detail", params={**server, "itemid": movie["item_id"]}).json()["data"]
    mkv_source = next(src for src in detail["media_sources"] if src["container"] == "mkv")
    direct_id = mkv_source["direct_stream_source_id"]
    assert direct_id == f'{mkv_source["id"]}_fmp4'
    assert mkv_source["compatible_source_id"] == f'{mkv_source["id"]}_auto'
    assert (mkv_source["streams"][0]["profile"], mkv_source["streams"][0]["bit_depth"]) == ("Main 10", 10)
    direct_profile = next(src for src in detail["media_sources"] if src["id"] == direct_id)
    assert direct_profile["container"] == "hls" and direct_profile["streams"] == []

    info = client.get("stream-info", params={**server, "itemid": movie["item_id"], "media_source_id": direct_id}).json()["data"]
    assert len(info["subtitles"]) == 1
    playlist_url = info["content_url"]
    manifest = client.get(playlist_url)
    assert manifest.status_code == 200 and "#EXT-X-VERSION:7" in manifest.text
    map_line = next(line for line in manifest.text.splitlines() if line.startswith("#EXT-X-MAP:URI="))
    init_rel = map_line.split('"', 2)[1]
    init_url = urljoin(playlist_url, init_rel)
    assert client.head(init_url).headers["content-type"].startswith("video/mp4")
    init_resp = client.get(init_url)
    assert init_resp.status_code == 200 and init_resp.content == b"fmp4_init@0.0"
    assert init_resp.headers["content-type"].startswith("video/mp4")

    segments = [urljoin(playlist_url, line) for line in manifest.text.splitlines() if line.startswith("stream?")]
    assert len(segments) == 3 and segments[1].endswith("&segment=1.m4s")
    assert client.head(segments[1]).headers["content-type"].startswith("video/iso.segment")
    seg_resp = client.get(segments[1])
    assert seg_resp.status_code == 200 and seg_resp.content == b"fmp4@6.006"
    assert seg_resp.headers["content-type"].startswith("video/iso.segment")
    assert captured[-1][2]["video_codec"] == "hevc" and captured[-1][2]["copy_audio"] is False

    # 跨模式扩展名与越界序号一律拒绝。
    assert client.get(playlist_url + "&segment=0.ts").status_code == 404
    assert client.get(playlist_url + "&segment=3.m4s").status_code == 404
    ts_id = f'{mkv_source["id"]}_720'
    ts_url = client.get("stream-info", params={**server, "itemid": movie["item_id"], "media_source_id": ts_id}).json()["data"]["content_url"]
    assert client.get(ts_url + "&segment=init.mp4").status_code == 404
    assert client.get(ts_url + "&segment=0.m4s").status_code == 404
