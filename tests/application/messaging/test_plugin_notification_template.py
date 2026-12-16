"""
插件通知模板的配置键、逐字段合并、插件变量和通知类型声明规则。
"""

import pytest
from markupsafe import Markup

from app.application.messaging.template.plugin import plugin_notice_variables, validate_plugin_template_vars
from app.application.messaging.template.render import MAX_TEMPLATE_KEYS, select_template, validate_templates
from app.schemas.message import (
    Message,
    NotificationBlock,
    NotificationContent,
    NotificationField,
    NotificationLink,
    PluginNoticeRef,
    PluginNotificationSample,
    PluginNotificationType,
)
from app.schemas.types import ContentType


class _Count(int):
    """
    整数子类，模板变量只接受精确的 JSON 标量类型。
    """


class _Key(str):
    """
    字符串子类，模板变量的字典键只接受精确的字符串类型。
    """


def test_plugin_keys_are_saved_and_empty_overrides_are_dropped() -> None:
    """
    通用插件模板与插件覆盖一起保存，未设置任何字段的插件覆盖不写入配置。
    """
    saved = validate_templates({
        "pluginMessage": {"title": "{{ notice.title }}"},
        "pluginMessage:AutoSignIn": {"text": "{% if notice.type == 'failed' %}失败{% endif %}{{ notice.text }}"},
        "pluginMessage:Unused": {},
        "downloadAdded": {"title": "{{ title_year }}"},
    })
    assert saved == {
        "pluginMessage": {"title": "{{ notice.title }}"},
        "pluginMessage:AutoSignIn": {"text": "{% if notice.type == 'failed' %}失败{% endif %}{{ notice.text }}"},
        "downloadAdded": {"title": "{{ title_year }}"},
    }


@pytest.mark.parametrize("key", [
    "pluginMessage:", "pluginMessage:1Plugin", "pluginMessage:Bad-Id", "pluginMessage:" + "A" * 129, "unknownScene",
])
def test_invalid_template_keys_are_rejected(key: str) -> None:
    """
    插件覆盖键必须带合法的源插件 ID，其他键必须是既有场景。
    """
    with pytest.raises(ValueError):
        validate_templates({key: {"title": "标题"}})


def test_override_syntax_error_names_the_override_key() -> None:
    """
    插件覆盖的模板错误在诊断中写明完整的覆盖键，便于定位到具体插件。
    """
    with pytest.raises(ValueError, match=r"pluginMessage:Demo\.text 第 1 行语法错误"):
        validate_templates({"pluginMessage:Demo": {"text": "{% if %}"}})


def test_template_key_count_is_bounded() -> None:
    """
    插件覆盖累积超过上限时整份配置被拒绝，空覆盖不计入。
    """
    within = {f"pluginMessage:Plugin{index}": {"title": "标题"} for index in range(MAX_TEMPLATE_KEYS)}
    within["pluginMessage:Empty"] = {}
    assert len(validate_templates(within)) == MAX_TEMPLATE_KEYS
    with pytest.raises(ValueError, match="最多"):
        validate_templates({**within, "pluginMessage:Extra": {"title": "标题"}})


def test_merged_override_must_keep_a_plain_text_source() -> None:
    """
    插件覆盖与通用模板合并后标题和正文都为空时保存失败，诊断指向完整的覆盖键。
    """
    with pytest.raises(ValueError, match="pluginMessage:Demo 需要可发送的标题或普通正文"):
        validate_templates({"pluginMessage": {"text": ""}, "pluginMessage:Demo": {"title": ""}})
    assert validate_templates({"pluginMessage": {"text": ""}, "pluginMessage:Demo": {"rich_message": "<b>x</b>"}})


def test_select_template_merges_override_fields_over_common_template() -> None:
    """
    插件覆盖逐字段覆盖通用模板，未覆盖的字段继承通用模板，其他插件只用通用模板。
    """
    templates = {
        "pluginMessage": {"title": "通用标题", "text": "通用正文"},
        "pluginMessage:Demo": {"text": "插件正文", "rich_message": ""},
    }
    merged = select_template(templates, ContentType.PluginMessage, "Demo")
    assert merged.model_dump(exclude_unset=True) == {"title": "通用标题", "text": "插件正文", "rich_message": ""}
    other = select_template(templates, ContentType.PluginMessage, "Other")
    assert other.model_dump(exclude_unset=True) == {"title": "通用标题", "text": "通用正文"}
    assert not select_template({}, ContentType.PluginMessage, "Demo").model_fields_set


def test_notice_variables_expose_plugin_identity_and_structured_content() -> None:
    """
    notice 汇总插件身份、通知类型、原始文字和结构化内容，缺失文字为空串。
    """
    message = Message(
        title="签到完成", ctype=ContentType.PluginMessage,
        rich_content=NotificationContent(
            title="站点签到汇总",
            fields=[NotificationField("站点", "示例站", full_width=True)],
            links=[NotificationLink("详情", "https://example.test/detail")],
            blocks=[NotificationBlock(title="明细", text="成功 3 个", collapsed=True)],
            footer="来源：签到分身",
        ),
        plugin_notice=PluginNoticeRef(plugin_id="AutoSignIn", instance_id="AutoSignInCopy", plugin_name="签到分身", type="summary"),
    )
    notice = plugin_notice_variables(message)
    assert notice == {
        "title": "签到完成", "text": "", "content_title": "站点签到汇总", "image": "", "link": "",
        "plugin_id": "AutoSignIn", "instance_id": "AutoSignInCopy", "plugin_name": "签到分身", "type": "summary",
        "fields": [{"label": "站点", "value": "示例站", "full_width": True}],
        "links": [{"label": "详情", "url": "https://example.test/detail"}],
        "blocks": [{"title": "明细", "text": "成功 3 个", "collapsed": True}],
        "footer": "来源：签到分身",
    }


def test_plugin_template_vars_accept_json_data_only() -> None:
    """
    插件变量只接受可直接读取的名称和 JSON 数据，返回与调用方隔离的副本。
    """
    source = {"season": 2, "ratio": 1.5, "tags": ("a", "b"), "detail": {"ok": True, "items": [None]}}
    copied = validate_plugin_template_vars(source)
    assert copied == {"season": 2, "ratio": 1.5, "tags": ["a", "b"], "detail": {"ok": True, "items": [None]}}
    copied["detail"]["ok"] = False
    assert source["detail"]["ok"] is True


@pytest.mark.parametrize("variables", [
    {"_private": 1}, {"notice": "覆盖"}, {"mediainfo": {}}, {"meta": 1}, {"include_raw_objects": True},
    {"bad-name": 1}, {"range": 1}, {"value": object()}, {"value": float("nan")}, {"value": {1: "x"}},
    {"instance_name": "覆盖"}, {"value": Markup("<b>x</b>")}, {"value": [Markup("<b>x</b>")]},
    {"value": _Count(1)}, {"value": {_Key("k"): 1}},
])
def test_plugin_template_vars_reject_reserved_names_and_objects(variables: dict) -> None:
    """
    保留名、私有名、不能直接读取的名称和非 JSON 取值都会被拒绝。
    """
    with pytest.raises(ValueError):
        validate_plugin_template_vars(variables)


@pytest.mark.parametrize("notice_type", ["", "Pause", "1pause", "pause-now", "a" * 33])
def test_notification_type_declaration_rejects_unusable_types(notice_type: str) -> None:
    """
    类型声明与发送共用小写标识规则。
    """
    with pytest.raises(ValueError):
        PluginNotificationType(type=notice_type, name="类型")


def test_sample_media_scene_must_be_an_existing_scene() -> None:
    """
    样本只能借用四个既有场景的真实记录，插件通知自身不能作为来源。
    """
    assert PluginNotificationSample(title="样本", media_scene=ContentType.SubscribeComplete)
    with pytest.raises(ValueError):
        PluginNotificationSample(title="样本", media_scene=ContentType.PluginMessage)


@pytest.mark.parametrize("fields", [
    {"name": None}, {"name": " "}, {"name": 1}, {"description": 1},
    {"sample": {"title": "样本"}}, {"sample": "样本"},
])
def test_notification_type_declaration_rejects_wrong_field_types(fields: dict) -> None:
    """
    名称、说明和样本的类型错误在声明时被拒绝，不进入目录和预览。
    """
    with pytest.raises(ValueError):
        PluginNotificationType(**{"type": "summary", "name": "汇总", **fields})


@pytest.mark.parametrize("fields", [
    {"title": None}, {"text": 1}, {"image": b"x"}, {"content": {"title": "x"}}, {"variables": [("a", 1)]},
])
def test_sample_rejects_wrong_field_types(fields: dict) -> None:
    """
    样本字段类型错误在声明时被拒绝。
    """
    with pytest.raises(ValueError):
        PluginNotificationSample(**{"title": "样本", **fields})
