#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""
通知模板与历史通用模板的上下文、配置读取、默认回退及冻结恢复回归。

自定义 HTML 与沙箱规则由应用层套件负责，本文件保留跨 owner 的业务不变量。
"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.application.messaging.message import MessageTemplateHelper, TemplateContextBuilder, TemplateHelper
from app.db.oper.systemconfig import SystemConfigOper
from app.domain.context import MUSIC_ENTITY_ALBUM, MediaInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.schemas.message import Message
from app.schemas.types import ContentType, MediaType, SystemConfigKey

MUSIC_ORGANIZE_TEMPLATE = """
{
    'title': '{{ title_year }}{% if track_number %} #{{ track_number }}{% endif %}'
            '{% if season_episode %} {{ season_episode }}{% endif %} 已入库',
    'text': '类型：{{ type }}{% if category %}，类别：{{ category }}{% endif %}'
            '{% if type == "音乐" and artist %}\\n艺术家：{{ artist }}{% endif %}'
            '{% if type == "音乐" and album %}\\n专辑：{{ album }}{% endif %}'
            '{% if type == "音乐" and audio_specs %}\\n音质：{{ audio_specs }}{% endif %}'
            '{% if resource_term %}，质量：{{ resource_term }}{% endif %}'
            '，共{{ file_count }}个文件，大小：{{ total_size }}'
}"""

MUSIC_CONTEXT = {
    "type": "音乐",
    "title_year": "晴天 (2003)",
    "track_number": 3,
    "artist": "周杰伦",
    "album": "叶惠美",
    "audio_specs": "FLAC · 24-bit · 96 kHz",
    "resource_term": "无损",
    "file_count": 12,
    "total_size": "1.2 GB",
}


@pytest.fixture()
def notification_templates() -> SystemConfigOper:
    """
    备份并还原通知模板配置，避免测试污染其它用例。
    """
    config_oper = SystemConfigOper()
    original = config_oper.get(SystemConfigKey.NotificationTemplates)
    yield config_oper
    config_oper.set(SystemConfigKey.NotificationTemplates, original)


def test_album_batch_context_uses_album_title_for_notification() -> None:
    """
    专辑实体批量入库的通知上下文应以专辑名作为标题，
    不得展示批次中某个单曲的曲名和曲序。
    """
    meta = MetaMusic(
        title="晴天",
        artists=["周杰伦"],
        album="叶惠美",
        track_number=3,
        year=2003,
    )
    mediainfo = MusicInfo(
        music_type=MUSIC_ENTITY_ALBUM,
        title="晴天",
        album="叶惠美",
        artists=["周杰伦"],
        year=2003,
    )

    context = TemplateContextBuilder().build(
        meta=meta, mediainfo=mediainfo, aggregate_music_album=True
    )

    assert context["title"] == "叶惠美"
    assert context["title_year"] == "叶惠美 (2003)"
    assert context.get("track_number") is None

    rendered = TemplateHelper().render(
        template_content=MUSIC_ORGANIZE_TEMPLATE,
        **dict(context, file_count=11, total_size="1.2 GB"),
    )
    assert isinstance(rendered, dict)
    assert rendered["title"] == "叶惠美 (2003) 已入库"
    assert "艺术家：周杰伦" in rendered["text"]
    assert "#3" not in rendered["title"]


def test_album_batch_context_keeps_track_identity_for_rename() -> None:
    """
    重命名等逐文件场景（未开启整专聚合）应继续使用每个文件的曲名和曲序，
    不能把专辑名写成所有目标文件名。
    """
    meta = MetaMusic(
        title="晴天",
        artists=["周杰伦"],
        album="叶惠美",
        track_number=3,
        year=2003,
    )
    mediainfo = MusicInfo(
        music_type=MUSIC_ENTITY_ALBUM,
        title="晴天",
        album="叶惠美",
        artists=["周杰伦"],
        year=2003,
    )

    context = TemplateContextBuilder().build(meta=meta, mediainfo=mediainfo)

    assert context["title"] == "晴天"
    assert context["track"] == "03"


def test_literal_template_with_quoted_condition_renders_music() -> None:
    """
    带 ``{% if type == "音乐" %}`` 双引号条件的模板应能正常渲染，
    音乐字段（艺术家/专辑/音质）必须出现在渲染结果中。
    """
    rendered = TemplateHelper().render(
        template_content=MUSIC_ORGANIZE_TEMPLATE, **MUSIC_CONTEXT
    )

    assert isinstance(rendered, dict)
    assert rendered["title"] == "晴天 (2003) #3 已入库"
    assert "艺术家：周杰伦" in rendered["text"]
    assert "专辑：叶惠美" in rendered["text"]
    assert "音质：FLAC · 24-bit · 96 kHz" in rendered["text"]


def test_literal_template_skips_music_fields_for_video() -> None:
    """
    影视场景下模板中的音乐专属字段不应出现，影视字段正常渲染。
    """
    rendered = TemplateHelper().render(
        template_content=MUSIC_ORGANIZE_TEMPLATE,
        type="电视剧",
        title_year="测试剧集 (2025)",
        season_episode="S01E05",
        category="国产剧",
        resource_term="1080p",
        file_count=1,
        total_size="5 GB",
    )

    assert isinstance(rendered, dict)
    assert rendered["title"] == "测试剧集 (2025) S01E05 已入库"
    assert "艺术家" not in rendered["text"]
    assert "专辑" not in rendered["text"]
    assert "类别：国产剧" in rendered["text"]


def test_template_helper_supports_string_cache_keys_and_rejects_invalid_literal() -> None:
    """
    字符串模板缓存应可读回；显式 literal 模板解析失败时应给出明确错误。
    """
    helper = TemplateHelper()
    helper.set_cache_context("template-key", {"title": "Demo"})

    assert helper.get_cache_context("template-key") == {"title": "Demo"}
    assert helper.parse_template_content("{'title':", "literal") is None


def test_subscription_notifications_only_show_actual_effect(notification_templates, monkeypatch) -> None:
    """
    新增和完成订阅只展示解析出的资源特效，不附带订阅筛选条件。
    """
    from app.application.subscription.contract import SubscriptionSnapshot
    from app.chain.subscribe.notify import SubscribeNotificationOwner
    from app.domain.meta.metavideo import MetaVideo
    from app.schemas.types import MediaType

    template = {"title": "{{ title }}", "text": "{{ effect }}{% if __subscribe__ is defined %}含订阅对象{% endif %}"}
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "subscribeAdded": template, "subscribeComplete": template,
    })
    owner = SubscribeNotificationOwner()
    owner.runtime_config = SimpleNamespace(movie_subscribe_url="/movie")
    monkeypatch.setattr(owner, "_SubscribeChain__subscribe_added_link", lambda _type: "/movie")
    media = MediaInfo(title="示例", type=MediaType.MOVIE)
    meta = MetaVideo("Movie.2026")
    meta.resource_effect = "DV"
    context = SimpleNamespace(message=True, mediainfo=media, metainfo=meta, options={"effect": "HDR"},
                              username=None, channel=None, source=None, userid=None)
    added = owner._SubscribeChain__build_subscribe_notification(context)
    assert added["text"] == "DV"
    completed = owner._SubscribeChain__build_completion_notification(
        subscribe=SubscriptionSnapshot(id=1, name="示例", effect="HDR10"), mediainfo=media, meta=meta,
    )
    assert completed.text == "DV"


def test_message_renders_from_db_config(notification_templates: SystemConfigOper) -> None:
    """
    结构化配置应生成消息副本，原消息文字不被逐字段修改。
    """
    notification_templates.set(
        SystemConfigKey.NotificationTemplates,
        {"organizeSuccess": {"title": "{{ title_year }} #{{ track_number }} 已入库", "text": "艺术家：{{ artist }}"}},
    )
    message = Message(ctype=ContentType.OrganizeSuccess)

    rendered = MessageTemplateHelper.render(message, **MUSIC_CONTEXT)

    assert rendered.title == "晴天 (2003) #3 已入库"
    assert "艺术家：周杰伦" in rendered.text
    assert message.title is None


@pytest.mark.parametrize("custom", [{}, {"title": "定制 {{ title }}"}, {"title": "{{ 1 / 0 }}"}])
def test_rendered_scene_preserves_plugin_context(notification_templates, monkeypatch, custom) -> None:
    """
    正式通知使用最终标题和正文登记原业务上下文，兼容无正文及定制失败回退。
    """
    helper = TemplateHelper()
    monkeypatch.setattr(helper, "cache", {})
    notification_templates.set(SystemConfigKey.NotificationTemplates, {"subscribeAdded": custom})
    media = MediaInfo(title="示例", actors=[{"id": 42}, {"name": "演员"}])
    result = MessageTemplateHelper.render(Message(ctype=ContentType.SubscribeAdded), mediainfo=media)
    context = helper.get_cache_context(result.to_dict())
    assert context["__mediainfo__"] is media
    assert context["actors"] == "演员"
    assert result.title.startswith("定制" if custom.get("title", "").startswith("定制") else "示例")


def test_notification_renders_caller_variables_and_projects_nested_objects(notification_templates, monkeypatch) -> None:
    """
    调用方补充的标量、字典和对象可直接用于通知，模板只读对象展示字段，插件仍拿到原对象。
    """
    helper = TemplateHelper()
    monkeypatch.setattr(helper, "cache", {})
    notification_templates.set(SystemConfigKey.NotificationTemplates, {"downloadAdded": {
        "title": "{{ _label }} {{ progress.done }}/{{ progress.total }} {{ path }}",
        "text": "{{ related.title }} {{ related.homepage }} {{ related.tmdb_info.credits.cast[0].name }}",
    }})
    related = MediaInfo(title="关联影片", homepage="https://example.org/private")
    related.tmdb_info = {"credits": {"cast": [{"name": "主演", "token": "不可见"}]}, "large": "x" * 140000}
    result = MessageTemplateHelper.render(
        Message(ctype=ContentType.DownloadAdded), _label="下载进度", path="展示路径", progress={"done": 0, "total": 3},
        related=related,
    )
    assert result.title == "下载进度 0/3 展示路径"
    assert result.text == "关联影片 https://example.org/private 主演"
    assert related.tmdb_info["credits"]["cast"][0]["token"] == "不可见"
    assert helper.get_cache_context(result.to_dict())["related"] is related


@pytest.mark.parametrize(("scene", "facts", "variable"), [
    (ContentType.SubscribeComplete, {"best_version": 1}, "msgstr"),
    (ContentType.DownloadAdded, {"download_time": "2026-04-01 17:23:04"}, "current_time"),
    (ContentType.OrganizeSuccess, {"organized_episodes": [3, 1]}, "season_episode"),
])
def test_scene_defaults_respect_plugin_values(monkeypatch, scene, facts, variable) -> None:
    """
    插件显式展示值优先于场景推导值，同名 scene 变量仍可由插件使用。
    """
    from app.application.messaging.template.context import NotificationFacts
    from app.schemas.notification import NotificationTemplate

    template = NotificationTemplate(title="{{ scene }} {{ facts }}", text="{{ " + variable + " }}")
    monkeypatch.setattr(MessageTemplateHelper, "_get_template", lambda _message: template)
    monkeypatch.setattr(TemplateHelper(), "cache", {})
    result = MessageTemplateHelper.render(
        Message(ctype=scene), NotificationFacts(best_version=1, organized_episodes=[3, 1]),
        scene="自定义", facts="业务", **facts, **{variable: "手填"},
    )
    assert (result.title, result.text) == ("自定义 业务", "手填")
    context = TemplateHelper().get_cache_context(result.to_dict())
    assert all(context[key] == value for key, value in facts.items())


@pytest.mark.parametrize("scene", [ContentType.SubscribeComplete, ContentType.DownloadAdded, ContentType.OrganizeSuccess])
def test_post_message_preserves_plugin_scene_names(monkeypatch, scene) -> None:
    """
    普通插件字符串不能被当成洗版、下载时间或整理集号，也不能丢失同名展示值。
    """
    from unittest.mock import Mock

    from app.chain.message import MessageChain
    from app.domain.meta.metavideo import MetaVideo
    from app.schemas.notification import NotificationTemplate
    from app.schemas.types import MediaType

    template = NotificationTemplate(
        title="{{ best_version }} {{ download_time }} {{ organized_episodes }} {{ _notification_facts }}",
        text="{{ msgstr|default('无') }} {{ season_episode }}",
    )
    monkeypatch.setattr(MessageTemplateHelper, "_get_template", lambda _message: template)
    monkeypatch.setattr(TemplateHelper(), "cache", {})
    chain = object.__new__(MessageChain)
    chain.messageoper = Mock()
    chain._dispatch_notification_steps = Mock()
    chain.post_message(
        Message(ctype=scene), meta=MetaVideo("Show.S01E02"), mediainfo=MediaInfo(title="Show", type=MediaType.TV),
        best_version="普通", download_time="昨晚", organized_episodes="前两集", _notification_facts="来源",
    )
    sent = chain._dispatch_notification_steps.call_args.args[0]
    assert sent.title == "普通 昨晚 前两集 来源"
    assert sent.text == ("订阅 S01E02" if scene == ContentType.SubscribeComplete else "无 S01E02")
    assert chain._dispatch_notification_steps.call_args.kwargs["kwargs"]["_notification_facts"] == "来源"


def test_business_context_failure_preserves_delivery_and_freezes_notice(monkeypatch) -> None:
    """
    元数据构建失败时保留业务绑定并冻结可发送的提示，以便业务事务继续。
    """
    from unittest.mock import Mock

    monkeypatch.setattr(TemplateContextBuilder, "build", Mock(side_effect=KeyError("metadata")))
    original = Message(ctype=ContentType.DownloadAdded, text="下载已提交", link="/downloading")
    result = MessageTemplateHelper.render(original, mediainfo=MediaInfo(title="示例"))
    assert result.content_generated and result.text == original.text
    assert result.title and result.link == original.link


def test_message_without_template_config_stays_unchanged(
        notification_templates: SystemConfigOper,
) -> None:
    """
    数据库没有定制时从内置模板生成内容，不再依赖配置里存在默认副本。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, None)
    message = Message(ctype=ContentType.OrganizeSuccess)

    rendered = MessageTemplateHelper.render(message, **MUSIC_CONTEXT)

    assert rendered.title == "晴天 (2003) #3 已入库"
    assert "艺术家：周杰伦" in rendered.text
    assert message.title is None
    assert message.text is None


def test_v3_migration_overwrites_templates_once(monkeypatch) -> None:
    """
    V3 大版本迁移应无条件覆盖用户旧通知模板配置，并写入全部 4 类模板。
    """
    migration_path = (
        Path(__file__).resolve().parents[3]
        / "database" / "versions" / "4dadad1d161a_3_0_0.py"
    )
    spec = importlib.util.spec_from_file_location("v3_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    systemconfig = sa.Table(
        "systemconfig",
        metadata,
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.JSON()),
    )
    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(
            systemconfig.insert().values(
                key=SystemConfigKey.NotificationTemplates.value,
                value={"organizeSuccess": "用户自定义模板"},
            )
        )
        context = MigrationContext.configure(connection)
        monkeypatch.setattr(migration, "op", Operations(context))

        migration.upgrade()
        templates = connection.execute(
            sa.select(systemconfig.c.value).where(
                systemconfig.c.key == SystemConfigKey.NotificationTemplates.value
            )
        ).scalar_one()

    assert set(templates.keys()) == {
        "organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete",
    }
    assert templates["organizeSuccess"] != "用户自定义模板"
    assert "音乐" in templates["organizeSuccess"]
    assert "音乐" in templates["downloadAdded"]


@pytest.mark.parametrize("source", [
    "{{ 1 / 0 }}",
    "{% set d = dict(a=1, b=2) %}{% for k, v in d.items() %}{% do d.pop(k) %}{% endfor %}",
])
def test_failed_custom_field_falls_back_without_partial_update(
    notification_templates: SystemConfigOper, source: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    后一个字段失败时不能留下已成功的自定义标题，迭代异常也须回退到完整的场景默认文案。
    """
    monkeypatch.setattr(TemplateHelper(), "cache", {})
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "organizeSuccess": {"title": "不应留下", "text": source},
    })
    message = Message(ctype=ContentType.OrganizeSuccess)
    rendered = MessageTemplateHelper.render(message, **MUSIC_CONTEXT)
    assert rendered.title == "晴天 (2003) #3 已入库"
    assert "艺术家：周杰伦" in rendered.text
    assert message.title is None


def test_failed_default_without_custom_content_renders_once(notification_templates, monkeypatch) -> None:
    """
    配置没有定制字段时默认渲染只执行一次，失败直接使用场景文字。
    """
    from unittest.mock import Mock

    notification_templates.set(SystemConfigKey.NotificationTemplates, {"downloadAdded": {}})
    render = Mock(side_effect=ValueError("测试默认模板失败"))
    monkeypatch.setattr("app.application.messaging.message.render_content", render)
    message = MessageTemplateHelper.render(Message(ctype=ContentType.DownloadAdded), **MUSIC_CONTEXT)
    assert message.content_generated is True
    assert message.title == "downloadAdded 通知"
    assert message.text == "业务操作已完成"
    render.assert_called_once()


@pytest.mark.parametrize("custom_html", [False, True])
def test_frozen_content_is_not_rendered_again_after_serialization(notification_templates, custom_html) -> None:
    """
    继承业务 Markdown 或定制 HTML 冻结后均按原文恢复，配置更新不改写重试消息。
    """
    fields = {"title": "首次"}
    if custom_html:
        fields["rich_message"] = "<b>{{ title_year }}</b>"
    notification_templates.set(SystemConfigKey.NotificationTemplates, {"downloadAdded": fields})
    business_rich = "**业务正文** {{ title_year }}"
    first = MessageTemplateHelper.render(
        Message(ctype=ContentType.DownloadAdded, rich_message=business_rich), **MUSIC_CONTEXT,
    )
    assert first.rich_message == ("<b>晴天 (2003)</b>" if custom_html else business_rich)
    restored = Message.model_validate(first.model_dump(mode="json"))
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "downloadAdded": {"title": "后来", "rich_message": "<i>后来正文</i>"},
    })
    retried = MessageTemplateHelper.render(restored, **MUSIC_CONTEXT)
    assert retried.title == "首次"
    assert retried.rich_message == first.rich_message
    assert retried.rich_message_format == ("html" if custom_html else "markdown")
    assert retried.content_generated


@pytest.mark.parametrize("source", [
    "{{ range(100001) | length }}", "{{ 'abc' | truncate(0) }}", "{{ {'a': 1} | random }}",
])
def test_sandbox_execution_errors_use_formal_default(notification_templates, source) -> None:
    """
    沙箱范围溢出等普通执行错误仍须转为业务通知默认回退。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "downloadAdded": {"title": "不应留下", "text": source},
    })
    rendered = MessageTemplateHelper.render(Message(ctype=ContentType.DownloadAdded), **MUSIC_CONTEXT)
    assert "开始下载" in rendered.title
    assert rendered.title != "不应留下"


@pytest.mark.parametrize("rich_source", ["[ref]: https://example.test", "**可发送富文**"])
def test_telegram_empty_encoding_uses_plain_scene_fallback(rich_source) -> None:
    """
    编码为空的继承业务 Markdown 在真实渠道入口获得普通提示，有效富文本及投递身份保持不变。
    """
    from app.adapters.external.telegram import TelegramTemplateFormat, prepare_telegram_notification
    from app.application.messaging.template.render import render_content
    from app.schemas.notification import NotificationTemplate
    from app.schemas.types import NotificationChannel

    message = Message(
        ctype=ContentType.DownloadAdded, channel=NotificationChannel.Telegram,
        title="", text="", rich_message=rich_source,
    )
    message.bind_delivery_connection("connection", "namespace")
    receipts = message.collect_delivery_results()
    frozen = render_content(message, NotificationTemplate(title=""), {})
    prepared = prepare_telegram_notification(frozen)
    if rich_source.startswith("[ref]"):
        assert prepared.title == "downloadAdded 通知"
        assert prepared.text == "业务操作已完成"
        assert prepared.rich_message is None
        assert frozen.title == "" and frozen.rich_message == rich_source
    else:
        assert prepared is frozen
        source, rich_message_format, _fallback = TelegramTemplateFormat().rich_payload(prepared)
        assert TelegramTemplateFormat().encode(source, rich_message_format)
    assert prepared.delivery_connection == message.delivery_connection
    assert prepared.collect_delivery_results() is receipts
    assert prepared.content_generated is True


def test_shared_telegram_format_keeps_structured_body_and_host_link() -> None:
    """
    仅改标题保留结构化正文和系统详情入口，结构化标题随之替换；改普通正文后不再采用旧结构化富文。
    """
    from app.adapters.external.telegram import TelegramTemplateFormat
    from app.application.messaging.template.render import render_content
    from app.schemas.message import NotificationBlock, NotificationContent
    from app.schemas.notification import NotificationTemplate

    formatter = TelegramTemplateFormat()
    message = Message(
        ctype=ContentType.DownloadAdded, title="原标题", text="普通回退",
        link="https://example.test/history/电影",
        rich_content=NotificationContent(title="系统标题", blocks=[NotificationBlock(text="系统段落")]),
    )
    title_only = render_content(message, NotificationTemplate(title="新标题"), {})
    source, rich_message_format, fallback = formatter.rich_payload(title_only)
    assert rich_message_format == "html"
    assert "<h3>新标题</h3>" in source and "系统标题" not in source
    assert message.rich_content.title == "系统标题"
    assert "系统段落" in source and "系统段落" in fallback and "<" not in fallback
    assert source.count("查看详情</a>") == 1
    assert 'href="https://example.test/history/%E7%94%B5%E5%BD%B1"' in source
    assert formatter.encode(source, rich_message_format)
    replaced = render_content(message, NotificationTemplate(text="新正文"), {})
    assert replaced.text == "新正文"
    assert formatter.rich_payload(replaced)[0] is None
    assert message.rich_content is not None


def test_reply_business_notification_renders_before_freezing(notification_templates) -> None:
    """
    交互回复作用域中的业务通知在首次冻结前仍执行场景模板渲染。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "downloadAdded": {"title": "回复 {{ title_year }}", "text": "开始下载"},
    })
    message = Message(ctype=ContentType.DownloadAdded, delivery_kind="reply")
    rendered = MessageTemplateHelper.render(message, **MUSIC_CONTEXT)
    assert rendered.title == "回复 晴天 (2003)"
    assert rendered.text == "开始下载"
    assert rendered.delivery_kind == "reply"
    assert rendered.content_generated is True


def _plugin_message(**changes) -> Message:
    """
    构造插件经 SDK 发送、带通知类型和结构化内容的消息。
    """
    from app.schemas.message import NotificationContent, NotificationField, PluginNoticeRef

    values = {
        "ctype": ContentType.PluginMessage, "title": "订阅已暂停", "text": "原因：无资源",
        "rich_content": NotificationContent(fields=[NotificationField("原因", "无资源")]),
        "plugin_notice": PluginNoticeRef(
            plugin_id="SubscribeAssistant", instance_id="SubscribeAssistantCopy", plugin_name="订阅助手分身", type="pause",
        ),
    }
    values.update(changes)
    return Message(**values)


def test_plugin_message_without_templates_is_sent_unchanged(notification_templates) -> None:
    """
    未配置插件通知模板时保留插件原文字和结构化内容，不冻结为模板结果。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, {"downloadAdded": {"title": "下载"}})
    message = _plugin_message()
    rendered = MessageTemplateHelper.render(message, current_time="2026-12-16 08:00:00")
    assert (rendered.title, rendered.text) == ("订阅已暂停", "原因：无资源")
    assert rendered.rich_content == message.rich_content
    assert rendered.content_generated is False


def test_plugin_override_merges_with_common_template_by_source_plugin(notification_templates) -> None:
    """
    分身按源插件 ID 选择覆盖，覆盖字段逐项替换通用模板，其他插件只用通用模板。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "pluginMessage": {"title": "[{{ notice.plugin_name }}] {{ notice.title }}", "text": "{{ notice.text }}"},
        "pluginMessage:SubscribeAssistant": {
            "text": "{% if notice.type == 'pause' %}暂停 {{ title_year }} 第{{ season }}季{% endif %}"
                    "{% for item in notice.fields %}\n{{ item.label }}={{ item.value }}{% endfor %}",
        },
    })
    media = MediaInfo(title="示例剧", year="2026", type=MediaType.TV)
    rendered = MessageTemplateHelper.render(_plugin_message(), mediainfo=media, season=2)
    assert rendered.title == "[订阅助手分身] 订阅已暂停"
    assert rendered.text == "暂停 示例剧 (2026) 第2季\n原因=无资源"
    assert rendered.rich_content is None and rendered.content_generated is True
    other = _plugin_message(plugin_notice=_plugin_message().plugin_notice.model_copy(update={"plugin_id": "Other"}))
    assert MessageTemplateHelper.render(other, season=2).text == "原因：无资源"


def test_plugin_template_failure_keeps_original_message(notification_templates) -> None:
    """
    模板渲染失败时发送插件原消息，不改写为场景提示，也不清空结构化内容。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, {
        "pluginMessage": {"text": "{{ 1 / 0 }}"},
    })
    message = _plugin_message()
    rendered = MessageTemplateHelper.render(message, current_time="2026-12-16 08:00:00")
    assert rendered is message
    assert rendered.rich_content is not None and rendered.content_generated is False
