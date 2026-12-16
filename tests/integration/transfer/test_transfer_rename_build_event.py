#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""
TransferRenameBuild 事件的单元测试。

通过 patch ``eventmanager.send_event`` 模拟链上插件处理器，避免依赖
MoviePilot 的"插件实例反查"机制（``__get_class_instance`` 要求 handler 位于
``app.<plugin>`` 模块内）。覆盖以下关键路径：

1. 插件就地 mutate ``rename_dict`` 后，主程序首次渲染读取到补充字段；
2. 插件用"返回新 dict"的方式（替换 ``event_data.rename_dict`` 引用）也能生效；
3. 没有任何监听者时（``send_event`` 返回 None），渲染输出与改造前完全一致；
4. ``get_rename_path`` 把正确的 ``source_path`` / ``source_item`` / ``template_string``
   注入到 ``TransferRenameBuildEventData``，便于插件做条件早退。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from jinja2 import Template
from jinja2.exceptions import SecurityError

from app.application.messaging.message import TemplateHelper
from app.domain.context import MediaInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo
from app.modules.filemanager.transhandler import TransHandler
from app.runtime.config import ConfigModel
from app.runtime.events import Event
from app.schemas.event import TransferRenameBuildEventData
from app.schemas.types import ChainEventType, MediaType

# 只有插件补充 effect 或 codec 时才输出对应片段，用于验证事件修改在首次渲染生效。
TEMPLATE = "{{title}}{% if effect %} {{effect}}{% endif %}{% if codec %} {{codec}}{% endif %}"


def _make_event(event_type: ChainEventType, data) -> Event:
    """
    构造真实 dispatcher 返回的 Event 对象，便于和生产代码读取路径对齐。
    """
    return Event(event_type=event_type.value, event_data=data)


def test_in_place_field_supplement_takes_effect() -> None:
    """
    插件就地补充重命名字段后，首次渲染即使用补充值。
    """
    captured = {}

    def fake_send_event(event_type, data, **_kwargs):
        """
        模拟插件就地补充字段，并记录事件携带的模板与来源路径。
        """
        if event_type is ChainEventType.TransferRenameBuild:
            assert isinstance(data, TransferRenameBuildEventData)
            captured["template_string"] = data.template_string
            captured["source_path"] = data.source_path
            # 模拟插件就地补充字段
            data.rename_dict["effect"] = "SDR"
            return _make_event(event_type, data)
        return _make_event(event_type, data)

    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        side_effect=fake_send_event,
    ):
        path = TransHandler.get_rename_path(
            template_string=TEMPLATE,
            rename_dict={"title": "Foo"},
            source_path="/downloads/foo.mkv",
        )

    assert path.as_posix() == "Foo SDR"
    assert captured["template_string"] == TEMPLATE
    assert captured["source_path"] == "/downloads/foo.mkv"


def test_returning_new_dict_reference_is_respected() -> None:
    """
    模拟插件用"完整替换 rename_dict 引用"的写法，验证 get_rename_path 在事件
    返回后会重新取引用，新 dict 中的字段也能被首次渲染读到。
    """

    def fake_send_event(event_type, data, **_kwargs):
        """
        模拟插件替换重命名字典引用后返回事件。
        """
        if event_type is ChainEventType.TransferRenameBuild:
            new_dict = dict(data.rename_dict)
            new_dict["codec"] = "H265"
            data.rename_dict = new_dict
        return _make_event(event_type, data)

    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        side_effect=fake_send_event,
    ):
        path = TransHandler.get_rename_path(
            template_string=TEMPLATE,
            rename_dict={"title": "Foo"},
            source_path="/downloads/foo.mkv",
        )

    assert path.as_posix() == "Foo H265"


def test_no_listeners_yields_unchanged_render() -> None:
    """
    监听者缺席时 send_event 返回 None；get_rename_path 应跳过引用刷新并按原
    rename_dict 渲染，行为与改造前完全一致。
    """

    def fake_send_event(event_type, _data, **_kwargs):
        # 真实 dispatcher 在无 enabled handler 时返回 None
        """
        模拟没有监听者时事件分发返回 None。
        """
        return None

    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        side_effect=fake_send_event,
    ):
        path = TransHandler.get_rename_path(
            template_string=TEMPLATE,
            rename_dict={"title": "Foo"},
            source_path="/downloads/foo.mkv",
        )

    assert path.as_posix() == "Foo"


def test_event_data_carries_source_metadata() -> None:
    """
    即便没有 source_path（recommend_name 预览场景），事件仍会触发，但
    ``source_path`` / ``source_item`` 都为 None，供插件自行早退。
    """
    captured = {}

    def fake_send_event(event_type, data, **_kwargs):
        """
        记录重命名事件上下文并返回模拟的分发结果。
        """
        if event_type is ChainEventType.TransferRenameBuild:
            captured["source_path"] = data.source_path
            captured["source_item"] = data.source_item
        return _make_event(event_type, data)

    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        side_effect=fake_send_event,
    ):
        TransHandler.get_rename_path(
            template_string=TEMPLATE,
            rename_dict={"title": "Foo"},
        )

    assert captured["source_path"] is None
    assert captured["source_item"] is None


@pytest.mark.parametrize(
    "unsafe_template",
    [
        "{{ ''.__class__ }}",
        "{{ ''.__class__.__mro__[1].__subclasses__() }}",
        "{{ lipsum.__globals__ }}",
        "{{ __meta__.__class__.__mro__ }}",
        "{{ __mediainfo__.__dict__ }}",
    ],
)
def test_get_rename_path_rejects_unsafe_template_access(unsafe_template: str) -> None:
    """
    验证重命名模板访问内部对象属性时抛出 SecurityError 且不会执行后续事件。

    :param unsafe_template: 包含不安全属性访问的重命名模板
    """
    post_events = []

    def fake_send_event(event_type, data, **_kwargs):
        """
        记录事件触发顺序，确认沙箱拒绝后不会触发渲染后的路径调整事件。
        """
        post_events.append(event_type)
        return _make_event(event_type, data)

    rename_dict = {
        "title": "Demo",
        "__meta__": SimpleNamespace(title="Demo"),
        "__mediainfo__": SimpleNamespace(title="Demo"),
    }
    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        side_effect=fake_send_event,
    ):
        with pytest.raises(SecurityError):
            TransHandler.get_rename_path(
                template_string=unsafe_template,
                rename_dict=rename_dict,
            )

    assert post_events == [ChainEventType.TransferRenameBuild]


def test_get_rename_path_preserves_default_formats_and_raw_object_access() -> None:
    """
    验证默认电影/剧集/音乐重命名格式以及过滤器、循环和原始对象公开属性读取均保持兼容。
    """
    defaults = ConfigModel()
    movie_meta = MetaInfo("The.Matrix.1999.1080p.BluRay.x265.mkv")
    movie_media = MediaInfo(title="黑客帝国", year="1999", type=MediaType.MOVIE)
    movie_ctx = TemplateHelper().builder.build(
        meta=movie_meta,
        mediainfo=movie_media,
        file_extension=".mkv",
    )

    tv_meta = MetaInfo("Severance.S01E02.2160p.WEB-DL.mkv")
    tv_media = MediaInfo(title="人生切割术", year="2022", type=MediaType.TV)
    tv_ctx = TemplateHelper().builder.build(
        meta=tv_meta,
        mediainfo=tv_media,
        file_extension=".mkv",
    )

    music_meta = MetaMusic("01 - Song.flac")
    music_meta.track_number = 1
    music_meta.disc_number = 2
    music_meta.total_discs = 2
    music_media = MusicInfo(
        title="Song",
        album="Album",
        artists=["Artist"],
        album_artist="Album Artist",
        year="2024",
    )
    music_ctx = TemplateHelper().builder.build(
        meta=music_meta,
        mediainfo=music_media,
        file_extension=".flac",
    )

    custom_template = (
        "{{ __mediainfo__.title|replace(' ', '.') }}"
        "/{{ __meta__.resource_pix }}"
        "{% for part in ['A', 'B'] %}_{{ part }}{% endfor %}{{ fileExt }}"
    )

    with patch(
        "app.modules.filemanager.transhandler.eventmanager.send_event",
        return_value=None,
    ):
        for template_str, ctx in (
            (defaults.MOVIE_RENAME_FORMAT, movie_ctx),
            (defaults.TV_RENAME_FORMAT, tv_ctx),
            (defaults.MUSIC_RENAME_FORMAT, music_ctx),
            (custom_template, movie_ctx),
        ):
            rendered = TransHandler.get_rename_path(
                template_string=template_str,
                rename_dict=ctx,
            )
            assert rendered == Path(Template(template_str).render(ctx))
