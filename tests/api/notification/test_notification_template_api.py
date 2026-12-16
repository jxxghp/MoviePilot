"""
通知模板管理 API 的完整草稿、上下文权限与条件保存回归。
"""

import asyncio
import json
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.adapters.external.telegram import TelegramTemplateFormat, telegram_rich_message_chunks
from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_superuser_async
from app.api.dependencies.notification import get_notification_template_preview_service
from app.api.endpoints import settings, system
from app.application.configuration import SystemConfigService
from app.application.settings.service import SystemSettingsService, build_setting_revision
from app.modules.telegram.telegram import Telegram
from app.schemas.history import DownloadHistory, TransferHistory
from app.schemas.subscribe import Subscribe
from app.schemas.types import ContentType, SystemConfigKey


@pytest.fixture
def preview_service(monkeypatch):
    """
    用正式请求装配连接只读查询替身，并在消息链边界捕获试发。
    """
    subscriptions = SimpleNamespace(
        list_template_records=AsyncMock(side_effect=lambda **options: (
            [Subscribe(id=12, name="完成", type="电视剧", season=2)]
            if options["completed"] else [Subscribe(id=11, name="订阅", year="2026", type="电影")], 1,
        )),
        get_public=AsyncMock(return_value=Subscribe(id=11, name="订阅", year="2026", type="电影")),
        get_history_public=AsyncMock(return_value=Subscribe(id=12, name="完成", type="电视剧", season=2)),
    )
    history = SimpleNamespace(
        list_template_records=AsyncMock(side_effect=lambda **options: (
            [TransferHistory(id=14, title="整理", type="电影")]
            if options["transfer"] else [DownloadHistory(id=13, title="下载", type="音乐")], 1,
        )),
        get_download=AsyncMock(return_value=DownloadHistory(
            id=13, title="下载", type="音乐", torrent_site="站点", username="保密身份",
            path="/secret", note={"cookie": "不可见"},
        )),
        get_transfer=AsyncMock(return_value=TransferHistory(id=14, title="整理", type="电影")),
    )
    chain = SimpleNamespace(async_post_message=AsyncMock(), async_recognize_media=AsyncMock(return_value=None))
    monkeypatch.setattr("app.chain.media.MediaChain", lambda: chain)
    tmdb = SimpleNamespace(
        async_tmdb_episodes=AsyncMock(return_value=[]),
        async_tmdb_info=AsyncMock(return_value={}),
    )
    monkeypatch.setattr("app.chain.tmdb.TmdbChain", lambda: tmdb)
    service = get_notification_template_preview_service(subscriptions=subscriptions, history=history)
    return (
        service,
        subscriptions,
        history,
        chain.async_post_message,
        chain.async_recognize_media,
        tmdb.async_tmdb_episodes,
        tmdb.async_tmdb_info,
    )


@pytest.fixture
def telegram_client(monkeypatch):
    """
    保留真实 Telegram 发送分支，仅替换 Bot API 与图片加载，不启动轮询或访问网络。
    """
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock())
    client = Telegram(TELEGRAM_TOKEN="token", TELEGRAM_CHAT_ID="chat", auto_start_polling=False)
    client._api.send_rich_message.return_value = {"message_id": 10}
    client._api.send_photo.return_value = {"message_id": 11}
    monkeypatch.setattr(client, "_Telegram__process_image", Mock(return_value=b"cover"))
    return client


@pytest.fixture
def client(preview_service, monkeypatch):
    """
    挂载实际系统路由并只替换认证和业务边界，不启动主程序生命周期。
    """
    monkeypatch.setattr(system, "get_runtime_settings", lambda: SimpleNamespace(contains=lambda _key: False))
    monkeypatch.setattr(system, "get_configured_system_config", lambda: SimpleNamespace(get=lambda _key: None))
    app = FastAPI()
    app.include_router(system.router, prefix="/system")
    app.dependency_overrides[get_current_active_superuser_async] = lambda: SimpleNamespace(is_superuser=True)
    app.dependency_overrides[get_notification_template_preview_service] = lambda: preview_service[0]
    app.state.test_runtime = SimpleNamespace(system=Mock())
    app.dependency_overrides[get_host_runtime] = lambda: app.state.test_runtime
    with TestClient(app) as test_client:
        yield test_client


def _draft(**changes):
    """
    构造不依赖真实数据库的完整下载场景草稿。
    """
    request = {
        "template_type": "downloadAdded", "format": "plain", "template": {"title": "{{ title_year }}", "text": "正文"},
        "context": {"overrides": {"title_year": "电影 (2026)"}},
    }
    request.update(changes)
    return request


@pytest.mark.parametrize("source", [
    "{{ 'abc' | truncate(0) }}", "{{ {'a': 1} | random }}",
    "{% set d = dict(a=1, b=2) %}{% for k, v in d.items() %}{% do d.pop(k) %}{% endfor %}",
])
def test_preview_reports_native_render_errors_without_sending(client, preview_service, source: str) -> None:
    """
    过滤器参数错误和迭代中修改字典均返回字段诊断，试发不得调用真实发送入口。
    """
    request = _draft(template={"text": source})
    for route in ("preview", "test"):
        payload = {**request, "target": "all"} if route == "test" else request
        response = client.post(f"/system/notification/template/{route}", json=payload)
        assert response.status_code == 200
        data = response.json()["data"]
        preview = data["preview"] if route == "test" else data
        assert preview["valid"] is False
        assert preview["errors"][0]["field"] == "text"
        if route == "test":
            assert data["accepted"] is False
    preview_service[3].assert_not_awaited()


def test_preview_rejects_unselected_static_html_branches(client, preview_service):
    """
    预览与试发的源码边界必须与保存一致，未选中的不安全静态分支也拒绝。
    """
    request = _draft(template={
        "title": "标题", "text": "正文",
        "rich_message": "{% if false %}<script>不执行</script>{% endif %}<b>可用</b>",
    })
    for route in ("preview", "test"):
        payload = {**request, "target": "all"} if route == "test" else request
        response = client.post(f"/system/notification/template/{route}", json=payload)
        assert response.status_code == 200
        data = response.json()["data"]
        preview = data["preview"] if route == "test" else data
        assert preview["valid"] is False
        assert preview["message"] is None
        assert preview["errors"][0]["field"] == "rich_message"
        if route == "test":
            assert data["accepted"] is False
    preview_service[3].assert_not_awaited()


@pytest.mark.parametrize("media_type", ["电影", "电视剧", "音乐"])
def test_record_preview_retains_saved_media_identity(client, preview_service, media_type):
    """
    历史摘要已有的媒体身份进入对象展示快照，不依赖额外元数据查询。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="示例", type=media_type, media_source="themoviedb", media_id="123",
    )
    response = client.post("/system/notification/template/preview", json=_draft(
        template={"title": "{{ __mediainfo__.media_source }}/{{ __mediainfo__.media_id }}", "text": "正文"},
        context={"record_id": "13"},
    ))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is True
    assert data["message"]["title"] == "themoviedb/123"
    assert data["variable_values"]["__mediainfo__"]["media_id"] == "123"
    preview_service[2].get_download.assert_awaited_once()


@pytest.mark.parametrize(("source", "identifier", "field", "url"), [
    ("douban", "1292052", "douban", "https://movie.douban.com/subject/1292052"),
    ("imdb", "tt0111161", "imdb", "https://www.imdb.com/title/tt0111161"),
    ("themoviedb", "278", "tmdb", "https://www.themoviedb.org/movie/278"),
    ("bangumi", "123", "bangumi", "https://bgm.tv/subject/123"),
    ("anilist", "123", "anilist", "https://anilist.co/anime/123"),
])
def test_primary_media_links_match_preview_and_delivery(client, preview_service, source, identifier, field, url):
    """
    下载摘要只保存主来源身份时，预览与试发仍可用详情页、专用 ID 和对象属性。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="示例", type="电影", media_source=source, media_id=identifier, userid="保密身份",
    )
    request = _draft(format="rich", context={"record_id": "13"}, template={
        "title": "{{ media_source }}/{{ media_id }}",
        "text": "{{ " + field + "id }} / {{ __mediainfo__." + field + "_id }}",
        "rich_message": '<a href="{{ detail_link }}">{{ __mediainfo__.detail_link }}</a>',
    })
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] and data["message"]["title"] == f"{source}/{identifier}"
    assert data["message"]["text"] == f"{identifier} / {identifier}"
    assert data["message"]["html"] == f'<a href="{url}">{url}</a>'
    assert {"detail_link", "__mediainfo__.detail_link", field + "id", "media_id", "media_source"} <= set(data["variables"])
    assert "保密身份" not in str(data)
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and preview_service[3].await_args.args[0].rich_message == data["message"]["html"]


@pytest.mark.parametrize("with_record", [False, True])
def test_media_link_override_replaces_both_entries(client, preview_service, with_record) -> None:
    """
    手填链接原样同步到对象属性，清空时不遗留旧链接。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="示例", type="电影", media_source="douban", media_id="123",
    )
    link = "https://www.imdb.com/title/tt0111161/"
    context = {"overrides": {"detail_link": link}}
    if with_record:
        context["record_id"] = "13"
    request = _draft(context=context, template={
        "title": "示例", "text": "{{ detail_link }}|{{ __mediainfo__.detail_link }}",
    })
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["text"] == f"{link}|{link}"
    if with_record:
        assert data["variable_values"]["__mediainfo__"]["title"] == "示例"
    else:
        preview_service[2].get_download.assert_not_awaited()
    request["context"]["overrides"]["detail_link"] = link + "?custom=1"
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["text"] == f"{link}?custom=1|{link}?custom=1"
    request["context"]["overrides"]["detail_link"] = ""
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["text"] == "|"
    assert "detail_link" not in data["variable_values"]["__mediainfo__"]


@pytest.mark.parametrize(("scene", "query"), [
    ("subscribeAdded", "get_public"), ("subscribeComplete", "get_history_public"),
])
def test_subscription_preview_enriches_conditional_lines_without_routing_to_owner(
    client, preview_service, scene, query,
) -> None:
    """
    零评分订阅补齐类别、评分和演职员，用户名仅用于展示，预览和试发共用正式变量。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaSource, MediaType

    record = Subscribe(id=11, name="紫川 第三季", year="2027", type="电视剧", season=3, vote=0,
                       username="admin", media_source="themoviedb", media_id="321", episode_group="group",
                       description="旧简介", backdrop="https://fixture.example/old.jpg")
    getattr(preview_service[1], query).return_value = record
    media = MediaInfo(title=record.name, year=record.year, type=MediaType.TV, media_source=MediaSource.TMDB,
                      media_id="321", category="国产剧", vote_average=9.0, overview="简介",
                      season_years={3: "2027"}, seasons={3: [1, 2]}, poster_path="https://fixture.example/original/new.jpg",
                      actors=[{"name": "韩东君"}, {"name": "傅菁"}])
    recognize = preview_service[4]
    recognize.return_value = media
    request = _draft(template_type=scene, context={"record_id": 11}, template={
        "title": "{{ title_year }} {{ season_fmt }} / {{ __mediainfo__.season_years[3] }}",
        "text": "{% if username %}{{ username }}{% endif %}{% if category %} / {{ category }}{% endif %}"
                "{% if vote_average %} / {{ vote_average }}{% endif %}{% if actors %} / {{ actors }}{% endif %}",
    })
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["message"]["title"] == "紫川 第三季 (2027) S03 / 2027"
    assert preview["message"]["text"] == "admin / 国产剧 / 9.0 / 韩东君、 傅菁"
    assert {"username", "category", "vote_average", "actors"} <= set(preview["variables"])
    values = preview["variable_values"]
    assert values["__mediainfo__"]["season"] == values["__meta__"]["begin_season"] == 3
    assert values["season_year"] == "2027" and values["original_name"] == record.name
    assert values["__mediainfo__"]["seasons"] == {"3": [1, 2]} and media.seasons == {3: [1, 2]}
    assert values["overview"] == "简介" and "description" not in values
    if scene == "subscribeComplete":
        assert values["msgstr"] == "订阅"
    else:
        assert "msgstr" not in values
    assert preview["message"]["image"] == values["poster"] == media.get_message_image()
    assert values["backdrop"] == values["__mediainfo__"]["backdrop_path"] == record.backdrop
    assert media.backdrop_path is None and media.season is None and record.vote == 0
    recognize.assert_awaited_once()
    args = recognize.await_args.kwargs
    assert args["cache"] and args["meta"].begin_season == 3 and args["episode_group"] == "group"
    assert (args["mtype"], args["media_source"], args["media_id"]) == (MediaType.TV, MediaSource.TMDB, "321")
    preview_service[3].assert_not_awaited()
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"] == preview
    sent = preview_service[3].await_args.args[0]
    assert sent.text == preview["message"]["text"]
    assert sent.image == sent.poster == media.get_message_image()
    assert sent.userid is None and sent.username is None and sent.channel is None and sent.source is None
    preview_service[5].assert_not_awaited()


def test_preview_rejects_ambiguous_json_keys(client, preview_service) -> None:
    """
    同一对象里两种键转成 JSON 后重名时明确拒绝，不能让悬浮值与实际渲染值不一致。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaType

    preview_service[1].get_public.return_value = Subscribe(
        id=11, name="剧集", type="电视剧", season=1, media_source="themoviedb", media_id="42",
    )
    preview_service[4].return_value = MediaInfo(
        title="剧集", type=MediaType.TV, media_source="themoviedb", media_id="42",
        actors=[{1: "甲", "1": "乙"}],
    )
    request = _draft(template_type="subscribeAdded", context={"record_id": 11})
    response = client.post("/system/notification/template/preview", json=request)
    assert response.status_code == 400 and "重名" in response.json()["detail"]


@pytest.mark.parametrize("failure", [None, TimeoutError(), RuntimeError("媒体服务不可用")])
def test_subscription_recognition_failure_keeps_summary_and_overrides(client, preview_service, failure) -> None:
    """
    查询超时、异常和未命中都保留订阅的特别篇、评分、类别和简介，手填值优先。
    """
    preview_service[1].get_public.return_value = Subscribe(
        id=11, name="剧集", season=0, type="电视剧", username="订阅人", description="记录简介",
        media_category="历史分类", vote=7.5, media_source="douban", media_id="42",
    )
    preview_service[4].side_effect = failure
    request = _draft(template_type="subscribeAdded", context={"record_id": 11, "overrides": {"username": "手填"}},
                     template={"title": "{{ title }} {{ season_fmt }}",
                               "text": "{{ username }} {{ category }} {{ vote_average }} {{ overview }}"})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["title"] == "剧集 S00"
    assert data["message"]["text"] == "手填 历史分类 7.5 记录简介"
    assert preview_service[4].await_args.kwargs["meta"].begin_season == 0


@pytest.mark.parametrize("scene", ["subscribeAdded", "subscribeComplete", "downloadAdded", "organizeSuccess"])
def test_preview_uses_effective_record_classification(client, preview_service, scene) -> None:
    """
    活动订阅按稳定 ID 解析当前路径，历史冻结原路径与版本，两者均不改写识别缓存。
    """
    from app.application.classification.reference import (
        ClassificationCategoryResolver,
        configure_classification_category_resolver,
        reset_classification_category_resolver,
    )
    from app.domain.context import MediaInfo
    from app.schemas.category import (
        ClassificationCategory,
        ClassificationPolicy,
        ClassificationResult,
        ClassificationSelection,
    )
    from app.schemas.types import MediaType

    identity = dict(id=13, type="电影", media_source="themoviedb", media_id="42", media_category_id="movie.favorite")
    active = scene == "subscribeAdded"
    if not active:
        identity.update(classification_source="subscription", classification_policy_revision=3)
    if scene.startswith("subscribe"):
        query = preview_service[1].get_public if active else preview_service[1].get_history_public
        query.return_value = Subscribe(**identity, name="电影", media_category="电影/旧收藏")
    elif scene == "downloadAdded":
        preview_service[2].get_download.return_value = DownloadHistory(**identity, title="电影", media_category="电影/旧收藏")
    else:
        preview_service[2].get_transfer.return_value = TransferHistory(**identity, title="电影", category="电影/旧收藏")
    auto = ClassificationSelection(category_id="movie.auto", category_path=["电影", "动作"], source="automatic")
    media = MediaInfo(title="电影", type=MediaType.MOVIE, media_source="themoviedb", media_id="42", category="电影/动作",
                      classification=ClassificationResult(recommended=auto, effective=auto, policy_revision=7))
    preview_service[4].return_value = media
    policy = ClassificationPolicy(revision=7, categories=[ClassificationCategory(
        id="movie.favorite", media_type="电影", name="收藏", path=["电影", "新收藏"],
    )])
    request = _draft(template_type=scene, context={"record_id": 13}, template={
        "title": "{{ category }}", "text": "{{ __mediainfo__.library_category }} / "
        "{{ __mediainfo__.classification.effective.category_path | join('/') }}",
    })
    previous = configure_classification_category_resolver(ClassificationCategoryResolver(lambda: policy))
    try:
        data = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    finally:
        reset_classification_category_resolver(previous)
    path = "电影/新收藏" if active else "电影/旧收藏"
    sent = preview_service[3].await_args.args[0]
    assert sent.title == path and sent.text == f"{path} / {path}"
    values = data["preview"]["variable_values"]["__mediainfo__"]
    assert values["category"] == path
    assert values["classification"]["policy_revision"] == (7 if active else 3)
    assert values["classification"]["effective"]["source"] == "subscription"
    assert values["classification"]["recommended"]["category_id"] == "movie.auto"
    assert media.category == "电影/动作" and media.classification.effective == auto


@pytest.mark.parametrize("scene", ["downloadAdded", "organizeSuccess"])
def test_history_enrichment_preserves_resource_and_manual_values(client, preview_service, scene) -> None:
    """
    下载与整理使用同一媒体详情，保留实际资源信息和手填零评分，候选列表不发起识别。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaType

    identity = {"id": 13, "title": "旧标题", "type": "电影", "media_source": "themoviedb", "media_id": "42"}
    if scene == "downloadAdded":
        record = DownloadHistory(**identity, torrent_name="Film.2026.1080p", torrent_site="站点", userid="保密身份")
        preview_service[2].get_download.return_value = record
    else:
        record = TransferHistory(**identity, src_fileitem={"name": "Film.2026.1080p.mkv", "size": 1024})
        preview_service[2].get_transfer.return_value = record
    preview_service[2].list_template_records.side_effect = None
    preview_service[2].list_template_records.return_value = ([record], 1)
    recognize = preview_service[4]
    recognize.return_value = MediaInfo(title="电影", type=MediaType.MOVIE, media_source="themoviedb", media_id="42",
                                       vote_average=8.0, category="动作", actors=[{"name": "演员"}],
                                       backdrop_path="https://fixture.example/original/film.jpg")
    for suffix in ("context", "context/options"):
        assert client.get(f"/system/notification/template/{scene}/{suffix}").status_code == 200
    recognize.assert_not_awaited()
    request = _draft(template_type=scene, context={"record_id": 13, "overrides": {"vote_average": 0}}, template={
        "title": "{{ title }} {{ category }} {{ videoFormat }}", "text": "{{ actors }} {{ vote_average }}",
    })
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["title"] == "电影 动作 1080p"
    assert data["message"]["text"] == "演员 0"
    assert data["message"]["image"] == "https://fixture.example/w500/film.jpg"
    preview_service[5].assert_not_awaited()
    assert data["variable_values"]["__mediainfo__"]["vote_average"] == 8.0
    assert "保密身份" not in str(data)
    assert data["variable_values"].get("site_name" if scene == "downloadAdded" else "file_count") == (
        "站点" if scene == "downloadAdded" else 1
    )


def test_music_preview_uses_album_identity_and_recorded_audio(client, preview_service) -> None:
    """
    识别专辑时保留实体类型，整理记录中的实际音频参数优先于远端信息。
    """
    from app.domain.context import MusicInfo

    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="原专辑", type="音乐", music_type="album", media_source="musicbrainz", media_id="123",
        audio_format="FLAC", audio_lossless=True,
    )
    preview_service[4].return_value = MusicInfo(title="专辑", album="专辑", artists=["歌手"], music_type="album",
                                               media_source="musicbrainz", media_id="123", audio_format="MP3")
    request = _draft(template_type="organizeSuccess", context={"record_id": 14},
                     template={"title": "{{ title }}", "text": "{{ artist }} {{ audio_format }}"})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["text"] == "歌手 FLAC"
    assert preview_service[4].await_args.kwargs["music_type"] == "album"


@pytest.mark.parametrize(("scene", "query"), [
    ("subscribeAdded", "get_public"), ("subscribeComplete", "get_history_public"),
])
def test_subscription_preview_omits_effect_filter(client, preview_service, scene, query) -> None:
    """
    预览不提供订阅筛选条件，试发可手填实际资源特效。
    """
    getattr(preview_service[1], query).return_value = Subscribe(
        id=11, name="示例", type="电影", effect="HDR", username="隐私", save_path="/private",
    )
    request = _draft(template_type=scene, context={"record_id": "11"}, template={
        "title": "示例", "text": "{{ effect or '未知' }}",
    })
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["text"] == "未知"
    assert "__subscribe__" not in data["variable_values"]
    assert "__subscribe__.effect" not in data["variables"]
    assert "effect" not in data["variable_values"]
    request["context"]["overrides"] = {"effect": "DV"}
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and preview_service[3].await_args.args[0].text == "DV"


def test_preview_validates_entire_draft_without_send(client, preview_service):
    """
    普通视图也校验富文本语法，预览不会触发发送或数据库记录查询。
    """
    response = client.post("/system/notification/template/preview", json=_draft(
        template={"title": "{{ title_year }}", "text": "正文", "rich_message": "{% if %}"},
    ))
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["valid"] is False
    assert data["errors"][0]["field"] == "rich_message"
    assert data["errors"][0]["line"] == 1
    assert data["variable_values"] == {"title_year": "电影 (2026)"}
    assert data["message"] is None
    preview_service[3].assert_not_awaited()
    preview_service[2].get_download.assert_not_awaited()


@pytest.mark.parametrize("template", [
    {"title": None}, {"text": None}, {"rich_message": None}, {"rich_message_format": None},
    {"userid": "attacker"}, {"title": 1},
    {"rich_message_format": "markdown"},
    {"rich_message": "**正文**", "rich_message_format": "markdown"},
    {"rich_message": "", "rich_message_format": "markdown"},
    {"rich_message_format": "HTML"}, {"rich_message_format": "xml"}, {"rich_message_format": "html"},
])
def test_template_shape_is_rejected_by_http_dto(client, preview_service, template):
    """
    直接调用预览与试发 API 不能绕过字段白名单、非空和严格字符串约束。
    """
    for route in ("preview", "test"):
        request = _draft(template=template)
        if route == "test":
            request["target"] = "all"
        assert client.post(f"/system/notification/template/{route}", json=request).status_code == 422
    preview_service[3].assert_not_awaited()


@pytest.mark.parametrize("context", [
    {}, {"overrides": {"title": {"__class__": "unsafe"}}},
    {"overrides": {"title": "x" * 8193}},
    {"record_id": "invalid"}, {"record_id": "0"}, {"record_id": -1},
])
def test_context_rejects_missing_records_dangerous_values_and_invalid_keys(client, preview_service, context):
    """
    不伪造示例上下文，拒绝危险覆盖值和无效主键后不加载记录。
    """
    assert client.post("/system/notification/template/preview", json=_draft(context=context)).status_code == 400
    preview_service[2].get_download.assert_not_awaited()
    preview_service[3].assert_not_awaited()


def test_custom_top_level_overrides_are_display_only(client, preview_service):
    """
    自定义顶层名称在目录、预览和试发中一致，不允许覆盖消息投递绑定。
    """
    overrides = {"_label": "示例", "path": "展示路径", "userid": "显示编号", "channel": "显示渠道"}
    request = _draft(context={"overrides": overrides}, template={
        "title": "{{ _label }} {{ path }}", "text": "{{ userid }} {{ channel }}",
    })
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["variable_values"] == overrides
    assert set(overrides) <= set(data["variables"])
    assert data["message"]["title"] == "示例 展示路径"
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"]["message"] == data["message"]
    sent = preview_service[3].await_args.args[0]
    assert sent.text == "显示编号 显示渠道"
    assert sent.userid is None and sent.channel is None


def test_catalog_paths_render_original_keys_and_keep_range_callable(client, preview_service) -> None:
    """
    编辑器目录可直接读取包含连字符、引号和同名方法的键，顶层覆盖值不替换内置函数。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaType

    preview_service[1].get_public.return_value = Subscribe(
        id=11, name="剧集", type="电视剧", season=3, media_source="themoviedb", media_id="42",
    )
    media = MediaInfo(title="剧集", type=MediaType.TV, media_source="themoviedb", media_id="42", season_years={3: "2026"})
    media.tmdb_info = {"artist-credit": [{"name": "艺人"}], "items": {"3": "第三项"}, 'a."b': "引号"}
    preview_service[4].return_value = media
    overrides = {"range": "1-3", "namespace": 1, "dict": 2, "cycler": 3, "joiner": 4, "lipsum": 5, "bad-key": "保留原值"}
    request = _draft(template_type="subscribeAdded", context={"record_id": 11, "overrides": overrides})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    paths = data["variables"]
    assert not set(overrides).intersection(paths)
    assert all(data["variable_values"][key] == value for key, value in overrides.items())
    prefix = "__mediainfo__.tmdb_info"
    assert "__mediainfo__.season_years[3]" in paths
    assert f'{prefix}["artist-credit"]' in paths
    assert f'{prefix}["items"]["3"]' in paths
    quoted = next(path for path in paths if path.startswith(f'{prefix}["a.'))
    request["template"] = {
        "title": "{% for i in range(3) %}{{ i }}{% endfor %}",
        "text": '{{ __mediainfo__.season_years[3] }} {{ __mediainfo__.tmdb_info["artist-credit"][0].name }} '
        '{{ __mediainfo__.tmdb_info["items"]["3"] }} {{ ' + quoted + ' }}',
    }
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"]["message"]["title"] == "012"
    assert preview_service[3].await_args.args[0].text == "2026 艺人 第三项 引号"


def test_local_template_state_is_shared_by_save_preview_and_test(client, preview_service, saved_settings):
    """
    同一模板经保存、预览与试发得到相同结果，局部追加不改写响应目录或试发上下文。
    """
    state, _, _publish = saved_settings
    revision = build_setting_revision(state["value"])
    template = {
        "title": "{% do tags.append('乙') %}{{ '评分 %.1f' | format(score) }} {{ tags | join('/') }}",
        "text": (
            "{% set ns = namespace(names=[]) %}{% set c = cycler('甲', '乙') %}"
            "{% for part in names.split(',') %}{% if not part.strip() %}{% continue %}{% endif %}"
            "{% do ns.names.append(c.next() ~ part.strip()) %}{% if ns.names | length == 2 %}{% break %}{% endif %}{% endfor %}"
            "{{ dict(labels=ns.names) | attr('labels') | join('/') }}"
        ),
        "rich_message": "{{ '<b>评分</b>' | safe }} {{ score }} {{ tags | join('/') }}",
    }
    saved = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}",
                        json={"downloadAdded": template}).json()
    assert saved["success"] and state["value"]["downloadAdded"] == template
    overrides = {"names": " 电影, , 剧集 ,忽略", "score": 8.25, "tags": ["甲"]}
    request = _draft(format="rich", template=template, context={"overrides": overrides})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"] == preview
    sent = preview_service[3].await_args.args[0]
    assert preview["message"]["title"] == sent.title == "评分 8.2 甲/乙"
    assert preview["message"]["text"] == sent.text == "甲电影/乙剧集"
    assert preview["message"]["html"] == sent.rich_message == "<b>评分</b> 8.25 甲"
    assert preview["variable_values"]["names"] == overrides["names"]
    assert preview["variable_values"]["tags"] == ["甲"]


def test_twenty_independent_html_conditions_save_preview_and_send(client, preview_service, saved_settings):
    """
    实际保存、预览、试发同一份二十个开关的草稿，试发消息只包含启用的项目。
    """
    state, _, _publish = saved_settings
    revision = build_setting_revision(state["value"])
    source = "".join(f"{{% if v{i} %}}<p>行{i}</p>{{% endif %}}" for i in range(20))
    template = {"title": "标题", "rich_message": source}
    saved = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}",
                        json={"downloadAdded": template}).json()
    assert saved["success"] and state["value"]["downloadAdded"] == template
    request = _draft(format="rich", template=template, context={"overrides": {"v0": True, "v19": True}})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    receipt = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert receipt["accepted"] and receipt["preview"] == preview
    sent = preview_service[3].await_args.args[0]
    assert preview["message"]["html"] == sent.rich_message == "<p>行0</p><p>行19</p>"


def test_html_preview_and_test_return_safe_html_fallback_and_protocol_chunks(client, preview_service):
    """
    HTML 预览与试发返回经过校验的 HTML 和可读回退，不把协议块作为 DOM。
    """
    request = _draft(
        format="rich",
        template={
            "title": "标题", "text": "普通回退",
            "rich_message": "<b>{{ title_year }}</b> &amp; <i>安全</i>",
        },
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    assert preview["message"]["format"] == "rich"
    assert "rich_message_format" not in preview["message"]
    assert preview["message"]["html"] == "<b>电影 (2026)</b> &amp; <i>安全</i>"
    assert preview["message"]["fallback_text"] == "电影 (2026) & 安全"
    assert preview["message"].get("image") is None
    assert preview["encoded_chunks"] == [{"html": "<b>电影 (2026)</b> &amp; <i>安全</i>"}]
    assert preview["encoded_chunks"] == telegram_rich_message_chunks(preview["message"]["html"], "html")

    request["target"] = "all"
    tested = client.post("/system/notification/template/test", json=request).json()["data"]
    assert tested["accepted"] is True
    sent = preview_service[3].await_args.args[0]
    assert sent.rich_message == preview["message"]["html"]
    assert sent.rich_message_format == "html"


@pytest.mark.parametrize("view", ["plain", "rich"])
@pytest.mark.parametrize("long_html", [False, True])
def test_html_preview_with_system_image_matches_final_format(client, preview_service, long_html, view):
    """
    记录带系统图片时，最终普通视图保留图片、HTML 富文隐藏图片，覆盖单段和多段。
    """
    image = "https://fixture.example/system-cover.jpg"
    preview_service[2].get_download.return_value = DownloadHistory(id=13, title="下载", image=image)
    source = "<p>" + "正文" * (6000 if long_html else 1) + "</p>"
    request = _draft(
        format=view, template={"title": "标题", "text": "普通正文", "rich_message": source},
        context={"record_id": "13"},
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    assert preview["message"]["format"] == view
    assert "rich_message_format" not in preview["message"]
    assert preview["message"].get("html") == (source if view == "rich" else None)
    assert "markdown" not in preview["message"]
    assert preview["message"].get("image") == (image if view == "plain" else None)
    assert preview["encoded_chunks"] == telegram_rich_message_chunks(source, "html")
    assert (len(preview["encoded_chunks"]) > 1) is long_html
    preview_service[3].assert_not_awaited()

    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] is True
    assert tested["preview"] == preview
    assert preview_service[3].await_count == 1
    sent = preview_service[3].await_args.args[0]
    assert sent.image == image
    assert sent.rich_message == source
    assert sent.rich_message_format == "html"


@pytest.mark.parametrize("source", [
    '<p>{{ overview }}</p>\n<ol start="{{ year }}"><li>row</li></ol>',
    '{% if year %}\n<p>{{ overview }}</p>\n<invalid></invalid>{% endif %}',
])
def test_transformed_html_diagnostics_only_identify_the_source_field(client, source):
    """
    渲染变量和展开条件分支都可能移动 HTML 位置，预览和试发均仅报告可确定的字段。

    :param source: 静态变体或实际渲染时出错的原始模板
    """
    request = _draft(format="rich", template={"rich_message": source},
                     context={"overrides": {"overview": "第一行\n第二行", "year": "unknown"}})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    receipt = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert receipt["accepted"] is False and receipt["preview"] == preview
    assert preview["valid"] is False
    diagnostic, = preview["errors"]
    assert diagnostic["field"] == "rich_message"
    assert diagnostic["line"] is None and diagnostic["column"] is None
    assert " 行" not in diagnostic["message"]


def test_html_preview_errors_keep_field_and_parser_location(client):
    """
    静态 HTML 按原始行号和 Unicode 字符列定位，即使源码使用 CRLF 并以换行结束。
    """
    request = _draft(
        format="rich",
        template={"title": "标题", "rich_message": "<b>第一行</b>\r\n<p>🎬坏</b>\r\n"},
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is False
    assert preview["errors"][0]["field"] == "rich_message"
    assert preview["errors"][0]["line"] == 2
    assert preview["errors"][0]["column"] == 6
    assert preview["message"] is None


@pytest.mark.parametrize("scene,source_label,record_id", [
    ("subscribeAdded", "当前订阅", "11"),
    ("subscribeComplete", "已完成订阅", "12"),
    ("downloadAdded", "下载历史", "13"),
    ("organizeSuccess", "成功整理历史", "14"),
])
def test_all_four_scenes_supply_bounded_options_and_real_context(client, preview_service, scene, source_label, record_id):
    """
    四场景均可分页选记录，并按主键通过现有查询服务构建公开上下文。
    """
    description_response = client.get(f"/system/notification/template/{scene}/context")
    assert description_response.status_code == 200
    description = description_response.json()["data"]
    assert description["source_label"] == source_label
    assert "sources" not in description and "default_context" not in description
    assert set(description["defaults"]) <= {"title", "text", "rich_message"}
    assert "variable_values" not in description
    assert description["variables"] == []
    assert description["default_record"]["id"] == record_id
    query = preview_service[1] if scene.startswith("subscribe") else preview_service[2]
    assert query.list_template_records.await_args.kwargs == {
        "completed" if scene.startswith("subscribe") else "transfer": scene in {"subscribeComplete", "organizeSuccess"},
        "page": 1, "count": 1, "media_type": None, "keyword": None, "latest_only": True,
    }
    options_response = client.get(f"/system/notification/template/{scene}/context/options?page=2&count=5")
    assert options_response.status_code == 200
    page = options_response.json()["data"]
    assert "source_id" not in page
    assert page["items"][0] == description["default_record"]
    assert page["items"][0]["id"] == record_id
    assert page["page"] == 2 and page["count"] == 5 and page["total"] == 1
    request = _draft(template_type=scene, context={"record_id": record_id})
    preview_response = client.post("/system/notification/template/preview", json=request)
    assert preview_response.status_code == 200
    data = preview_response.json()["data"]
    assert data["valid"] is True
    variables = set(data["variables"])
    assert "title_year" in variables
    assert data["variable_values"]["title_year"]
    assert all(isinstance(path, str) for path in data["variables"])
    assert not ({"userid", "channel", "note", "path", "cookie"} & variables)
    if scene == "downloadAdded":
        assert data["variable_values"]["username"] == "保密身份"
    preview_service[3].assert_not_awaited()
    test_response = client.post("/system/notification/template/test", json={**request, "target": "all"})
    assert test_response.status_code == 200
    assert test_response.json()["data"] == {"accepted": True, "preview": data}
    preview_service[3].assert_awaited_once()
    if output_directory := os.environ.get("MOVIEPILOT_TEMPLATE_FIXTURE_DIR"):
        output = Path(output_directory)
        output.mkdir(parents=True, exist_ok=True)
        artifact = {
            "request": request,
            "responses": {
                "context": description_response.json(), "options": options_response.json(),
                "preview": preview_response.json(), "test": test_response.json(),
            },
        }
        (output / f"context-{scene}.json").write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("scene", ["subscribeAdded", "subscribeComplete", "downloadAdded", "organizeSuccess"])
def test_context_without_records_omits_default_and_allows_public_overrides(client, preview_service, scene):
    """
    固定来源无记录时不伪造默认选项，公开覆盖值仍可独立预览。
    """
    for query in preview_service[1:3]:
        query.list_template_records.side_effect = None
        query.list_template_records.return_value = ([], 0)
    description = client.get(f"/system/notification/template/{scene}/context").json()["data"]
    assert "default_record" not in description
    assert description["source_label"]
    assert description["variables"] == []
    options = client.get(f"/system/notification/template/{scene}/context/options").json()["data"]
    assert options == {"items": [], "page": 1, "count": 20, "total": 0}
    preview = client.post("/system/notification/template/preview", json=_draft(template_type=scene)).json()["data"]
    assert preview["valid"] is True and preview["message"]["title"] == "电影 (2026)"
    preview_service[3].assert_not_awaited()


@pytest.mark.parametrize("record_id", ["7", 7])
@pytest.mark.parametrize("scene,getter,expected", [
    ("subscribeAdded", "get_public", "当前"), ("subscribeComplete", "get_history_public", "完成"),
    ("downloadAdded", "get_download", "下载"), ("organizeSuccess", "get_transfer", "整理"),
])
def test_scene_alone_selects_record_when_all_sources_share_primary_key(
    client, preview_service, record_id, scene, getter, expected,
):
    """
    四种来源主键相同时，仅按通知场景读取对应记录，字符串和整数主键均可用。
    """
    subscriptions, history = preview_service[1:3]
    subscriptions.get_public.return_value = Subscribe(id=7, name="当前")
    subscriptions.get_history_public.return_value = Subscribe(id=7, name="完成")
    history.get_download.return_value = DownloadHistory(id=7, title="下载")
    history.get_transfer.return_value = TransferHistory(id=7, title="整理", status=True)
    response = client.post("/system/notification/template/preview", json=_draft(
        template_type=scene, context={"record_id": record_id},
    ))
    assert response.status_code == 200
    assert response.json()["data"]["message"]["title"] == expected
    for query, name in ((subscriptions, "get_public"), (subscriptions, "get_history_public"),
                        (history, "get_download"), (history, "get_transfer")):
        method = getattr(query, name)
        if name == getter:
            method.assert_awaited_once_with(7)
        else:
            method.assert_not_awaited()
    preview_service[3].assert_not_awaited()


def test_removed_source_field_is_rejected_before_record_lookup(client, preview_service):
    """
    旧来源字段不再属于预览或试发输入，不能通过覆盖值或记录选择绕回旧合同。
    """
    for route in ("preview", "test"):
        request = _draft(context={"source_id": "download_history", "record_id": "13"})
        if route == "test":
            request["target"] = "all"
        response = client.post(f"/system/notification/template/{route}", json=request)
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "context", "source_id"]
    preview_service[2].get_download.assert_not_awaited()
    preview_service[3].assert_not_awaited()


def test_template_openapi_uses_shared_record_option_without_source_models(client):
    """
    默认记录与列表选项复用同一 Schema，公开接口不再声明来源参数或已删除模型。
    """
    schema = client.app.openapi()
    models = schema["components"]["schemas"]
    assert "TemplateContextDefault" not in models and "TemplateContextSource" not in models
    description = models["TemplateContextDescription"]["properties"]
    assert description["default_record"]["anyOf"][0] == {"$ref": "#/components/schemas/TemplateContextOption"}
    assert "sources" not in description and "default_context" not in description
    assert description["source_label"]["type"] == "string"
    assert "source_id" not in models["TemplateContextSelection"]["properties"]
    assert "source_id" not in models["TemplateContextOptions"]["properties"]
    options = schema["paths"]["/system/notification/template/{template_type}/context/options"]["get"]
    assert "source_id" not in {parameter["name"] for parameter in options["parameters"]}


def test_options_bounds_and_missing_or_failed_record(client, preview_service):
    """
    选择器限制数据库窗口，已删除记录及失败整理不能充当成功通知上下文。
    """
    assert client.get("/system/notification/template/downloadAdded/context/options?count=101").status_code == 422
    preview_service[2].get_download.return_value = None
    response = client.post("/system/notification/template/preview", json=_draft(
        context={"record_id": "99"},
    ))
    assert response.status_code == 400
    preview_service[2].get_transfer.return_value = TransferHistory(id=14, title="失败", status=False)
    assert client.post("/system/notification/template/preview", json=_draft(
        template_type="organizeSuccess", context={"record_id": "14"},
    )).status_code == 400


def test_explicit_test_sends_current_draft_and_never_copies_record_identity(client, preview_service):
    """
    试发只发送当前草稿，记录中的账号和渠道不进入投递消息。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="下载", type="电视剧", username="下载人", userid="用户标识", channel="telegram",
        date="2026-04-01 17:23:04", torrent_name="Show.S02E01-E12", seasons="S02", episodes="E03-E05",
    )
    request = _draft(target="all", context={"record_id": "13"}, template={
        "title": "{{ title_year }}", "text": "{{ username }} {{ current_time }} {{ download_episodes }}",
    })
    result = client.post("/system/notification/template/test", json=request).json()["data"]
    assert result["accepted"] is True
    values = result["preview"]["variable_values"]
    assert values["episode"] == "1-12" and {"channel", "userid"}.isdisjoint(values)
    assert values["season_episode"] == "S02E01-E12"
    sent = preview_service[3].await_args.args[0]
    assert sent.title == "下载" and sent.text == "下载人 2026-04-01 17:23:04 E03-E05"
    assert sent.ctype == ContentType.DownloadAdded
    assert sent.userid is None and sent.username is None and sent.channel is None


def test_all_template_routes_require_superuser(client):
    """
    未获得管理员授权时，来源查询、预览和试发均拒绝。
    """
    def denied():
        """
        模拟真实管理员鉴权依赖对普通用户的拒绝。
        """
        raise HTTPException(status_code=403, detail="权限不足")

    client.app.dependency_overrides[get_current_active_superuser_async] = denied
    for suffix in ("context", "context/options"):
        assert client.get(f"/system/notification/template/downloadAdded/{suffix}").status_code == 403
    assert client.post("/system/notification/template/preview", json=_draft()).status_code == 403
    assert client.post("/system/notification/template/test", json=_draft(target="all")).status_code == 403


@pytest.fixture
def saved_settings(monkeypatch):
    """
    用事务回调模拟持久化端口，复用正式配置规范化和设置修订逻辑。
    """
    state = {"value": {"subscribeAdded": {"title": "保留"}}}
    repository = Mock()
    repository.get.side_effect = lambda _key: deepcopy(state["value"])

    def mutate(key, callback):
        """
        只在回调成功后提交完整配置值，异常保留旧状态。
        """
        result, value = callback(None, deepcopy(state["value"]))
        state["value"] = deepcopy(value)
        return result

    repository.update_atomically.side_effect = mutate
    executor = SimpleNamespace(run=AsyncMock(side_effect=lambda operation: operation()))
    config = SystemConfigService(repository=repository, async_executor=executor)
    publish = AsyncMock()
    service = SystemSettingsService(Mock(), config, publish)
    monkeypatch.setattr(settings, "_settings_service", lambda _runtime: service)
    monkeypatch.setattr(settings, "get_configured_system_config", lambda: config)
    monkeypatch.setattr(system, "get_configured_system_config", lambda: config)
    runtime_settings = Mock()
    runtime_settings.contains.return_value = False
    monkeypatch.setattr(settings, "get_runtime_settings", lambda: runtime_settings)
    return state, service, publish


@pytest.mark.asyncio
async def test_template_save_returns_its_own_committed_revision(saved_settings):
    """
    首次提交发布事件期间允许另一个会话保存，两个回执分别对应各自的提交。
    """
    state, service, publish = saved_settings
    first = {"downloadAdded": {"title": "第一笔"}}
    second = {"downloadAdded": {"title": "第二笔"}}
    second_receipt = {}

    async def interleave(key, value):
        """
        在第一笔提交与返回之间执行具有正确修订号的第二笔写入。
        """
        if value == first:
            second_receipt.update(await service.update(
                setting_key=key, value=second, expected_revision=build_setting_revision(first),
            ))

    publish.side_effect = interleave
    first_receipt = await service.update(
        setting_key="NotificationTemplates", value=first, expected_revision=build_setting_revision(state["value"]),
    )
    assert (first_receipt["saved_value"], first_receipt["revision"]) == (first, build_setting_revision(first))
    assert (second_receipt["saved_value"], second_receipt["revision"]) == (second, build_setting_revision(second))
    assert state["value"] == second


def test_editor_uses_torrent_defaults_and_inferred_episodes(client, preview_service):
    """
    下载预览和试发使用正式种子默认值，保留历史分类、解析季集和手填优先级。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, type="电视剧", title="Show", torrent_name="Show.S02E03.1080p", media_category="美剧",
    )
    request = _draft(template={}, context={"record_id": 13})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    values = preview["variable_values"]
    assert values["category"] == "美剧" and values["season_episode"] == "S02E03"
    preview_service[4].assert_not_awaited()
    assert values["videoFormat"] == "1080p"
    assert {"videoFormat", "episode"} <= set(preview["variables"])
    assert {"videoCodec", "videoBit", "releaseGroup", "webSource"}.isdisjoint(preview["variables"])
    torrent = values["__torrentinfo__"]
    assert values["seeders"] == torrent["seeders"] == values["size"] == torrent["size"] == 0
    assert values["hit_and_run"] == "否" and torrent["hit_and_run"] is False
    assert values["volume_factor"] == torrent["volume_factor"] == "未知"
    assert values["labels"] == "" and torrent["labels"] == []
    assert {"seeders", "__torrentinfo__.hit_and_run", "size"} <= set(preview["variables"])
    assert {"site_cookie", "enclosure", "search_resource_id"}.isdisjoint(torrent)
    assert "Hit&Run：否" in preview["message"]["text"]
    request["context"]["overrides"] = {"seeders": 8, "hit_and_run": "是"}
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    sent = preview_service[3].await_args.args[0]
    assert tested["accepted"] and sent.text == tested["preview"]["message"]["text"]
    assert "做种数：8" in sent.text and "Hit&Run：是" in sent.text


@pytest.mark.parametrize(("season", "source", "group"), [(0, "Show.S02E03.mkv", "special"), (2, None, None)])
def test_transfer_preview_uses_recorded_numbering_for_episode_details(
    client, preview_service, season, source, group,
) -> None:
    """
    以整理后的季集号查询特别篇或常规季，文件名冲突和旧记录缺少文件名时都匹配正式模板。
    """
    from app.schemas.tmdb import TmdbEpisode

    record = TransferHistory(
        id=14, title="剧集", type="电视剧", media_source="themoviedb", media_id="42", seasons=f"S{season:02d}",
        episodes="E02", episode_group=group, src_fileitem={"name": source, "extension": "mkv"} if source else None,
    )
    preview_service[2].get_transfer.return_value = record
    lookup = preview_service[5]
    lookup.return_value = [TmdbEpisode(episode_number=1, name="首集"),
                           TmdbEpisode(episode_number=2, name="重逢", air_date="2026-05-01")]
    request = _draft(template_type="organizeSuccess", context={"record_id": 14}, template={
        "title": "{{ season_episode }} {{ episode_title }}",
        "text": "{{ episode_date }} / {{ total_episodes }} / {{ __episodes_info__[0].name }}",
    })
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    lookup.assert_awaited_once_with(tmdbid=42, season=season, episode_group=group)
    assert preview["message"]["title"] == f"S{season:02d} E02 重逢"
    assert preview["variable_values"]["__meta__"]["begin_season"] == season
    assert preview["variable_values"]["episode"] == "2"
    assert preview["message"]["text"] == "2026-05-01 / 2 / 首集"
    assert "fileExt" not in preview["variable_values"]
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"] == preview
    assert preview_service[3].await_args.args[0].text == preview["message"]["text"]


@pytest.mark.parametrize("episodes,expected", [
    ("E02-E04", "S01 E02-E04"), ("E02-E02", "S01 E02"), ("E04-E02", "S01"), (None, "S01"),
])
def test_transfer_preview_formats_recorded_episode_bounds(client, preview_service, episodes, expected) -> None:
    """
    单条整理历史按首尾集号展示，重复边界折叠为单集，逆序或缺失时只显示季号。
    """
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="剧集", type="电视剧", seasons="S01", episodes=episodes,
    )
    request = _draft(template_type="organizeSuccess", context={"record_id": 14}, template={})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["message"]["title"] == f"剧集 {expected} 已入库"
    assert preview["variable_values"]["season_episode"] == expected


@pytest.mark.parametrize("large_text", [False, True])
def test_transfer_catalog_omits_oversized_season_but_keeps_field_limits(client, preview_service, large_text) -> None:
    """
    整季演职员或简介过大不影响扁平变量，直接使用超限根对象则拒绝该字段及试发。
    """
    from app.schemas.tmdb import TmdbEpisode, TmdbEpisodeCrew

    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="剧集", type="电视剧", media_source="themoviedb", media_id="42", seasons="S01", episodes="E02",
    )
    crew = [] if large_text else [TmdbEpisodeCrew(name="工作人员") for _ in range(20)]
    preview_service[5].return_value = [
        TmdbEpisode(episode_number=number, name=f"第{number}集", crew=crew, overview="文" * 3000 if large_text else None)
        for number in range(1, 51)
    ]
    request = _draft(template_type="organizeSuccess", context={"record_id": 14}, template={
        "title": "{{ title }} {{ season_episode }}", "text": "{{ episode_title }}/{{ total_episodes }}",
    })
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] and preview["message"]["title"] == "剧集 S01 E02"
    assert preview["message"]["text"] == "第2集/50"
    assert "__episodes_info__" not in preview["variables"] and "__episodes_info__" not in preview["variable_values"]
    assert preview["variable_values"]["__mediainfo__"]["title"] == "剧集"
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"] == preview
    assert preview_service[3].await_args.args[0].text == "第2集/50"
    request["template"]["text"] = "{{ __episodes_info__ | length }}"
    failed = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert not failed["accepted"] and failed["preview"]["errors"][0]["field"] == "text"
    assert failed["preview"]["message"] is None
    preview_service[3].assert_awaited_once()


def test_preview_renders_omitted_media_with_its_own_budget_and_manual_link(client, preview_service) -> None:
    """
    媒体摘要和原对象合计超限时，单字段仍能读完整对象、整数键和手填链接。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaType

    preview_service[1].get_public.return_value = Subscribe(
        id=11, name="剧集", type="电视剧", season=1, media_source="themoviedb", media_id="42",
    )
    media = MediaInfo(title="剧集", type=MediaType.TV, media_source="themoviedb", media_id="42",
                      overview="文" * 70000, season_years={1: "2026"})
    media.tmdb_info = {"original_language": "zh", "api_token": "credential"}
    preview_service[4].return_value = media
    link = "https://example.org/show"
    request = _draft(template_type="subscribeAdded", context={"record_id": 11, "overrides": {"detail_link": link}},
                     template={"title": "{{ __mediainfo__.season_years[1] }} {{ __mediainfo__.detail_link }} "
                                        "{{ __mediainfo__.tmdb_info.original_language }}",
                               "text": "{{ overview | length }}"})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["message"]["title"] == f"2026 {link} zh" and data["message"]["text"] == "70000"
    assert "__mediainfo__" not in data["variable_values"] and data["variable_values"]["detail_link"] == link
    assert media.season_years == {1: "2026"} and media.detail_link != link
    request["template"]["title"] = "{{ __mediainfo__.title }} {{ overview | length }}"
    invalid = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert not invalid["valid"] and invalid["errors"][0]["field"] == "title"


@pytest.mark.parametrize(("episodes", "numbers"), [
    ("E01、E03", [1, 3]), ("E01-E03、E05-E07", [1, 2, 3, 5, 6, 7]), ("E01、E10001", [1, 10001]),
])
def test_download_history_preserves_episode_gaps(client, preview_service, episodes, numbers) -> None:
    """
    种子名仅含季号时恢复离散选集，有明确资源范围时选集不覆盖资源本身。
    """
    record = DownloadHistory(id=13, type="电视剧", title="剧集", seasons="S01", episodes=episodes,
                             torrent_name="Show.S01.1080p")
    preview_service[2].get_download.return_value = record
    request = _draft(context={"record_id": 13}, template={
        "title": "{{ season_episode }}", "text": "{{ __meta__.episode_list | join(',') }} / {{ download_episodes }}",
    })
    data = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert data["preview"]["variable_values"]["__meta__"]["episode_list"] == numbers
    sent = preview_service[3].await_args.args[0]
    assert sent.title == f"S01{episodes}" and sent.text == f"{','.join(map(str, numbers))} / {episodes}"
    record.torrent_name = "Show.S01E02.1080p"
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["message"]["title"] == "S01E02"
    assert preview["message"]["text"] == f"2 / {episodes}"


@pytest.mark.parametrize("scene", ["downloadAdded", "organizeSuccess"])
@pytest.mark.parametrize("seasons,episodes", [
    ("S01-S10001", "E01"), ("S01", "E01-E10001"), ("S01", "E01-E6000、E6002-E11000"),
])
def test_history_rejects_ranges_before_expansion_or_lookup(
    client, preview_service, monkeypatch, scene, seasons, episodes,
) -> None:
    """
    季集区间按包含首尾计算，超限记录不能先分配列表或访问媒体源。
    """
    from app.domain.meta.metabase import MetaBase

    record = dict(id=1, title="剧集", type="电视剧", seasons=seasons, episodes=episodes,
                  media_source="themoviedb", media_id="42")
    preview_service[2].get_download.return_value = DownloadHistory(**record)
    preview_service[2].get_transfer.return_value = TransferHistory(**record)
    forbidden = Mock(side_effect=AssertionError("超限记录不可展开"))
    monkeypatch.setattr(MetaBase, "episode_list", property(forbidden))
    monkeypatch.setattr(MetaBase, "season_list", property(forbidden))
    request = _draft(template_type=scene, context={"record_id": 1})
    result = client.post("/system/notification/template/test", json={**request, "target": "all"})
    assert result.status_code == 400 and "季集区间" in result.json()["detail"]
    forbidden.assert_not_called()
    for boundary in preview_service[3:]:
        boundary.assert_not_awaited()


@pytest.mark.parametrize("tmdb_id", [None, 321])
def test_transfer_episode_lookup_requires_tmdb_identity_and_preserves_history_on_timeout(
    client, preview_service, tmdb_id,
) -> None:
    """
    非 TMDB 主键不能用作剧集查询标识，已识别的辅助标识可用，查询超时仍展示历史季集。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaType

    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="剧集", type="电视剧", media_source="douban", media_id="42", seasons="S01", episodes="E03",
    )
    preview_service[4].return_value = MediaInfo(
        title="剧集", type=MediaType.TV, media_source="douban", media_id="42", tmdb_id=tmdb_id,
    )
    lookup = preview_service[5]
    lookup.side_effect = TimeoutError()
    request = _draft(template_type="organizeSuccess", context={"record_id": 14}, template={})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] and data["message"]["title"] == "剧集 S01 E03 已入库"
    assert {"episode_title", "episode_date"}.isdisjoint(data["variable_values"])
    if tmdb_id:
        lookup.assert_awaited_once_with(tmdbid=tmdb_id, season=1, episode_group=None)
    else:
        lookup.assert_not_awaited()


@pytest.mark.parametrize("files,count", [(["a", "b", "c"], 3), (None, 0)])
def test_transfer_preview_uses_file_list_and_falls_back_for_empty_markup(client, preview_service, files, count):
    """
    整理目录优先采用清单文件数，缺少统计时使用正式模型默认值，空富文本回退普通正文和系统图片。
    """
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, type="电影", title="电影", image="https://fixture.example/image.jpg",
        files=files, src_fileitem={"type": "dir", "name": "BDMV"},
    )
    request = _draft(
        template_type="organizeSuccess", format="rich", context={"record_id": 14},
        template={"rich_message": "<b>&nbsp;</b>"},
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] and preview["message"]["format"] == "plain"
    assert preview["encoded_chunks"] == [] and preview["message"]["image"].endswith("image.jpg")
    values = preview["variable_values"]
    assert values["file_count"] == values["__transferinfo__"]["file_count"] == count
    assert values["total_size"] == "0.0B" and values["__transferinfo__"]["total_size"] == 0
    assert f"共{count}个文件，大小：0.0B" in preview["message"]["text"]


@pytest.mark.parametrize("address", [{}, {"path": None, "storage": None}, {"path": "", "storage": ""}])
def test_transfer_preview_and_test_project_stored_file_items(client, preview_service, address) -> None:
    """
    历史文件项与正式整理共用字段排除规则，试发可读取路径和源清单，不复制下载凭据。
    """
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, type="电影", title="电影", src="/source", dest="/dest", dest_storage="cloud",
        files=["/source/a.mkv"], src_fileitem={**address, "type": "dir", "pickcode": "credential",
                                            "children": [{"path": "/source/a.mkv", "url": "credential"}]},
        dest_fileitem={**address, "thumbnail": "credential"},
    )
    request = _draft(template_type="organizeSuccess", context={"record_id": 14}, template={
        "title": "整理", "text": "{% set info = __transferinfo__ %}{{ info.fileitem.path }} "
        "{{ info.target_item.uri }} {{ info.file_list[0] }} {{ info.fileitem.children[0].path }}",
    })
    data = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert data["accepted"] and "credential" not in str(data)
    assert "__transferinfo__.target_item.uri" in data["preview"]["variables"]
    assert preview_service[3].await_args.args[0].text == "/source cloud:/dest /source/a.mkv /source/a.mkv"


@pytest.mark.parametrize("value", [None, {}, {
    "subscribeAdded": {"title": "保留其他场景"}, "downloadAdded": {"text": "已保存正文"},
}])
def test_context_initializes_full_configuration_from_one_read(client, preview_service, monkeypatch, value):
    """
    初始化一次读取完整配置并生成对应修订，保留未配置空值和其他场景，不自动预览或投递。
    """
    config = Mock()
    config.get.return_value = deepcopy(value)
    monkeypatch.setattr(system, "get_configured_system_config", lambda: config)
    response = client.get("/system/notification/template/downloadAdded/context")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["configuration"] == {"value": value, "revision": build_setting_revision(value)}
    assert data["default_record"] == {"id": "13", "label": "下载", "media_type": "音乐"}
    config.get.assert_called_once_with(SystemConfigKey.NotificationTemplates)
    preview_service[2].get_download.assert_not_awaited()
    preview_service[3].assert_not_awaited()


def test_save_reuses_revision_and_rejects_stale_or_unguarded_writes(client, saved_settings):
    """
    一次保存整份映射保留其他场景，两个管理员的旧修订不能覆盖新配置。
    """
    state, _, publish = saved_settings
    data = client.get("/system/setting/NotificationTemplates").json()["data"]
    initialization = client.get("/system/notification/template/downloadAdded/context").json()["data"]
    assert data == {"value": state["value"]}
    assert initialization["configuration"] == {"value": data["value"], "revision": build_setting_revision(data["value"])}
    revision = initialization["configuration"]["revision"]
    changed = {**data["value"], "downloadAdded": {"text": "自定义"}}
    response = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}", json=changed)
    assert response.json()["success"] is True
    assert state["value"] == changed
    publish.assert_awaited_once_with("NotificationTemplates", changed)
    assert client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}", json={}).status_code == 409
    assert client.post("/system/setting/NotificationTemplates", json={}).json()["success"] is False
    generic = client.post("/system/settings", json={"setting_key": "NotificationTemplates", "value": {}})
    assert generic.json()["success"] is False
    assert state["value"] == changed
    assert publish.await_count == 1


@pytest.mark.parametrize("invalid", [
    None, [], [None],
    {"unknown": {}}, {"downloadAdded": "{'text': 'legacy'}"}, {"downloadAdded": {"image": "bad"}},
    {"downloadAdded": {"text": None}}, {"downloadAdded": {"text": "{% if %}"}},
    {"downloadAdded": {"title": "", "text": "", "rich_message": ""}},
    {"downloadAdded": {"title": " ", "text": "\n", "rich_message": "\t"}},
    {"subscribeAdded": {"title": ""}},
    {"downloadAdded": {"rich_message": "<b>正文</b>", "rich_message_format": "markdown"}},
    {"downloadAdded": {"rich_message_format": "markdown"}},
    {"downloadAdded": {"rich_message_format": None}},
    {"downloadAdded": {"rich_message_format": "html"}},
])
def test_save_independently_validates_full_map_on_both_entrypoints(client, saved_settings, invalid):
    """
    旧设置路径和通用设置路径均重做结构及语法校验，失败不提交也不发布。
    """
    state, _, publish = saved_settings
    before = deepcopy(state["value"])
    revision = build_setting_revision(before)
    response = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}", json=invalid)
    assert response.json()["success"] is False
    generic = client.post("/system/settings", json={
        "setting_key": "NotificationTemplates", "value": invalid, "expected_revision": revision,
    })
    assert generic.json()["success"] is False
    assert state["value"] == before
    publish.assert_not_awaited()


@pytest.mark.parametrize("view", ["plain", "rich"])
@pytest.mark.parametrize("plain_fields", [{"title": "", "text": ""}, {"title": " ", "text": "\n"}])
def test_rich_only_draft_is_rejected_by_save_preview_and_test(
    client, preview_service, saved_settings, view, plain_fields,
):
    """
    公共模板必须保留普通渠道文字，保存、两种预览视图及全渠道试发遵守同一规则。
    """
    state, _, publish = saved_settings
    template = {**plain_fields, "rich_message": "<b>{{ title_year }}</b>"}
    revision = build_setting_revision(state["value"])
    for path, body in (
        (f"/system/setting/NotificationTemplates?expected_revision={revision}", {"downloadAdded": template}),
        ("/system/settings", {
            "setting_key": "NotificationTemplates", "value": {"downloadAdded": template},
            "expected_revision": revision,
        }),
    ):
        assert client.post(path, json=body).json()["success"] is False
    for route in ("preview", "test"):
        request = _draft(format=view, template=template)
        if route == "test":
            request["target"] = "all"
        response = client.post(f"/system/notification/template/{route}", json=request)
        assert response.status_code == 200
        data = response.json()["data"]
        preview = data["preview"] if route == "test" else data
        assert preview["valid"] is False and preview["message"] is None
        assert preview["errors"][0]["field"] == "text"
        assert preview["variable_values"] == request["context"]["overrides"]
        if route == "test":
            assert data["accepted"] is False
    assert state["value"] == {"subscribeAdded": {"title": "保留"}}
    publish.assert_not_awaited()
    preview_service[3].assert_not_awaited()


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("fields,normalized", [
    ({"rich_message": "<b>正文</b>"}, {"rich_message": "<b>正文</b>"}),
    ({"rich_message": ""}, {"rich_message": ""}),
    ({"title": "定制"}, {"title": "定制"}),
])
def test_save_normalizes_html_only_for_explicit_custom_rich(client, saved_settings, generic, fields, normalized, monkeypatch):
    """
    两个保存入口只保留三字段；空串保留清空语义，不新增内部格式配置。
    """
    from app.application.messaging.template import render

    validate = Mock(wraps=render.validate_templates)
    monkeypatch.setattr(render, "validate_templates", validate)
    state, _, publish = saved_settings
    value = {**state["value"], "downloadAdded": fields}
    revision = build_setting_revision(state["value"])
    if generic:
        response = client.post("/system/settings", json={
            "setting_key": "NotificationTemplates", "value": value, "expected_revision": revision,
        })
    else:
        response = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}", json=value)
    assert response.json()["success"] is True
    assert state["value"]["downloadAdded"] == normalized
    assert state["value"]["subscribeAdded"] == {"title": "保留"}
    publish.assert_awaited_once_with("NotificationTemplates", state["value"])
    validate.assert_called_once_with(value)


@pytest.mark.parametrize("fields", [
    {"title": "保留标题", "text": "", "rich_message": ""},
    {"rich_message": "<b>正文</b>"},
])
def test_stored_templates_are_preserved_on_all_public_reads(client, saved_settings, fields):
    """
    配置读取、修订与正式通知使用同一份三字段配置，不改变缺省和显式空串。
    """
    from app.application.messaging.message import MessageTemplateHelper
    from app.schemas.message import Message

    state, service, publish = saved_settings
    state["value"]["downloadAdded"] = fields
    original = deepcopy(state["value"])
    context = client.get("/system/notification/template/downloadAdded/context").json()["data"]
    assert context["configuration"] == {"value": original, "revision": build_setting_revision(original)}
    assert client.get("/system/setting/NotificationTemplates").json()["data"]["value"] == original
    description = service.describe(setting_key="NotificationTemplates")
    assert description["value"] == original
    assert description["revision"] == build_setting_revision(original)
    queried = service.query(setting_key="NotificationTemplates")["settings"][0]
    assert queried["value"] == original
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.application.messaging.message.get_configured_system_config", lambda: service._system_config)
        selected = MessageTemplateHelper._get_template(Message(ctype=ContentType.DownloadAdded))
    assert selected.model_dump(exclude_unset=True) == fields
    assert state["value"] == original
    publish.assert_not_awaited()


def test_merging_another_scene_preserves_current_templates(client, saved_settings):
    """
    合并保存只更新指定场景，其他场景的标题、空正文和富文本保持原值。
    """
    state, _, publish = saved_settings
    state["value"]["downloadAdded"] = {"title": "保留标题", "text": "", "rich_message": "<b>已有正文</b>"}
    original = deepcopy(state["value"])
    response = client.post("/system/settings", json={
        "setting_key": "NotificationTemplates", "operation": "merge_dict",
        "expected_revision": build_setting_revision(original), "value": {"subscribeAdded": {"title": "修改"}},
    }).json()
    assert response["success"] is True
    assert state["value"] == {**original, "subscribeAdded": {"title": "修改"}}
    assert response["data"]["previous_value"] == original
    assert response["data"]["saved_value"] == state["value"]
    publish.assert_awaited_once_with("NotificationTemplates", state["value"])


def test_resaving_unchanged_templates_keeps_revision_and_skips_event(client, saved_settings):
    """
    原样保存合法三字段配置不改变修订，也不重复发布配置事件。
    """
    state, _, publish = saved_settings
    state["value"]["downloadAdded"] = {"rich_message": "<b>正文</b>"}
    original = deepcopy(state["value"])
    revision = build_setting_revision(original)
    result = client.post(f"/system/setting/NotificationTemplates?expected_revision={revision}", json=original).json()
    assert result["success"] is True
    assert result["data"]["revision"] == revision
    assert result["data"]["changed"] is False
    assert state["value"] == original
    publish.assert_not_awaited()


def test_direct_configuration_writes_cannot_skip_validation(saved_settings):
    """
    同步、异步和原子配置写入都经过同一内容契约校验。
    """
    _, service, _ = saved_settings
    config = service._system_config
    with pytest.raises(ValueError):
        config.set(SystemConfigKey.NotificationTemplates, {"downloadAdded": {"link": "bad"}})
    with pytest.raises(ValueError):
        asyncio.run(config.async_set(SystemConfigKey.NotificationTemplates, {"downloadAdded": {"text": "{% if %}"}}))
    with pytest.raises(ValueError):
        config.update_atomically(SystemConfigKey.NotificationTemplates, lambda _current: (None, {"bad": {}}))


@pytest.mark.parametrize("media_type", [None, "电影", "电视剧", "音乐"])
@pytest.mark.parametrize("scene", ["subscribeAdded", "subscribeComplete", "downloadAdded", "organizeSuccess"])
def test_context_search_forwards_keyword_and_window(client, preview_service, scene, media_type):
    """
    全部来源的媒体筛选、关键词与分页传入数据库去重用例，省略类型表示全部。
    """
    params = {"query": "标题", "page": 3, "count": 2}
    if media_type is not None:
        params["media_type"] = media_type
    response = client.get(
        f"/system/notification/template/{scene}/context/options", params=params,
    )
    assert response.status_code == 200
    query = preview_service[1] if scene.startswith("subscribe") else preview_service[2]
    kwargs = query.list_template_records.await_args.kwargs
    assert kwargs["page"] == 3 and kwargs["count"] == 2
    assert kwargs["keyword"] == "标题" and kwargs["media_type"] == media_type
    assert kwargs["completed" if scene.startswith("subscribe") else "transfer"] == (
        scene in {"subscribeComplete", "organizeSuccess"}
    )
    assert "source_id" not in response.json()["data"]
    assert client.get(f"/system/notification/template/{scene}/context/options?media_type=all").status_code == 422


def test_options_only_projects_record_labels(client, preview_service, monkeypatch):
    """
    有媒体标题时用已有摘要生成候选标签，避免解析种子名和投影完整上下文。
    """
    from app.application.messaging.template import preview

    build = Mock(side_effect=AssertionError("仅详细预览需要完整上下文"))
    recognize = Mock(side_effect=AssertionError("已有标题时无需解析种子名"))
    monkeypatch.setattr(preview, "_record_context", build)
    monkeypatch.setattr(preview, "MetaVideo", recognize)
    preview_service[2].list_template_records.side_effect = None
    preview_service[2].list_template_records.return_value = ([
        DownloadHistory(id=13, title="示例", type="电视剧", year="2026", torrent_name="Example.S01E01"),
        DownloadHistory(id=14, title="专辑:现场", type="音乐", year="2025"),
    ], 2)
    result = client.get("/system/notification/template/downloadAdded/context/options").json()
    assert result["data"]["items"] == [
        {"id": "13", "label": "示例 (2026)", "media_type": "电视剧"},
        {"id": "14", "label": "专辑：现场 (2025)", "media_type": "音乐"},
    ]
    build.assert_not_called()
    recognize.assert_not_called()


@pytest.mark.parametrize("view,rich_source", [
    ("plain", None),
    ("plain", ""), ("rich", ""),
    ("plain", " \n "), ("rich", " \n "),
    ("plain", "{% if title_year %} \n {% endif %}"), ("rich", "{% if title_year %} \n {% endif %}"),
])
def test_plain_preview_and_empty_rich_fallback_keep_system_image(
    client, preview_service, view, rich_source, telegram_client,
):
    """
    普通草稿及空串、空白或条件空输出的富文回到普通图文分支，预览和试发保留系统单图。
    """
    from app.schemas.message import Message

    template = {"title": "标题", "text": "普通正文"}
    if rich_source is not None:
        template["rich_message"] = rich_source
    request = _draft(
        format=view, template=template,
        context={"record_id": "13"},
    )
    image = "https://fixture.example/system-cover.jpg"
    preview_service[2].get_download.return_value = DownloadHistory(id=13, title="下载", image=image)
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is True
    assert data["message"]["format"] == "plain"
    assert data["message"]["text"] == "普通正文"
    assert data["message"]["image"] == image
    assert data["encoded_chunks"] == []
    assert bool(data.get("fallback_reason")) is (view == "rich")
    request["target"] = "all"
    assert client.post("/system/notification/template/test", json=request).json()["data"]["accepted"] is True
    sent = preview_service[3].await_args.args[0]
    source, rich_message_format, fallback = TelegramTemplateFormat().rich_payload(sent)
    assert source is None and fallback is None
    assert sent.image == image
    delivery = telegram_client.send_msg(
        title=sent.title, text=sent.text, image=sent.image,
        rich_message=source, rich_message_format=rich_message_format,
    )
    assert delivery["success"] is True
    telegram_client._Telegram__process_image.assert_called_once_with(image)
    telegram_client._api.send_photo.assert_called_once()
    assert telegram_client._api.send_photo.call_args.kwargs["photo"] == b"cover"
    telegram_client._api.send_rich_message.assert_not_called()
    assert TelegramTemplateFormat().rich_payload(Message(title="标题", text="普通正文", rich_message=" "))[0] is None


def test_empty_encoded_rich_draft_is_not_accepted(client, preview_service, monkeypatch):
    """
    编码接口返回零分段时，预览和试发不能将原始非空 HTML 当作可发送内容。
    """
    formatter = preview_service[0]._formatter
    monkeypatch.setattr(formatter, "encode", lambda _source, _format: [])
    request = _draft(format="rich", template={"title": "标题", "text": "正文", "rich_message": "<b>富文</b>"})
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is False
    assert data["errors"][0]["field"] == "rich_message"
    assert data["variable_values"] == request["context"]["overrides"]
    request["target"] = "all"
    assert client.post("/system/notification/template/test", json=request).json()["data"]["accepted"] is False
    preview_service[3].assert_not_awaited()


def test_record_preview_keeps_safe_object_paths_and_variable_catalog(client, preview_service):
    """
    下载预览提供媒体与种子属性，不复制下载目录、记录备注或模型方法。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="电影", year="2026", type="电影", torrent_site="站点",
        torrent_name="Movie.2026.1080p", path="/private/movie", note={"cookie": "credential"},
    )
    request = _draft(
        template={"title": "{{ __mediainfo__.title_year }}", "text": "{{ __torrentinfo__.site_name }} {{ __meta__.resource_term }}"},
        context={"record_id": "13"},
    )
    data = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is True
    assert data["message"]["title"] == "电影 (2026)"
    assert data["message"]["text"] == "站点 1080p"
    paths = set(data["variables"])
    assert all(isinstance(path, str) for path in data["variables"])
    assert {"__mediainfo__.title_year", "__torrentinfo__.site_name", "__meta__.resource_term"} <= paths
    assert {"path", "note", "__torrentinfo__.site_cookie", "__mediainfo__.to_dict"}.isdisjoint(paths)
    assert "credential" not in str(data) and "/private" not in str(data)
    values = data["variable_values"]
    assert values["__mediainfo__"]["title_year"] == data["message"]["title"]
    assert values["__torrentinfo__"]["site_name"] == "站点"
    assert values["__meta__"]["resource_term"] == "1080p"
    preview_service[2].get_download.assert_awaited_once_with(13)
    preview_service[3].assert_not_awaited()
    request["template"]["text"] = "{{ __mediainfo__.to_dict() }}"
    invalid = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert invalid["valid"] is False
    assert invalid["variable_values"] == values


@pytest.mark.parametrize("with_record", [False, True])
def test_variable_values_include_overrides_and_preserve_json_values(client, preview_service, with_record):
    """
    悬浮快照使用渲染时合并后的覆盖值，保留空值、假值、零、空串和数组，不重复读取记录。
    """
    overrides = {
        "title_year": "覆盖标题", "season_fmt": "S02", "file_count": 0,
        "audio_lossless": False, "overview": None, "description": "", "artists": ["歌手", "另一位"],
    }
    context = {"overrides": overrides}
    if with_record:
        context.update(record_id="13")
    data = client.post("/system/notification/template/preview", json=_draft(
        context=context, template={"title": "{{ title_year }}", "text": "{{ season_fmt }}"},
    )).json()["data"]
    assert data["valid"] is True
    assert data["message"]["title"] == overrides["title_year"]
    assert data["message"]["text"] == overrides["season_fmt"]
    assert {key: data["variable_values"][key] for key in overrides} == overrides
    assert set(overrides) - {"overview"} <= set(data["variables"])
    assert {"overview", "unprovided"}.isdisjoint(data["variables"])
    if with_record:
        preview_service[2].get_download.assert_awaited_once_with(13)
    else:
        assert data["variable_values"] == overrides
        preview_service[2].get_download.assert_not_awaited()
    preview_service[3].assert_not_awaited()


@pytest.mark.parametrize("episodes", [None, "E01-E10"])
@pytest.mark.parametrize("torrent_name", [None, "Example.S01-S03.1080p"])
def test_download_preview_preserves_recorded_season_range(client, preview_service, episodes, torrent_name):
    """
    历史记录保留的多季范围应与正式事件上下文一致，不被首季数值覆盖。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="剧集", type="电视剧", seasons="S01-S03", episodes=episodes,
        torrent_name=torrent_name,
    )
    request = _draft(
        template={"title": "{{ season_episode }}", "text": "正文"},
        context={"record_id": "13"},
    )
    response = client.post("/system/notification/template/preview", json=request)
    data = response.json()["data"]
    assert data["valid"] is True
    assert data["message"]["title"] == f"S01-S03{episodes or ''}"
    assert data["variable_values"]["season_episode"] == f"S01-S03{episodes or ''}"
    assert data["variable_values"]["season_fmt"] == "S01-S03"
    request["template"] = {}
    default = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert default["valid"] is True
    assert "S01-S03" in default["message"]["title"]


@pytest.mark.parametrize(("scene", "body", "expected"), [
    ("subscribeAdded", "{{ username }} {{ __meta__.season }} {{ msgstr|default('新增') }}", "用户 S02 新增"),
    ("subscribeComplete", "{{ username }} {{ __meta__.season }} {{ msgstr }}", "用户 S02 洗版"),
    ("downloadAdded", "{{ username }} {{ current_time }} {{ download_episodes }} {{ site_name }} "
                      "{{ torrent_title }} {{ description }} {{ __torrentinfo__.description }}",
     "用户 2026-04-01 17:23:04 E03 站点 Show.S02E03 推荐 推荐"),
    ("organizeSuccess", "{{ current_time }} {{ transfer_type }} {{ file_count }} {{ total_size }} "
                        "{{ __transferinfo__.fileitem.name }} {{ __transferinfo__.total_size }}",
     "2026-04-01 17:23:04 复制 1 0.0B Show.S02E03 0"),
])
def test_same_facts_match_delivery_preview_and_test(client, preview_service, monkeypatch, scene, body, expected):
    """
    从业务链冻结通知，与相同数据的历史预览及试发比较标题、正文和对象展示规则。
    """
    from datetime import datetime

    from app.application.messaging.message import MessageTemplateHelper, TemplateHelper
    from app.application.subscription.contract import SubscriptionSnapshot
    from app.chain.download.processing import DownloadProcessingOwner
    from app.chain.subscribe.notify import SubscribeNotificationOwner
    from app.chain.transfer.facade import TransferChain
    from app.domain.context import MediaInfo, TorrentInfo
    from app.domain.meta.metavideo import MetaVideo
    from app.schemas.file import FileItem
    from app.schemas.message import Message
    from app.schemas.notification import NotificationTemplate
    from app.schemas.transfer import TransferInfo
    from app.schemas.types import MediaType

    now = datetime(2026, 4, 1, 17, 23, 4)
    date = "2026-04-01 17:23:04"
    media = MediaInfo(title="Show", type=MediaType.TV, season=2)
    meta = MetaVideo("Show.S02E03")
    draft = {"title": "{{ title }} {{ season_episode }}", "text": body}
    monkeypatch.setattr(MessageTemplateHelper, "_get_template", lambda _message: NotificationTemplate(**draft))
    monkeypatch.setattr(TemplateHelper(), "cache", {})
    if scene.startswith("subscribe"):
        record = Subscribe(id=1, name="Show", type="电视剧", season=2, best_version=1, username="用户")
        meta = MetaVideo("Show")
        meta.type = MediaType.TV
        meta.begin_season = 2
        owner = SubscribeNotificationOwner()
        owner.runtime_config = SimpleNamespace(television_subscribe_url="/tv")
        if scene == "subscribeComplete":
            preview_service[1].get_history_public.return_value = record
            sent = owner._SubscribeChain__build_completion_notification(
                SubscriptionSnapshot(id=1, name="Show", username=record.username, best_version=1), media, meta,
            )
        else:
            preview_service[1].get_public.return_value = record
            sent = Message.model_validate(owner._SubscribeChain__build_subscribe_notification(SimpleNamespace(
                message=True, mediainfo=media, metainfo=meta, username=record.username, options={},
                channel=None, source=None, userid=None,
            )))
    elif scene == "downloadAdded":
        torrent = TorrentInfo(title="Show.S02E03", site_name="站点", description="<b>推荐</b>")
        preview_service[2].get_download.return_value = DownloadHistory(
            id=1, title="Show", type="电视剧", seasons="S02", episodes="E03", date=date, username="用户",
            torrent_name=torrent.title, torrent_site=torrent.site_name, torrent_description=torrent.description,
        )
        downloader = DownloadProcessingOwner()
        downloader.runtime_config = SimpleNamespace(downloading_url="/downloading")
        monkeypatch.setattr("app.chain.download.processing.datetime", SimpleNamespace(now=lambda: now))
        sent = downloader._build_download_notification(
            media=media, meta=meta, torrent=torrent, channel=None, source=None, userid=None,
            username="用户", download_episodes="E03",
        )
    else:
        item = FileItem(type="file", name="Show.S02E03", size=0)
        preview_service[2].get_transfer.return_value = TransferHistory(
            id=1, title="Show", type="电视剧", seasons="S02", episodes="E03", date=date, mode="复制",
            src_fileitem=item.model_dump(),
        )
        chain = object.__new__(TransferChain)
        chain.runtime_config = SimpleNamespace(history_url="/history")
        chain.messageoper = Mock()
        chain._dispatch_notification_steps = Mock()
        monkeypatch.setattr("app.chain._messaging.datetime", SimpleNamespace(now=lambda: now))
        chain.send_transfer_message(
            meta, media, TransferInfo(fileitem=item, file_count=1, total_size=0, transfer_type="复制"),
            organized_episodes=[3],
        )
        sent = chain._dispatch_notification_steps.call_args.args[0]
        assert "_notification_facts" not in chain._dispatch_notification_steps.call_args.kwargs["kwargs"]
    request = _draft(template_type=scene, template=draft, context={"record_id": 1})
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] and tested["preview"] == preview
    assert sent.title == preview["message"]["title"] == preview_service[3].await_args.args[0].title
    assert sent.text == preview["message"]["text"] == preview_service[3].await_args.args[0].text == expected
    internal = {"download_time", "best_version", "organized_episodes", "_notification_facts"}
    assert internal.isdisjoint(preview["variable_values"])
    assert internal.isdisjoint(TemplateHelper().get_cache_context(sent.to_dict()))


@pytest.mark.parametrize("title_only", [False, True])
@pytest.mark.parametrize("best_version", [0, 1])
def test_record_default_derivation_matches_formal_context(client, preview_service, title_only, best_version):
    """
    默认及仅改标题的整理大小和完成订阅后缀，与正式构建器使用相同记录事实时一致。
    """
    from app.application.messaging.message import TemplateContextBuilder
    from app.application.messaging.template.render import render_content
    from app.domain.context import MediaInfo
    from app.schemas.message import Message
    from app.schemas.notification import NotificationTemplate
    from app.schemas.transfer import TransferInfo
    from app.schemas.types import MediaType

    media = MediaInfo(title="电影", year="2026", type=MediaType.MOVIE)
    template = {"title": "定制 {{ __mediainfo__.title_year }}"} if title_only else {}
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="电影", year="2026", type="电影", src_fileitem={"size": 2048},
    )
    preview_service[1].get_history_public.return_value = Subscribe(
        id=12, name="电影", year="2026", type="电影", best_version=best_version,
    )
    contexts = {
        "organizeSuccess": TemplateContextBuilder().build(
            mediainfo=media, transferinfo=TransferInfo(file_count=1, total_size=2048), season_episode="",
        ),
        "subscribeComplete": TemplateContextBuilder().build(
            mediainfo=media, msgstr="洗版" if best_version else "订阅", season_episode="",
        ),
    }
    for scene, record_id in (("organizeSuccess", "14"), ("subscribeComplete", "12")):
        response = client.post("/system/notification/template/preview", json=_draft(
            template_type=scene, template=template,
            context={"record_id": record_id},
        )).json()["data"]
        formal = render_content(Message(ctype=ContentType(scene)), NotificationTemplate.model_validate(template), contexts[scene])
        assert response["valid"] is True
        assert response["message"]["title"] == formal.title
        assert response["message"].get("text") == formal.text

@pytest.mark.parametrize("case,scene,with_record,source,overrides,valid", [
    ("mixed-record", "downloadAdded", True,
     '<h2>{{ title_year }}</h2><p><ins>新增</ins><strike>旧</strike><mark>重点</mark>H<sub>2</sub>O<sup>2</sup><tg-spoiler>秘密</tg-spoiler></p>'
     '<pre><code class="language-python">  print(&quot;x&quot;)\n    pass</code></pre>'
     '<ol start="3" type="A"><li><input type="checkbox" checked>完成<ul><li>子项</li></ul></li><li value="7" type="i">编号</li></ol>'
     '<blockquote expandable><p>引文</p><cite>作者</cite></blockquote><aside>摘录<cite>来源</cite></aside>'
     '<img src="{{ poster }}"><details open><summary>展开</summary><p>详情</p><table><tr><td>表格</td></tr></table></details><footer>页脚</footer>', {}, True),
    ("transfer-image", "organizeSuccess", True, '<h3>{{ title_year }}</h3><img src="{{ poster }}">', {}, True),
    ("dynamic-image", "downloadAdded", False, '<p>之前</p><img src="{{ poster }}"><p>之后</p>',
     {"poster": "https://fixture.example/dynamic.jpg?x=1&y=2"}, True),
    ("no-image", "downloadAdded", False, '<p>无图</p>{% if poster %}<img src="{{ poster }}">{% endif %}', {"poster": ""}, True),
    ("image-only", "downloadAdded", False, '<img src="{{ poster }}">', {"poster": "https://fixture.example/only.jpg"}, True),
    ("unsafe-src", "downloadAdded", False, '<img src="{{ poster }}">', {"poster": "javascript:alert(1)"}, False),
    ("invalid-structure", "downloadAdded", False, '<details><p>正文</p><summary>迟到</summary></details>', {}, False),
    ("unsplittable-details", "downloadAdded", False, '<details><summary>标题</summary>{{ overview }}{{ overview }}</details>',
     {"overview": "界" * 6000}, False),
    ("ordered-split", "downloadAdded", False,
     '<ol start="9" reversed type="A"><li>' + '界' * 6000 + '<img src="https://fixture.example/one.jpg"></li>'
     '<li value="4">' + '界' * 6000 + '<img src="https://fixture.example/two.jpg"></li></ol>', {}, True),
    ("media-split", "downloadAdded", False,
     ''.join(f'<img src="https://fixture.example/{index}.jpg">' for index in range(51)), {}, True),
])
def test_rich_html_extension_real_route_fixtures(
    client, preview_service, telegram_client, tmp_path, case, scene, with_record, source, overrides, valid,
):
    """
    经真实预览及试发路由冻结前端契约，发送边界和图片读取均使用离线替身。

    :param tmp_path: 默认隔离产物目录；显式导出目录用于跨仓交付
    :param case: 具备独立可观察合同的场景名称
    """
    poster = "https://fixture.example/record-poster.jpg"
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="电影", year="2026", type="电影", poster=poster,
        image="https://fixture.example/record-backdrop.jpg",
    )
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="整理", year="2026", type="电影", image=poster, status=True,
    )
    context = {"overrides": {"title_year": "电影 (2026)", **overrides}}
    if with_record:
        context.update(record_id="14" if scene == "organizeSuccess" else "13")
    request = _draft(template_type=scene, format="rich", context=context,
                     template={"title": "{{ title_year }}", "text": "普通正文", "rich_message": source})
    preview_response = client.post("/system/notification/template/preview", json=request)
    tested_response = client.post("/system/notification/template/test", json={**request, "target": "all"})
    assert preview_response.status_code == tested_response.status_code == 200
    preview = preview_response.json()["data"]
    tested = tested_response.json()["data"]
    assert preview["valid"] is tested["accepted"] is valid
    assert tested["preview"] == preview
    artifact = {"request": request, "preview_response": preview_response.json(), "test_response": tested_response.json()}
    if valid:
        sent = preview_service[3].call_args.args[0]
        assert preview["message"].get("image") is None
        assert preview["message"]["html"] == sent.rich_message
        assert preview["encoded_chunks"] == telegram_rich_message_chunks(sent.rich_message, "html")
        assert sent.image is None or with_record
        if with_record:
            assert preview["variable_values"]["poster"] == poster
        if case in {"ordered-split", "media-split"}:
            assert len(preview["encoded_chunks"]) == 2
            assert ''.join(chunk['html'] for chunk in preview['encoded_chunks']).count('<img ') == (2 if case == "ordered-split" else 51)
        if case == "image-only":
            assert preview["message"]["fallback_text"] == "图片：https://fixture.example/only.jpg"
        if case == "no-image":
            assert '<img ' not in preview["message"]["html"]
        from app.modules.telegram.botapi import TelegramApiError

        if case == "image-only":
            telegram_client._api.send_rich_message.side_effect = TelegramApiError("sendRichMessage", "unsupported", 404)
        elif case == "ordered-split":
            telegram_client._api.send_rich_message.side_effect = [
                {"message_id": 10}, TelegramApiError("sendRichMessage", "rejected", 400),
            ]
        telegram_client._api.send_message.return_value = {"message_id": 11}
        delivery = telegram_client.send_msg(
            title=sent.title, text=sent.text, image=sent.image,
            rich_message=sent.rich_message, rich_message_format="html",
        )
        artifact["delivery"] = {
            "success": delivery["success"],
            "rich_requests": [call.kwargs for call in telegram_client._api.send_rich_message.call_args_list],
            "plain_requests": [call.kwargs for call in telegram_client._api.send_message.call_args_list],
        }
        telegram_client._Telegram__process_image.assert_not_called()
        telegram_client._api.send_photo.assert_not_called()
        if case == "ordered-split":
            assert delivery["success"] is False
            telegram_client._api.send_message.assert_not_called()
        if case == "image-only":
            assert delivery["success"] is True
            assert telegram_client._api.send_message.call_args.kwargs["text"] == preview["message"]["fallback_text"]
    else:
        diagnostic, = preview["errors"]
        assert preview["message"] is None and diagnostic["field"] == "rich_message"
        expected_position = (1, 10) if case == "invalid-structure" else (None, None)
        assert (diagnostic["line"], diagnostic["column"]) == expected_position
        preview_service[3].assert_not_awaited()
    output = Path(os.environ["MOVIEPILOT_TEMPLATE_FIXTURE_DIR"]) if os.environ.get("MOVIEPILOT_TEMPLATE_FIXTURE_DIR") else tmp_path
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{case}.json").write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")

@pytest.mark.parametrize("scene,query_method", [
    ("subscribeAdded", "get_public"), ("subscribeComplete", "get_history_public"),
])
@pytest.mark.parametrize("music_type", ["album", "recording"])
@pytest.mark.parametrize("audio_format,audio_quality", [
    ("FLAC", "lossless"), ("FLAC|ALAC", "lossless|hires"),
])
def test_music_subscription_filters_do_not_become_audio_facts(
    client, preview_service, scene, query_method, music_type, audio_format, audio_quality,
):
    """
    当前与完成订阅的格式、音质筛选不冒充实际音频参数，预览和试发均保持未知。
    """
    from app.application.messaging.message import TemplateContextBuilder
    from app.domain.context import MusicInfo

    record = Subscribe(
        id=11, name="专辑", year="2026", type="音乐", music_type=music_type,
        audio_format=audio_format, audio_quality=audio_quality,
    )
    getattr(preview_service[1], query_method).return_value = record
    formal = TemplateContextBuilder().build(
        mediainfo=MusicInfo(title="专辑", year=2026, music_type=music_type), aggregate_music_album=True,
    )
    request = _draft(
        template_type=scene, context={"record_id": "11"},
        template={"text": "格式={{ audio_format or '未知' }}|等级={{ audio_quality or '未知' }}|音质={{ audio_specs or '未知' }}"},
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    for key in ("audio_format", "audio_quality", "audio_specs"):
        assert preview["variable_values"].get(key) == formal.get(key) is None
    assert preview["variable_values"]["__mediainfo__"].get("audio_format") is None
    assert preview["variable_values"]["__meta__"]["title"] == "专辑"
    assert preview["message"]["text"] == "格式=未知|等级=未知|音质=未知"
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] is True
    assert preview_service[3].await_args.args[0].text == preview["message"]["text"]
    assert record.audio_format == audio_format and record.audio_quality == audio_quality


def test_partial_source_catalog_keeps_independent_render_budget(client, preview_service) -> None:
    """
    手填值占用目录预算时，保留来源摘要，单独引用来源详情的正文仍与正式渲染一致。
    """
    from app.application.messaging.template.sandbox import render_field
    from app.domain.context import MusicInfo

    media = MusicInfo(title="专辑", raw_data={"id": 7, "notes": "文" * 80000})
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="专辑", type="音乐", note={"music": {"version": 1, "media": media.to_dict()}},
    )
    overrides = {"custom": ["字" * 1000] * 60, "detail_link": "https://example.org/album"}
    source = "{{ __mediainfo__.raw_data.id }} / {{ __mediainfo__.raw_data.notes | length }}"
    request = _draft(context={"record_id": 13, "overrides": overrides}, template={
        "title": "{{ __mediainfo__.detail_link }}", "text": source,
    })
    data = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    preview = data["preview"]
    assert data["accepted"] and preview["variable_values"]["custom"] == overrides["custom"]
    assert preview["variable_values"]["__mediainfo__"]["raw_data"] == {"id": 7}
    assert "__mediainfo__.raw_data.notes" not in preview["variables"]
    assert preview["message"]["title"] == overrides["detail_link"]
    assert preview["message"]["text"] == render_field(source, {"__mediainfo__": media}) == "7 / 80000"
    assert preview_service[3].await_args.args[0].text == "7 / 80000"


@pytest.mark.parametrize("music_type", ["album", "recording"])
def test_download_music_snapshot_preview_matches_formal_notification(client, preview_service, music_type):
    """
    从含来源数据的版本化快照恢复音乐属性，预览与试发共用裁剪结果，不泄露备注和凭据。
    """
    from app.application.messaging.message import TemplateContextBuilder
    from app.application.messaging.template.context import project_context
    from app.domain.context import MusicInfo
    from app.domain.meta.metamusic import MetaMusic

    media = MusicInfo(
        title="晴天", album="叶惠美", artists=["周杰伦"], year=2003, music_type=music_type,
        album_type="Single" if music_type == "recording" else "EP",
        secondary_types=["Live"],
        audio_format="FLAC", audio_lossless=True, bit_depth=24, sample_rate=96000,
        raw_data={"release": {"label": "唱片公司", "api_key": "credential"}, "oversized": "x" * 140000},
    )
    meta = MetaMusic(title="晴天", album="叶惠美", artists=["周杰伦"], year=2003, track_number=3)
    record = DownloadHistory(
        id=13, title="晴天", type="音乐", year="2003", music_type=music_type,
        note={"cookie": "credential", "music": {"version": 1, "media": media.to_dict(), "meta": meta.to_dict()}},
    )
    preview_service[2].get_download.return_value = record
    preview_service[2].list_template_records.side_effect = None
    preview_service[2].list_template_records.return_value = ([record], 1)
    formal = project_context(TemplateContextBuilder().build(mediainfo=media, meta=meta, aggregate_music_album=True))
    request = _draft(context={"record_id": "13"}, template={
        "title": "{{ title_year }}",
        "text": "{{ artist }} / {{ album }} [{{ album_type }}] / {{ audio_specs }} / {{ __mediainfo__.raw_data.release.label }}",
    })
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    values = preview["variable_values"]
    for key in (
        "title_year",
        "title",
        "artist",
        "album",
        "album_type",
        "secondary_types",
        "audio_specs",
        "__meta__",
        "__mediainfo__",
    ):
        assert values[key] == formal[key]
    assert values["album_type"] == ("Single" if music_type == "recording" else "EP")
    assert values["secondary_types"] == ["Live"]
    assert values["__mediainfo__"]["raw_data"] == {"release": {"label": "唱片公司"}}
    assert "__mediainfo__.raw_data.release.label" in preview["variables"]
    assert preview["message"]["text"].endswith(" / 唱片公司")
    assert "credential" not in json.dumps(preview, ensure_ascii=False)
    options = client.get("/system/notification/template/downloadAdded/context/options").json()["data"]
    assert options["items"][0]["label"] == formal["title_year"]
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] is True
    assert preview_service[3].await_args.args[0].title == formal["title_year"]
    assert preview_service[3].await_args.args[0].text == preview["message"]["text"]
    assert tested["preview"] == preview
    assert record.note["music"]["media"] == media.to_dict()
    preview_service[4].assert_not_awaited()


@pytest.mark.parametrize("snapshot", [None, {}, {"version": 2, "media": {}}, {"version": 1, "media": []},
                                        {"version": 1, "media": {"type": "电影"}}])
def test_old_or_invalid_music_snapshot_uses_recorded_summary(client, preview_service, snapshot):
    """
    旧记录、未知版本和损坏快照使用历史摘要，预览不要求额外媒体请求。
    """
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="旧音乐", year="2003", type="音乐", note={"music": snapshot},
    )
    response = client.post("/system/notification/template/preview", json=_draft(
        template={"title": "{{ title_year }}"}, context={"record_id": "13"},
    )).json()["data"]
    assert response["valid"] is True
    assert response["message"]["title"] == "旧音乐 (2003)"


@pytest.mark.parametrize("with_record", [True, False])
def test_torrent_page_preview_and_test_use_manual_links(client, preview_service, with_record) -> None:
    """
    下载历史不恢复详情地址，手填链接同时用于变量目录、富文本和试发。
    """
    url = "https://pt.example/details.php?id=42&hit=1"
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="电影", type="电影", note={"enclosure": "private"},
    )
    request = _draft(
        format="rich", context={"record_id": "13"} if with_record else {},
        template={
            "title": "下载", "text": "{{ __torrentinfo__.page_url }}",
            "rich_message": ('{% if torrent_page_url %}<a href="{{ torrent_page_url }}">详情</a>'
                             '{% else %}无链接{% endif %}'),
        },
    )
    if with_record:
        data = client.post("/system/notification/template/preview", json=request).json()["data"]
        assert data["message"]["html"] == "无链接"
        assert "torrent_page_url" not in data["variable_values"]
        assert data["variable_values"]["__torrentinfo__"]["page_url"] is None
        assert "__torrentinfo__.page_url" not in data["variables"]
    request["context"]["overrides"] = {"torrent_page_url": url}
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    assert {"torrent_page_url", "__torrentinfo__.page_url"} <= set(preview["variables"])
    values = preview["variable_values"]
    assert values["torrent_page_url"] == values["__torrentinfo__"]["page_url"] == url
    assert preview["message"]["html"] == '<a href="https://pt.example/details.php?id=42&amp;hit=1">详情</a>'
    assert "private" not in str(preview)
    tested = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert tested["accepted"] is True
    assert preview_service[3].await_args.args[0].text == url
    request["context"]["overrides"] = {"torrent_page_url": "https://pt.example/custom/42"}
    custom = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert custom["message"]["html"] == '<a href="https://pt.example/custom/42">详情</a>'
    assert custom["variable_values"]["__torrentinfo__"]["page_url"] == "https://pt.example/custom/42"
    assert "private" not in str(custom) and url not in str(custom)


def test_tv_template_preview_exposes_season_actors_variable(client, preview_service) -> None:
    """
    电视剧模板预览与试发应自动补查 TMDB 当季演职人员并暴露 season_actors，
    豆瓣按季条目与电影场景不额外查 TMDB 并正确回退。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaSource, MediaType

    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14,
        title="奔跑吧",
        type="电视剧",
        year="2014",
        media_source="themoviedb",
        media_id="66600",
        seasons="S05",
        episodes="E01",
        status=True,
        src="/downloads/Running.Man.S05E01.mkv",
        dest="/library/Running.Man/Season 5/S05E01.mkv",
    )
    preview_service[4].return_value = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="66600",
        tmdb_id=66600,
        title="奔跑吧",
        type=MediaType.TV,
        year="2014",
        actors=[{"name": "邓超"}, {"name": "杨颖"}, {"name": "李晨"}],
    )
    preview_service[6].return_value = {
        "credits": {
            "cast": [
                {"name": "李晨"},
                {"name": "郑恺"},
                {"name": "沙溢"},
                {"name": "白鹿"},
                {"name": "周深"},
                {"name": "范丞丞"},
            ]
        }
    }

    request = _draft(
        template_type="organizeSuccess",
        context={"record_id": "14"},
        template={
            "title": "{{ title }} {{ season_fmt }}",
            "text": "整剧：{{ actors }}\n本季：{{ season_actors }}",
        },
    )
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    assert "season_actors" in preview["variables"]
    assert preview["variable_values"]["actors"] == "邓超、 杨颖、 李晨"
    assert preview["variable_values"]["season_actors"] == "李晨、 郑恺、 沙溢、 白鹿、 周深"
    assert preview["message"]["text"] == "整剧：邓超、 杨颖、 李晨\n本季：李晨、 郑恺、 沙溢、 白鹿、 周深"
    preview_service[6].assert_awaited_once_with(tmdbid=66600, mtype=MediaType.TV, season=5)

    # 豆瓣按季条目直接复用自身演员，不再调用 TMDB 按季接口
    preview_service[6].reset_mock()
    preview_service[1].get_public.return_value = Subscribe(
        id=11,
        name="向往的生活 第五季",
        type="电视剧",
        season=5,
        media_source="douban",
        media_id="35400001",
    )
    preview_service[4].return_value = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35400001",
        douban_id="35400001",
        tmdb_id=66600,
        title="向往的生活 第五季",
        type=MediaType.TV,
        season=5,
        actors=[{"name": "何炅"}, {"name": "黄磊"}, {"name": "张艺兴"}],
    )
    douban_preview = client.post(
        "/system/notification/template/preview",
        json=_draft(
            template_type="subscribeAdded",
            context={"record_id": "11"},
            template={"title": "{{ title }}", "text": "{{ season_actors }}"},
        ),
    ).json()["data"]
    assert douban_preview["valid"] is True
    assert douban_preview["message"]["text"] == "何炅、 黄磊、 张艺兴"
    preview_service[6].assert_not_awaited()

    # 电影记录不查 TMDB 季详情，season_actors 回退到 actors
    preview_service[6].reset_mock()
    preview_service[1].get_public.return_value = Subscribe(
        id=11,
        name="流浪地球",
        type="电影",
        media_source="themoviedb",
        media_id="1001",
    )
    preview_service[4].return_value = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="1001",
        tmdb_id=1001,
        title="流浪地球",
        type=MediaType.MOVIE,
        actors=[{"name": "吴京"}, {"name": "屈楚萧"}],
    )
    movie_preview = client.post(
        "/system/notification/template/preview",
        json=_draft(
            template_type="subscribeAdded",
            context={"record_id": "11"},
            template={"title": "{{ title }}", "text": "{{ season_actors }}"},
        ),
    ).json()["data"]
    assert movie_preview["valid"] is True
    assert movie_preview["message"]["text"] == "吴京、 屈楚萧"
    preview_service[6].assert_not_awaited()

    # TMDB 按季查询异常时不中断预览，静默回退到整体演员
    preview_service[6].reset_mock()
    preview_service[6].side_effect = OSError("tmdb unreachable")
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13,
        title="奔跑吧",
        type="电视剧",
        media_source="themoviedb",
        media_id="66600",
        seasons="S05",
        torrent_name="Running.Man.S05E01.mkv",
    )
    preview_service[4].return_value = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="66600",
        tmdb_id=66600,
        title="奔跑吧",
        type=MediaType.TV,
        actors=[{"name": "邓超"}, {"name": "李晨"}],
    )
    fallback_preview = client.post(
        "/system/notification/template/preview",
        json=_draft(
            template_type="downloadAdded",
            context={"record_id": "13"},
            template={"title": "{{ title }}", "text": "{{ season_actors }}"},
        ),
    ).json()["data"]
    assert fallback_preview["valid"] is True
    assert fallback_preview["message"]["text"] == "邓超、 李晨"


def test_download_torrent_description_matches_formal_cleaning_without_mutating_record(client, preview_service):
    """
    历史种子描述经正式构建器清洗，扁平及对象变量一致，条件分支与试发不受 HTML 源码影响。
    """
    record = DownloadHistory(id=13, title="电影", type="电影", torrent_description="<b>促销</b>", torrent_site="站点")
    preview_service[2].get_download.return_value = record
    request = _draft(context={"record_id": "13"}, template={
        "title": "{% if description == '促销' %}一致{% else %}错误{% endif %}",
        "text": "{{ description }} / {{ __torrentinfo__.description }}",
    })
    preview = client.post("/system/notification/template/preview", json=request).json()["data"]
    assert preview["valid"] is True
    assert preview["message"]["title"] == "一致"
    assert preview["message"]["text"] == "促销 / 促销"
    assert preview["variable_values"]["description"] == "促销"
    assert preview["variable_values"]["__torrentinfo__"]["description"] == "促销"
    assert record.torrent_description == "<b>促销</b>"
    result = client.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert result["accepted"] is True
    assert preview_service[3].await_args.args[0].text == "促销 / 促销"


@pytest.mark.parametrize("scene,record_id", [("downloadAdded", "13"), ("organizeSuccess", "14")])
@pytest.mark.parametrize("music", [False, True])
def test_recorded_image_variables_match_formal_context_without_metadata_lookup(
    client, preview_service, scene, record_id, music,
):
    """
    下载与整理记录的公开图片复用正式构建规则，音乐封面和影视海报均不补查元数据。
    """
    from app.application.messaging.message import TemplateContextBuilder
    from app.domain.context import MediaInfo, MusicInfo
    from app.schemas.types import MediaType

    poster = "https://fixture.example/poster.jpg"
    backdrop = "https://fixture.example/backdrop.jpg"
    media_type = "音乐" if music else "电影"
    preview_service[2].get_download.return_value = DownloadHistory(
        id=13, title="作品", type=media_type, poster=poster, image=backdrop,
    )
    preview_service[2].get_transfer.return_value = TransferHistory(
        id=14, title="作品", type=media_type, image=poster, status=True,
    )
    if music:
        media = MusicInfo(title="作品", cover_url=poster)
    else:
        media = MediaInfo(title="作品", type=MediaType.MOVIE, poster_path=poster,
                          backdrop_path=backdrop if scene == "downloadAdded" else poster)
    formal = TemplateContextBuilder().build(mediainfo=media, aggregate_music_album=True)
    response = client.post("/system/notification/template/preview", json=_draft(
        template_type=scene, format="rich", context={"record_id": record_id},
        template={"title": "作品", "text": "正文", "rich_message": '<img src="{{ poster }}"><img src="{{ backdrop }}">'},
    )).json()["data"]
    assert response["valid"] is True
    values = response["variable_values"]
    assert values["poster"] == formal["poster"]
    assert values["backdrop"] == formal["backdrop"]
    assert response["message"].get("image") is None


def test_tv_template_preview_exposes_season_poster_variable(client, preview_service) -> None:
    """
    电视剧订阅通知模板预览与试发应暴露按当前季号解析的 season_poster，并可在富文本中直接引用。
    """
    from app.domain.context import MediaInfo
    from app.schemas.types import MediaSource, MediaType

    preview_service[1].get_public.return_value = Subscribe(
        id=21,
        name="季播剧",
        year="2025",
        type="电视剧",
        tmdbid=54321,
        media_source="tmdb",
        media_id="54321",
        season=2,
        poster="https://image.tmdb.org/t/p/w500/record.jpg",
    )
    preview_service[4].return_value = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="54321",
        tmdb_id=54321,
        type=MediaType.TV,
        title="季播剧",
        year="2025",
        poster_path="https://image.tmdb.org/t/p/original/show.jpg",
        season_info=[
            {"season_number": 1, "poster_path": "/s1.jpg"},
            {"season_number": 2, "poster_path": "/s2.jpg"},
        ],
    )
    response = client.post(
        "/system/notification/template/preview",
        json=_draft(
            template_type="subscribeAdded",
            format="rich",
            context={"record_id": "21"},
            template={
                "title": "{{ title_year }} {{ season_fmt }}",
                "text": "季海报：{{ season_poster }}",
                "rich_message": '<img src="{{ season_poster }}"><p>{{ title }}</p>',
            },
        ),
    ).json()["data"]

    assert response["valid"] is True
    assert "season_poster" in response["variables"]
    assert response["variable_values"]["season_poster"] == "https://image.tmdb.org/t/p/w500/s2.jpg"
    assert response["variable_values"]["poster"] == "https://image.tmdb.org/t/p/w500/show.jpg"
    assert "https://image.tmdb.org/t/p/w500/s2.jpg" in response["message"]["html"]


def _plugin_catalog():
    """
    构造一个声明两类通知的源插件目录，其中暂停类型借用订阅完成场景的真实记录。
    """
    from app.schemas.message import (
        NotificationContent,
        NotificationField,
        PluginNotificationCatalogEntry,
        PluginNotificationSample,
        PluginNotificationType,
    )

    return [PluginNotificationCatalogEntry(
        plugin_id="Assistant", plugin_name="订阅助手", plugin_icon="assistant.png",
        types=(
            PluginNotificationType(
                type="pause", name="暂停", description="订阅暂停时发送",
                sample=PluginNotificationSample(
                    title="订阅已暂停", text="原因：无资源",
                    content=NotificationContent(fields=[NotificationField("原因", "无资源")]),
                    variables={"days": 7}, media_scene=ContentType.SubscribeComplete,
                ),
            ),
            PluginNotificationType(type="cleanup", name="清理"),
        ),
    )]


@pytest.fixture
def plugin_preview(client, preview_service, monkeypatch):
    """
    为预览服务注入插件目录和已保存的通用插件模板。
    """
    from app.application.messaging.template import preview as preview_module

    monkeypatch.setattr(preview_service[0], "_plugin_catalog", _plugin_catalog)
    saved = {"pluginMessage": {"title": "[{{ notice.plugin_name }}] {{ notice.title }}"}}
    monkeypatch.setattr(preview_module, "get_configured_system_config", lambda: SimpleNamespace(get=lambda _key: saved))
    return client


def test_plugin_types_list_declarations_configured_overrides_and_orphans(plugin_preview, monkeypatch):
    """
    插件目录列出声明的类型和已保存覆盖，找不到声明插件的覆盖单独列出。
    """
    monkeypatch.setattr(system, "get_configured_system_config", lambda: SimpleNamespace(get=lambda _key: {
        "pluginMessage": {"title": "通用"}, "pluginMessage:Assistant": {"text": "覆盖"}, "pluginMessage:Removed": {"text": "旧"},
    }))
    response = plugin_preview.get("/system/notification/template/plugin/types")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "plugins": [{
            "plugin_id": "Assistant", "plugin_name": "订阅助手", "plugin_icon": "assistant.png", "configured": True,
            "types": [
                {"type": "pause", "name": "暂停", "description": "订阅暂停时发送"},
                {"type": "cleanup", "name": "清理", "description": None},
            ],
        }],
        "orphans": ["Removed"],
    }


def test_plugin_key_context_lists_samples_instead_of_records(plugin_preview, preview_service):
    """
    插件模板键使用插件示例作为上下文来源，按插件筛选并支持名称检索。
    """
    description = plugin_preview.get("/system/notification/template/pluginMessage:Assistant/context").json()["data"]
    assert description["template_type"] == "pluginMessage:Assistant"
    assert description["source_label"] == "插件通知示例"
    assert description["defaults"] == {"title": "{{ notice.title }}", "text": "{{ notice.text }}"}
    assert description["default_record"] == {"id": "Assistant:pause", "label": "订阅助手 · 暂停"}
    options = plugin_preview.get("/system/notification/template/pluginMessage/context/options?query=清理").json()["data"]
    assert options == {"items": [{"id": "Assistant:cleanup", "label": "订阅助手 · 清理"}], "page": 1, "count": 20, "total": 1}
    empty = plugin_preview.get("/system/notification/template/pluginMessage:Other/context/options").json()["data"]
    assert empty["items"] == [] and empty["total"] == 0
    for query in preview_service[1:3]:
        query.list_template_records.assert_not_awaited()


def test_plugin_override_preview_merges_saved_common_template_and_sample_media(plugin_preview, preview_service):
    """
    插件覆盖草稿与已保存的通用模板合并，示例叠加借用场景的媒体变量、插件变量和 notice。
    """
    request = {
        "template_type": "pluginMessage:Assistant", "format": "plain",
        "template": {"text": "{{ title_year }} {{ notice.type }} {{ days }}天{% for f in notice.fields %} {{ f.value }}{% endfor %}"},
        "context": {"record_id": "Assistant:pause"},
    }
    data = plugin_preview.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is True, data
    assert data["message"]["title"] == "[订阅助手] 订阅已暂停"
    assert data["message"]["text"] == "完成 pause 7天 无资源"
    assert data["variable_values"]["notice"]["plugin_id"] == "Assistant"
    assert preview_service[1].list_template_records.await_args.kwargs["completed"] is True
    sent = plugin_preview.post("/system/notification/template/test", json={**request, "target": "all"}).json()["data"]
    assert sent["accepted"] is True
    message = preview_service[3].await_args.args[0]
    assert message.ctype == ContentType.PluginMessage and message.content_generated is True


def test_plugin_sample_media_scene_only_lends_media_objects(plugin_preview, preview_service):
    """
    借用场景记录的示例只提供媒体与元数据变量，场景专属变量不进入插件预览，发送时间与正式发送一致可用。
    """
    request = {
        "template_type": "pluginMessage:Assistant", "format": "plain", "template": {},
        "context": {"record_id": "Assistant:pause"},
    }
    data = plugin_preview.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is True, data
    assert "title_year" in data["variables"] and "current_time" in data["variables"]
    assert "msgstr" not in data["variables"]
    assert data["variable_values"]["days"] == 7
    plugin_preview.post("/system/notification/template/test", json={**request, "target": "all"})
    message = preview_service[3].await_args.args[0]
    assert message.icon == "plugin:assistant.png"
    assert message.plugin_notice.plugin_id == "Assistant"


def test_plugin_samples_with_invalid_variables_are_not_listed(plugin_preview, preview_service, monkeypatch):
    """
    示例变量不符合插件模板变量规则时只跳过该示例，同插件的其他示例照常列出。
    """
    from app.schemas.message import (
        PluginNotificationCatalogEntry,
        PluginNotificationSample,
        PluginNotificationType,
    )

    monkeypatch.setattr(preview_service[0], "_plugin_catalog", lambda: [PluginNotificationCatalogEntry(
        plugin_id="Assistant", plugin_name="订阅助手", plugin_icon=None, types=(
            PluginNotificationType(type="bad", name="坏示例", sample=PluginNotificationSample(
                title="x", variables={"notice": "覆盖"})),
            PluginNotificationType(type="good", name="好示例"),
        ),
    )])
    options = plugin_preview.get("/system/notification/template/pluginMessage:Assistant/context/options").json()["data"]
    assert [item["id"] for item in options["items"]] == ["Assistant:good"]
    request = {"template_type": "pluginMessage", "format": "plain", "template": {}, "context": {"record_id": "Assistant:bad"}}
    assert plugin_preview.post("/system/notification/template/preview", json=request).status_code == 400


def test_plugin_sample_without_template_previews_structured_content(plugin_preview, preview_service):
    """
    插件示例在模板未改写正文时按结构化内容生成 Telegram 富文本，声明媒体场景且未自填封面时复用借用记录封面。
    """
    preview_service[1].list_template_records.side_effect = None
    preview_service[1].list_template_records.return_value = (
        [Subscribe(
            id=12, name="完成", type="电视剧", season=2,
            backdrop="https://image.tmdb.org/t/p/w500/borrowed.jpg",
        )],
        1,
    )
    request = {
        "template_type": "pluginMessage", "format": "rich", "template": {},
        "context": {"record_id": "Assistant:pause"},
    }
    data = plugin_preview.post("/system/notification/template/preview", json=request).json()["data"]
    assert data["valid"] is True, data
    assert data["message"]["format"] == "rich"
    assert '<img src="https://image.tmdb.org/t/p/w500/borrowed.jpg">' in data["message"]["html"]
    assert data["variable_values"]["notice"]["image"] == "https://image.tmdb.org/t/p/w500/borrowed.jpg"
    assert "<table" in data["message"]["html"] and "无资源" in data["message"]["html"]


@pytest.mark.parametrize("key", ["pluginMessage:bad-id", "pluginMessage:", "unknown"])
def test_invalid_template_keys_are_rejected_by_routes(plugin_preview, key):
    """
    路径和请求体中的模板键都按同一规则校验。
    """
    assert plugin_preview.get(f"/system/notification/template/{key}/context").status_code == 422
    preview = plugin_preview.post("/system/notification/template/preview", json=_draft(template_type=key))
    assert preview.status_code == 422


def test_unknown_plugin_sample_is_reported(plugin_preview):
    """
    选择不存在的示例时返回明确错误，不回退到空上下文。
    """
    request = {"template_type": "pluginMessage", "format": "plain", "template": {}, "context": {"record_id": "Assistant:none"}}
    response = plugin_preview.post("/system/notification/template/preview", json=request)
    assert response.status_code == 400
    assert "示例不存在" in response.json()["detail"]
