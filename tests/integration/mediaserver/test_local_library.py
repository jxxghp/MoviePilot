"""
本地库集成回归。仅使用临时目录及内存用户配置，不连接外部媒体服务器。
"""

import json
from types import SimpleNamespace
from urllib.parse import urljoin

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.system import locallibrary as files
from app.api.dependencies import locallibrary as library
from app.api.endpoints import mediaserver
from app.application import localwatch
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
                             set=lambda user, key, value: store.update({(user, key): value}))
    monkeypatch.setattr(localwatch, "get_configured_user_configuration", lambda: config)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "conversion_capabilities", lambda: frozenset(
        {"libx264", "scale", "format", "aac", "zscale", "tonemap"}))
    monkeypatch.setattr(files, "_probe", lambda *_: {
        "format": {"duration": "18.1", "bit_rate": "1800000"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                    {"codec_type": "audio", "codec_name": "dts", "tags": {"language": "zho"}}],
    })
    monkeypatch.setattr(files, "render", lambda _path, offset, mode, *_: f"{mode}@{offset}".encode())
    user = TokenPayload(sub=1, username="first")
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    for dependency in (mediaserver.verify_resource_token, mediaserver.verify_media_stream_token, mediaserver.verify_token):
        app.dependency_overrides[dependency] = lambda: user
    app.dependency_overrides[mediaserver.get_optional_mediaserver_favorite_service] = lambda: None
    with TestClient(app, base_url="http://testserver/api/v1/mediaserver/") as client:
        yield SimpleNamespace(user=user, root=root, client=client, config=directory)
    library._index.cache_clear()
    files.scan.cache_clear()
    files._nfo.cache_clear()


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
    monkeypatch.setattr(mediaserver, "get_configured_system_config", lambda: SimpleNamespace(get=lambda _: []))
    assert home.client.get("clients").json()["data"] == [{"type": "local", "name": library.SERVER}]
    view = library.LocalLibrary(home.user)
    series = view.home(1, item_type="Series")[0]
    body = dict(server=library.SERVER, item_id=series.item_id, played=True)
    assert home.client.post("played", json=body).json()["success"]
    assert library.LocalLibrary(home.user).require(series.item_id).unplayed_count == 0
    season = next(item for item in view.items.values() if item.item_type == "Season")
    assert home.client.post("played", json=dict(body, item_id=season.item_id, played=False)).json()["success"]
    assert library.LocalLibrary(home.user).require(series.item_id).unplayed_count == 1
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


def test_restricted_strm_cannot_delegate_to_unrated_file(home):
    """
    限制成员只能读取同样获准的本地指针目标，不能借已分级的 STRM 读取另一个版本。

    :param home: 临时库环境
    """
    config = json.loads(home.config.read_text())
    config[0]["allowed_ratings"] = {"1": ["G"]}
    home.config.write_text(json.dumps(config))
    (home.root / "Pointer.strm").write_text(str(home.root / "A.2023.2160p.mkv"))
    (home.root / "Pointer.nfo").write_text("<movie><mpaa>G</mpaa></movie>")
    item, = library.LocalLibrary(home.user).items.values()
    query = {"server": library.SERVER, "itemid": item.item_id}
    assert home.client.get("stream", params=query).status_code == 404
    (home.root / "A.2023.2160p.nfo").write_text("<movie><mpaa>G</mpaa></movie>")
    assert home.client.get("stream", params=query).content == b"abcdef"
