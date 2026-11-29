"""
验证消息渠道中的媒体候选交互、音乐命令和能力回退。
"""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app.application.messaging.interaction import InteractionContext
from app.application.messaging.media import media_interaction_manager
from app.application.messaging.plugin import (
    PluginInputInteractionHandler,
    plugin_input_interaction_manager,
)
from app.chain.interaction import MediaInteractionChain
from app.chain.message import MessageChain
from app.domain.context import Context, MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo
from app.runtime.events import EventManager

# 此用例覆盖运行时惰性导出，静态检查无法解析该公开入口。
from app.schemas import IncomingMessage, TransferDirectoryConf  # pylint: disable=no-name-in-module
from app.schemas.mediaserver import NotExistMediaInfo
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    MUSIC_ENTITY_RECORDING,
    EventType,
    MediaSource,
    MediaType,
    NotificationChannel,
)


@pytest.fixture(autouse=True)
def clear_media_interactions():
    """
    清理媒体交互状态，避免用例之间共享内存会话。
    """
    yield
    media_interaction_manager.clear()
    plugin_input_interaction_manager.clear()


@pytest.fixture(autouse=True)
def mock_default_media_search():
    """
    未显式验证搜索结果的消息路由用例不访问真实媒体元数据服务
    """
    with patch(
        "app.chain.media.MediaChain.search",
        side_effect=lambda title: (_build_meta(title), []),
    ):
        yield


def _build_meta(name: str) -> MetaBase:
    """
    构造媒体识别元数据。
    """
    meta = MetaBase(name)
    meta.name = name
    meta.begin_season = 1
    return meta


@pytest.mark.parametrize(
    ("text", "action", "query"),
    [
        ("音乐 搜索 周杰伦 晴天", "MusicSearch", "周杰伦 晴天"),
        ("搜歌 周杰伦 晴天", "MusicSearch", "周杰伦 晴天"),
        ("下载音乐 周杰伦 晴天", "MusicReSearch", "周杰伦 晴天"),
        ("订阅音乐 周杰伦 晴天", "MusicSubscribe", "周杰伦 晴天"),
        ("音乐 洗版 周杰伦 晴天", "MusicReSubscribe", "周杰伦 晴天"),
    ],
)
def test_resolve_explicit_music_message_actions(text, action, query):
    """
    显式音乐前缀应路由到相应音乐操作并保留检索词。
    """
    assert MediaInteractionChain._resolve_action(text) == (action, query)


def test_message_routes_music_search_when_agent_is_disabled():
    """
    未启用智能助手时，消息渠道音乐搜索应创建音乐候选交互。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=False)
    candidates = [
        MusicInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="recording-1",
            title="晴天",
            artists=["周杰伦"],
        ),
        MusicInfo(
            media_source=MediaSource.MusicBrainz,
            media_id="album-1",
            music_type=MUSIC_ENTITY_ALBUM,
            title="叶惠美",
            artists=["周杰伦"],
        ),
    ]

    with (
        patch(
            "app.chain.interaction.MediaChain.search_music",
            return_value=candidates,
        ) as search_music,
        patch(
            "app.chain.interaction.MediaInteractionChain._render_interaction"
        ),
    ):
        chain._handle_message_core(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="music-user",
            username="tester",
            text="音乐 搜索 周杰伦 晴天",
        )

    search_music.assert_called_once_with(
        query="周杰伦 晴天",
        limit=20,
        music_types=(MUSIC_ENTITY_RECORDING, MUSIC_ENTITY_ALBUM),
    )
    request = media_interaction_manager.get_by_user("music-user")
    assert request is not None
    assert request.action == "MusicSearch"
    assert request.keyword == "周杰伦 晴天"
    assert request.items == candidates


def test_music_candidates_are_presented_as_text_for_plain_message_channel():
    """
    不支持媒体卡片的消息渠道应以编号文本展示单曲和专辑候选。
    """
    chain = MediaInteractionChain()
    request = media_interaction_manager.create_or_replace(
        user_id="music-user",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="MusicSearch",
        keyword="周杰伦 晴天",
        title="周杰伦 晴天",
        meta=MetaMusic.parse_query("周杰伦 晴天"),
        items=[
            MusicInfo(title="晴天", artists=["周杰伦"]),
            MusicInfo(
                music_type=MUSIC_ENTITY_ALBUM,
                title="叶惠美",
                artists=["周杰伦"],
            ),
        ],
    )

    with patch.object(chain, "post_message") as post_message:
        chain._post_medias_message(
            request=request,
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="music-user",
        )

    notification = post_message.call_args.args[0]
    assert "请回复对应数字选择" in notification.title
    assert notification.buttons is None
    assert notification.parse_mode == ""
    assert "1. [单曲] 晴天 — 周杰伦" in notification.text
    assert "2. [专辑] 叶惠美 — 周杰伦" in notification.text


@pytest.mark.parametrize("channel", [NotificationChannel.Wechat, NotificationChannel.Telegram])
def test_music_torrents_show_original_titles_and_keep_selection(channel):
    """
    音乐资源选择显示原始音乐标题，并保留当前渠道的序号或按钮操作。
    """
    chain = MediaInteractionChain()
    album = MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="album-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        artists=["周杰伦"],
    )
    request = media_interaction_manager.create_or_replace(
        user_id="music-user",
        channel=channel,
        source="music-test",
        username="tester",
        action="MusicReSearch",
        keyword="周杰伦 叶惠美",
        title="叶惠美",
        meta=MetaMusic.parse_query("周杰伦 叶惠美"),
        items=[],
    )
    request.current_media = album
    request.phase = "torrent"
    request.items = [
        Context(
            media_info=album,
            meta_info=MetaMusic.parse_resource("周杰伦 - 叶惠美 FLAC 24bit 96kHz"),
            torrent_info=TorrentInfo(
                title="周杰伦 - 叶惠美 FLAC 24bit 96kHz",
                site_name="TestSite",
                size=1024,
                seeders=10,
            ),
        )
    ]

    with (
        patch.object(chain, "post_message") as post_message,
        patch.object(chain, "post_torrents_message") as post_torrents_message,
    ):
        chain._post_torrents_message(
            request=request,
            channel=channel,
            source="music-test",
            userid="music-user",
        )

    notification = post_message.call_args.args[0]
    assert "1.【TestSite】周杰伦 - 叶惠美 FLAC 24bit 96kHz" in notification.text
    assert notification.parse_mode == ""
    assert notification.link == chain.runtime_config.resource_url
    assert "0: 自动选择" in notification.title or notification.buttons
    if notification.buttons:
        assert any(
            button["callback_data"].endswith(":download:1")
            for row in notification.buttons for button in row
        )
    post_torrents_message.assert_not_called()


def test_music_subscription_selection_preserves_selected_music_type():
    """
    选择音乐专辑创建订阅时应将实体类型传给订阅链。
    """
    chain = MediaInteractionChain()
    album = MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="album-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        artists=["周杰伦"],
    )
    request = media_interaction_manager.create_or_replace(
        user_id="music-user",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="MusicSubscribe",
        keyword="周杰伦 叶惠美",
        title="叶惠美",
        meta=MetaMusic.parse_query("周杰伦 叶惠美"),
        items=[album],
    )

    with (
        patch(
            "app.chain.interaction.DownloadChain.get_no_exists_info",
            return_value=(False, None),
        ),
        patch("app.chain.interaction.SubscribeChain.add") as add_subscribe,
        patch.object(chain.user_repository, "find_name_by_bindings", return_value=None),
    ):
        chain.handle_text_interaction(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="music-user",
            username="tester",
            text="1",
        )

    assert request.current_media is album
    assert add_subscribe.call_args.kwargs["music_type"] == MUSIC_ENTITY_ALBUM


def test_auto_download_fallback_subscription_preserves_music_type():
    """
    音乐自动下载未完成时补建订阅应保留单曲或专辑实体类型。
    """
    chain = MediaInteractionChain()
    album = MusicInfo(
        media_source=MediaSource.MusicBrainz,
        media_id="album-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        artists=["周杰伦"],
    )
    request = media_interaction_manager.create_or_replace(
        user_id="music-user",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="MusicSearch",
        keyword="周杰伦 叶惠美",
        title="叶惠美",
        meta=MetaMusic.parse_query("周杰伦 叶惠美"),
        items=[album],
    )
    request.current_media = album

    with (
        patch(
            "app.chain.interaction.DownloadChain.get_no_exists_info",
            return_value=(False, None),
        ),
        patch(
            "app.chain.interaction.DownloadChain.batch_download",
            return_value=([], [object()]),
        ),
        patch("app.chain.interaction.SubscribeChain.add") as add_subscribe,
        patch.object(chain.user_repository, "find_name_by_bindings", return_value=None),
    ):
        chain._auto_download(
            request=request,
            cache_list=[],
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="music-user",
            username="tester",
        )

    assert add_subscribe.call_args.kwargs["music_type"] == MUSIC_ENTITY_ALBUM


def _build_context(title: str = "星际穿越") -> Context:
    """
    构造可用于媒体交互下载测试的资源上下文。
    """
    return Context(
        meta_info=_build_meta(title),
        media_info=MediaInfo(
            type=MediaType.MOVIE,
            title=title,
            year="2014",
            tmdb_id=1,
        ),
        torrent_info=TorrentInfo(
            title=f"{title}.2014.1080p",
            site_name="TestSite",
            enclosure="https://example.com/demo.torrent",
            seeders=10,
        ),
    )


def _build_tv_context(title: str = "葬送的芙莉莲") -> Context:
    """
    构造可用于媒体交互下载测试的电视剧上下文。
    """
    return Context(
        meta_info=_build_meta(title),
        media_info=MediaInfo(
            type=MediaType.TV,
            title=title,
            year="2023",
            tmdb_id=2,
            category="动漫",
        ),
        torrent_info=TorrentInfo(
            title=f"{title}.S01.1080p",
            site_name="TestSite",
            enclosure="https://example.com/demo-tv.torrent",
            seeders=10,
        ),
    )


def _build_download_dirs() -> list[TransferDirectoryConf]:
    """
    构造不同媒体类型各一个下载目录的配置。
    """
    return [
        TransferDirectoryConf(
            name="电影下载",
            storage="local",
            download_path="/downloads/movies",
            priority=1,
            media_type=MediaType.MOVIE.value,
        ),
        TransferDirectoryConf(
            name="动画下载",
            storage="rclone",
            download_path="/media/anime",
            priority=2,
            media_type=MediaType.TV.value,
            media_category="动漫",
        ),
    ]


def _build_multiple_movie_download_dirs() -> list[TransferDirectoryConf]:
    """
    构造多个匹配电影类型的下载目录配置。
    """
    return [
        TransferDirectoryConf(
            name="电影下载",
            storage="local",
            download_path="/downloads/movies",
            priority=1,
            media_type=MediaType.MOVIE.value,
        ),
        TransferDirectoryConf(
            name="4K电影下载",
            storage="local",
            download_path="/downloads/uhd-movies",
            priority=2,
            media_type=MediaType.MOVIE.value,
        ),
        TransferDirectoryConf(
            name="动画下载",
            storage="rclone",
            download_path="/media/anime",
            priority=3,
            media_type=MediaType.TV.value,
            media_category="动漫",
        ),
    ]


def _build_single_download_dir() -> list[TransferDirectoryConf]:
    """
    构造只有一个下载目录的配置。
    """
    return [
        TransferDirectoryConf(
            name="默认下载",
            storage="local",
            download_path="/downloads",
            priority=1,
        ),
    ]


def test_rebuild_download_scope_keeps_special_season_zero():
    """
    重新下载特别季时只能重建季 0 范围，不能扩展为整部剧的所有季。
    """
    meta = _build_meta("测试剧")
    meta.begin_season = 0
    mediainfo = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="1",
        type=MediaType.TV,
        title="测试剧",
        year="2026",
        tmdb_id=1,
        seasons={0: [1, 2], 1: [1, 2, 3]},
    )

    no_exists = MediaInteractionChain._get_noexits_info(meta, mediainfo)

    assert list(no_exists["tmdb:1"]) == [0]
    assert no_exists["tmdb:1"][0].total_episode == 2


def test_message_routes_text_reply_to_media_interaction_before_ai():
    """
    已有传统媒体交互时，用户回复应优先交给传统交互处理。
    """
    chain = MessageChain()
    chain.runtime_config = replace(
        chain.runtime_config,
        ai_agent_enable=True,
        ai_agent_global=True,
    )
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[MediaInfo(title="星际穿越", year="2014")],
    )
    assert request is not None

    with (
        patch.object(chain, "_record_user_message"),
        patch(
            "app.chain.interaction.MediaInteractionChain.handle_text_interaction",
            return_value=True,
        ) as handle_text,
        patch.object(chain, "_handle_ai_message") as handle_ai,
    ):
        chain.handle_message(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="10001",
            username="tester",
            text="1",
        )

    handle_text.assert_called_once()
    handle_ai.assert_not_called()


def test_message_process_preserves_parser_message_id_context():
    """
    消息链不按渠道解释 message_id，只透传解析器给出的原消息上下文。
    """
    chain = MessageChain()
    incoming = IncomingMessage(
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        userid="10001",
        username="tester",
        text="东张西望",
        message_id=101,
        chat_id="chat-a",
        reply_to_message_id=99,
    )

    with (
        patch.object(chain, "message_parser", return_value=incoming),
        patch.object(chain, "handle_message") as handle_message,
    ):
        chain.process(body=None, form=None, args={"source": "telegram-test"})

    handle_message.assert_called_once()
    kwargs = handle_message.call_args.kwargs
    assert kwargs["original_message_id"] == 101
    assert kwargs["original_chat_id"] == "chat-a"
    assert kwargs["reply_to_message_id"] == 99


def test_message_process_keeps_callback_message_id_as_edit_context():
    """
    按钮回调的 message_id 仍应作为机器人原消息 ID 传递，供编辑原消息使用。
    """
    chain = MessageChain()
    incoming = IncomingMessage(
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        userid="10001",
        username="tester",
        text="CALLBACK:demo",
        is_callback=True,
        message_id=101,
        chat_id="chat-a",
    )

    with (
        patch.object(chain, "message_parser", return_value=incoming),
        patch.object(chain, "handle_message") as handle_message,
    ):
        chain.process(body=None, form=None, args={"source": "telegram-test"})

    handle_message.assert_called_once()
    kwargs = handle_message.call_args.kwargs
    assert kwargs["original_message_id"] == 101
    assert kwargs["original_chat_id"] == "chat-a"


def test_message_process_preserves_non_telegram_plain_message_id():
    """
    非 Telegram 渠道保持旧行为，普通消息 ID 仍向下传递给渠道实现自行解释。
    """
    chain = MessageChain()
    incoming = IncomingMessage(
        channel=NotificationChannel.Slack,
        source="slack-test",
        userid="10001",
        username="tester",
        text="hello",
        message_id="slack-message-ts",
        chat_id="slack-channel",
    )

    with (
        patch.object(chain, "message_parser", return_value=incoming),
        patch.object(chain, "handle_message") as handle_message,
    ):
        chain.process(body=None, form=None, args={"source": "slack-test"})

    handle_message.assert_called_once()
    kwargs = handle_message.call_args.kwargs
    assert kwargs["original_message_id"] == "slack-message-ts"
    assert kwargs["original_chat_id"] == "slack-channel"


def test_handle_message_keeps_legacy_positional_images_argument():
    """
    新增 reply_to_message_id 不应改变旧位置参数 images/audio/files 的含义。
    """
    chain = MessageChain()
    images = [IncomingMessage.MessageImage(ref="tg://file_id/photo-1")]

    with (
        patch(
            "app.chain.message.PluginInputInteractionHandler.handle_text",
            return_value=False,
        ),
        patch.object(chain, "_mark_message_processing_started", return_value=None),
        patch.object(chain, "_mark_message_processing_finished"),
        patch.object(chain, "_handle_message_core", return_value=False) as handle_core,
    ):
        chain.handle_message(
            NotificationChannel.Telegram,
            "telegram-test",
            "10001",
            "tester",
            "带图消息",
            None,
            "chat-a",
            images,
        )

    handle_core.assert_called_once()
    kwargs = handle_core.call_args.kwargs
    assert kwargs["images"] == images
    assert kwargs["reply_to_message_id"] is None


def test_plugin_input_session_captures_plain_text_before_media_interaction():
    """
    插件输入会话存在时，普通文本应派发给插件而不是媒体交互。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        prompt_id="prompt-1",
        payload={"step": "name"},
    )
    media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[MediaInfo(title="星际穿越", year="2014")],
    )

    with (
        patch.object(chain, "_record_user_message"),
        patch(
            "app.chain.interaction.MediaInteractionChain.handle_text_interaction",
            return_value=True,
        ) as handle_media,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="10001",
            username="tester",
            text="用户输入内容",
        )

    handle_media.assert_not_called()
    send_event.assert_called_once_with(
        EventType.MessageAction,
        {
            "plugin_id": "demo_plugin",
            "__mp_target_plugin_id": "demo_plugin",
            "text": f"plugin_input|{request.request_id}",
            "input_text": "用户输入内容",
            "userid": "10001",
            "channel": NotificationChannel.Wechat,
            "source": "wechat-test",
            "username": "tester",
            "chat_id": None,
            "reply_to_message_id": None,
            "prompt_id": "prompt-1",
            "input_session_id": request.request_id,
            "payload": {"step": "name"},
        },
    )
    assert plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Wechat) is None


def test_plugin_input_session_does_not_record_sensitive_text_history():
    """
    插件输入命中时不应先写入普通用户消息历史。
    """
    chain = MessageChain()
    plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    with patch.object(chain, "_record_user_message") as record_message, patch.object(chain.eventmanager, "send_event"):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="secret-value",
        )

    record_message.assert_not_called()


def test_plugin_input_session_captures_slash_like_text_before_commands():
    """
    插件输入会话中的 /path 文本不应被当成 slash 命令。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        prompt_id="path",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="/downloads/tv",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["text"] == f"plugin_input|{request.request_id}"
    assert payload["input_text"] == "/downloads/tv"
    assert payload["__mp_target_plugin_id"] == "demo_plugin"


def test_plugin_input_session_cancel_notifies_plugin_and_clears():
    """
    取消词应清理插件输入会话并通知目标插件。
    """
    chain = MessageChain()
    plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    with (
        patch.object(chain, "_record_user_message"),
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="取消",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["cancelled"] is True
    assert payload["__mp_target_plugin_id"] == "demo_plugin"
    post_message.assert_called_once()
    assert plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram) is None


def test_plugin_input_cancel_does_not_block_next_command():
    """
    取消输入后下一条 slash 命令应按正常命令路由处理。
    """
    chain = MessageChain()
    plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    with (
        patch.object(chain, "_record_user_message"),
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message"),
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="取消",
        )
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="/tvh",
        )

    assert send_event.call_args_list[0].args[0] == EventType.MessageAction
    assert send_event.call_args_list[1].args[0] == EventType.CommandExcute
    assert send_event.call_args_list[1].args[1]["cmd"] == "/tvh"


def test_plugin_input_session_ignores_non_text_messages():
    """
    图片/文件等非纯文本消息不应消费待输入会话。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )
    image = IncomingMessage.MessageImage(ref="https://example.invalid/image.jpg")

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="图片说明",
            images=[image],
        )

    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_session_ignores_none_text_messages():
    """
    文本为空时不应因 CALLBACK 检查崩溃或消费待输入会话。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )
    image = IncomingMessage.MessageImage(ref="https://example.invalid/image.jpg")

    handled = PluginInputInteractionHandler(
        messenger=chain,
        event_publisher=chain.eventmanager,
    ).handle_text(
        context=InteractionContext(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            user_id="10001",
            username="tester",
        ),
        text=None,
        images=[image],
    )

    assert handled is False
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )


def test_plugin_input_session_is_bound_to_user_and_channel():
    """
    同一用户不同渠道的插件输入会话互不匹配。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    assert plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Wechat) is None
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert plugin_input_interaction_manager.get_by_user("10002", NotificationChannel.Telegram) is None


def test_plugin_input_session_does_not_capture_other_channel_text():
    """
    生产消费路径也必须保持用户+渠道绑定。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="10001",
            username="tester",
            text="普通搜索",
        )

    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_session_does_not_capture_other_source_text():
    """
    同一渠道不同来源的插件输入会话互不匹配。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-bot-a",
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-bot-b",
            userid="10001",
            username="tester",
            text="普通搜索",
        )

    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-bot-a") == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_session_does_not_capture_other_chat_text():
    """
    同一用户同一 bot 的不同 chat 不应串扰插件输入会话。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="普通搜索",
            original_chat_id="chat-b",
        )

    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="真正输入",
            original_chat_id="chat-a",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_text"] == "真正输入"
    assert payload["chat_id"] == "chat-a"


def test_plugin_input_prompt_message_requires_matching_reply():
    """
    绑定提示消息 ID 的插件输入只应消费当前 ForceReply 回复。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-current",
        payload={"step": "keyword"},
    )

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="旧回复框文本",
            original_chat_id="chat-a",
            reply_to_message_id="prompt-old",
        )

    record_message.assert_called_once()
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="当前回复框文本",
            original_chat_id="chat-a",
            reply_to_message_id="prompt-current",
        )

    record_message.assert_not_called()
    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["input_text"] == "当前回复框文本"
    assert payload["reply_to_message_id"] == "prompt-current"
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        is None
    )


def test_plugin_input_prompt_message_matches_integer_reply_ids():
    """
    真实 Telegram message_id 为 int，应与内部 str 归一化后的 prompt_message_id 匹配。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id=10001,
        prompt_message_id=99,
        payload={"step": "keyword"},
    )

    with patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="翡翠台",
            original_chat_id=10001,
            reply_to_message_id=99,
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["input_text"] == "翡翠台"


def test_plugin_input_prompt_message_ignores_plain_text_without_reply():
    """
    用户未使用 ForceReply 回复框直接发文本时，绑定会话不应消费该文本。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-current",
        payload={"step": "keyword"},
    )

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="直接输入文本",
            original_chat_id="chat-a",
        )

    record_message.assert_called_once()
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_prompt_message_allows_direct_cancel_without_reply():
    """
    绑定 ForceReply 时，取消词应能直接结束会话，避免用户被残留回复框卡住。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-current",
        payload={"step": "keyword"},
    )

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="取消",
            original_chat_id="chat-a",
        )

    record_message.assert_not_called()
    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["cancelled"] is True
    post_message.assert_called_once()
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        is None
    )


def test_expired_prompt_message_cancel_text_falls_back_to_normal_search_without_notice():
    """
    绑定 ForceReply 过期后，即使输入取消词也应静默放行给普通文本链路。
    """
    chain = MessageChain()
    plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-expired",
        timeout_seconds=60,
    ).created_at = datetime.now() - timedelta(seconds=61)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "_handle_message_core", return_value=False) as handle_core,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="取消",
            original_chat_id="chat-a",
            reply_to_message_id="prompt-expired",
        )

    record_message.assert_called_once()
    handle_core.assert_called_once()
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        is None
    )


def test_plugin_input_prompt_message_requires_matching_chat_id():
    """
    绑定提示消息 ID 时还必须匹配 chat_id，避免跨聊天同号消息误消费。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-current",
        payload={"step": "keyword"},
    )

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="其他聊天同号回复",
            original_chat_id="chat-b",
            reply_to_message_id="prompt-current",
        )

    record_message.assert_called_once()
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_expired_prompt_message_input_falls_back_to_normal_search_without_notice():
    """
    回复过期 ForceReply 时不提示插件输入超时，交回普通文本搜索。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-expired",
        timeout_seconds=60,
    )
    request.created_at = datetime.now() - timedelta(seconds=61)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="过期回复框文本",
            original_chat_id="chat-a",
            reply_to_message_id="prompt-expired",
        )

    record_message.assert_called_once()
    post_message.assert_not_called()
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        is None
    )


def test_expired_prompt_message_without_reply_falls_back_and_clears_state():
    """
    绑定会话过期后，未命中回复框的文本也应放行并清理过期状态。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-expired",
        timeout_seconds=60,
    )
    request.created_at = datetime.now() - timedelta(seconds=61)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="过期后直接输入",
            original_chat_id="chat-a",
        )

    record_message.assert_called_once()
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        is None
    )


def test_plugin_input_chatless_session_keeps_legacy_chat_fallback():
    """
    旧插件未绑定 chat_id 时，同 source 消息仍可兼容消费。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="兼容输入",
            original_chat_id="chat-a",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["input_text"] == "兼容输入"


def test_plugin_input_wildcard_session_does_not_match_missing_source_with_chat():
    """
    chat fallback 不应把完全 wildcard 会话扩大到有渠道但缺来源的消息。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=None,
        source=None,
        username="tester",
    )

    assert plugin_input_interaction_manager.consume_by_user("10001", NotificationChannel.Telegram, None, "chat-a") == (
        None,
        None,
    )
    assert plugin_input_interaction_manager.get_by_user("10001", None, None) == request


def test_plugin_input_chat_bound_session_does_not_match_missing_chat():
    """
    绑定 chat_id 的会话不应被缺少 chat_id 的消息消费。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
    )

    assert plugin_input_interaction_manager.consume_by_user("10001", NotificationChannel.Telegram, "telegram-test") == (
        None,
        None,
    )
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )


def test_plugin_input_core_path_preserves_original_chat_id():
    """
    直接进入核心路由时也应保留 chat_id 绑定，避免防御路径漏掉插件输入。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
    )

    with patch.object(chain.eventmanager, "send_event") as send_event:
        chain._handle_message_core(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="核心路径输入",
            original_chat_id="chat-a",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["input_text"] == "核心路径输入"
    assert payload["chat_id"] == "chat-a"


def test_plugin_input_session_does_not_capture_missing_source_text():
    """
    来源缺失的入站消息不应捕获绑定到具体来源的输入会话。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-bot-a",
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source=None,
            userid="10001",
            username="tester",
            text="普通搜索",
        )

    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-bot-a") == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_session_does_not_capture_callback_payload():
    """
    待输入会话存在时，按钮回调仍应优先进入回调链而不是投递给插件。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
    )

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "_handle_callback", return_value=True) as handle_callback,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="CALLBACK:media:req:page-next",
            original_message_id="msg-1",
            original_chat_id="chat-a",
        )

    record_message.assert_not_called()
    handle_callback.assert_called_once()
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_session_expires_after_timeout():
    """
    插件输入会话超过 TTL 后不再匹配。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        timeout_seconds=120,
    )
    request.created_at = datetime.now() - timedelta(seconds=121)

    assert plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Wechat) is None


def test_plugin_input_session_expired_text_notifies_plugin_and_continues_routing():
    """
    过期插件输入遇到命令时应提示超时，并让命令继续正常路由。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        timeout_seconds=120,
    )
    request.created_at = datetime.now() - timedelta(seconds=121)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="/tvh",
        )

    record_message.assert_called_once()
    post_message.assert_called_once()
    assert send_event.call_count == 2
    event_type, payload = send_event.call_args_list[0].args
    assert event_type == EventType.MessageAction
    assert payload["expired"] is True
    assert payload["input_session_id"] == request.request_id
    command_type, command_payload = send_event.call_args_list[1].args
    assert command_type == EventType.CommandExcute
    assert command_payload["cmd"] == "/tvh"


def test_plugin_input_session_expired_sensitive_text_is_not_recorded_or_routed():
    """
    过期插件输入中的普通文本仍可能是敏感信息，应提示后吞掉。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        timeout_seconds=120,
    )
    request.created_at = datetime.now() - timedelta(seconds=121)

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="late-secret",
        )

    record_message.assert_not_called()
    post_message.assert_called_once()
    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["expired"] is True
    assert payload["input_session_id"] == request.request_id


def test_plugin_input_expired_text_after_cleanup_is_not_recorded_or_routed():
    """
    其他用户触发过期清理后，迟到的普通文本仍应按过期插件输入吞掉。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        timeout_seconds=120,
    )
    request.created_at = datetime.now() - timedelta(seconds=121)

    plugin_input_interaction_manager.create_or_replace(
        user_id="10002",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="other",
        timeout_seconds=120,
    )
    assert request.request_id not in plugin_input_interaction_manager._by_id

    with (
        patch.object(chain, "_record_user_message") as record_message,
        patch.object(chain.eventmanager, "send_event") as send_event,
        patch.object(chain, "post_message") as post_message,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="late-secret",
        )

    record_message.assert_not_called()
    post_message.assert_called_once()
    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["expired"] is True
    assert payload["input_session_id"] == request.request_id


def test_plugin_input_session_with_no_channel_matches_specific_channel():
    """
    插件拿不到渠道时创建的会话应能被该用户下一条具体渠道消息消费。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=None,
        source="telegram-test",
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="keyword",
        )

    send_event.assert_called_once()
    event_type, payload = send_event.call_args.args
    assert event_type == EventType.MessageAction
    assert payload["input_session_id"] == request.request_id
    assert payload["input_text"] == "keyword"


def test_plugin_input_session_with_no_channel_and_no_source_does_not_match_specific_message():
    """
    完全缺少渠道来源的会话不应跨渠道捕获具体消息。
    """
    chain = MessageChain()
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=None,
        source=None,
        username="tester",
    )

    with patch.object(chain, "_record_user_message"), patch.object(chain.eventmanager, "send_event") as send_event:
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="keyword",
        )

    assert plugin_input_interaction_manager.get_by_user("10001", None, None) == request
    assert not any(call.args and call.args[0] == EventType.MessageAction for call in send_event.call_args_list)


def test_plugin_input_create_or_replace_keeps_legacy_positional_timeout_and_payload():
    """
    新增 prompt_message_id 不应改变旧位置参数 timeout_seconds/payload 的含义。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        "10001",
        "demo_plugin",
        NotificationChannel.Telegram,
        "telegram-test",
        "tester",
        "chat-a",
        "prompt-id",
        30,
        {"step": "legacy"},
    )

    assert request.timeout_seconds == 30
    assert request.payload == {"step": "legacy"}
    assert request.prompt_message_id is None


def test_plugin_input_create_or_replace_ignores_prompt_message_without_chat_id():
    """
    缺少 chat_id 时不启用 prompt_message_id 绑定，避免创建永远无法消费的会话。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        prompt_message_id="prompt-current",
    )

    assert request.chat_id is None
    assert request.prompt_message_id is None


def test_plugin_input_create_or_replace_ignores_prompt_message_for_non_telegram_channel():
    """
    非 Telegram 渠道不启用 prompt_message_id 绑定，避免渠道无法上报回复 ID 时卡死。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Slack,
        source="slack-test",
        username="tester",
        chat_id="slack-channel",
        prompt_message_id="prompt-current",
    )

    assert request.chat_id == "slack-channel"
    assert request.prompt_message_id is None

    consumed, status = plugin_input_interaction_manager.consume_by_user(
        "10001",
        NotificationChannel.Slack,
        "slack-test",
        "slack-channel",
    )
    assert consumed == request
    assert status == "active"


def test_plugin_input_bypass_reply_check_still_requires_matching_chat_id():
    """
    取消词绕过 reply_id 校验时，仍必须匹配绑定会话的 chat_id。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        chat_id="chat-a",
        prompt_message_id="prompt-current",
    )

    consumed, status = plugin_input_interaction_manager.consume_by_user(
        "10001",
        NotificationChannel.Telegram,
        "telegram-test",
        "chat-b",
        bypass_reply_check=True,
    )

    assert consumed is None
    assert status is None
    assert (
        plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test", "chat-a")
        == request
    )


def test_plugin_input_specific_session_replaces_overlapping_no_channel_session():
    """
    同用户创建具体渠道会话时，应替换重叠的无渠道会话，避免下一条消息被连环接管。
    """
    old_request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="old_plugin",
        channel=None,
        source="telegram-test",
        username="tester",
    )
    new_request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    assert (
        plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test")
        == new_request
    )
    assert plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") is None


def test_plugin_input_session_pop_by_user_consumes_once():
    """
    原子消费应保证同一个会话只返回一次。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
    )

    assert (
        plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") is None


def test_plugin_input_session_pop_by_user_ignores_prompt_message_binding():
    """
    主动清理会话时不应要求提供 ForceReply 的 reply_to_message_id。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        prompt_message_id="prompt-current",
    )

    assert (
        plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert plugin_input_interaction_manager.get_by_user("10001", NotificationChannel.Telegram, "telegram-test") is None


def test_plugin_input_session_pop_by_user_removes_expired_prompt_session():
    """
    主动清理已过期会话时，也应移除过期表中的绑定 ForceReply 会话。
    """
    request = plugin_input_interaction_manager.create_or_replace(
        user_id="10001",
        plugin_id="demo_plugin",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        prompt_message_id="prompt-current",
        timeout_seconds=60,
    )
    request.created_at = datetime.now() - timedelta(seconds=61)

    assert (
        plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") == request
    )
    assert plugin_input_interaction_manager.pop_by_user("10001", NotificationChannel.Telegram, "telegram-test") is None


def test_target_plugin_filter_only_allows_target_plugin_handler():
    """
    带目标插件的输入事件不应投递给其他插件或模块级处理器。
    """

    def demo_plugin_handler(_event):
        return None

    def other_plugin_handler(_event):
        return None

    demo_plugin_handler.__qualname__ = "demo_plugin.handle"
    other_plugin_handler.__qualname__ = "other_plugin.handle"

    def module_handler(_event):
        return None

    should_dispatch = EventManager._EventManager__should_dispatch_to_target_plugin
    handler_id = EventManager._EventManager__get_handler_identifier(demo_plugin_handler)

    assert should_dispatch(demo_plugin_handler, "tests.plugins.demo_plugin.handle", "demo_plugin") is True
    assert should_dispatch(demo_plugin_handler, handler_id, "demo_plugin") is True
    assert should_dispatch(demo_plugin_handler, "tests.plugins.other_plugin.handle", "demo_plugin") is False
    assert should_dispatch(other_plugin_handler, "tests.plugins.other_plugin.handle", "demo_plugin") is False
    assert should_dispatch(module_handler, "tests.module_handler", "demo_plugin") is False


@pytest.mark.parametrize("has_pending", [False, True])
def test_noai_prefix_starts_traditional_search_when_global_ai_enabled(has_pending: bool) -> None:
    """
    全局 AI 开启时，/noai 在有无旧会话时均可发起传统片名搜索。

    :param has_pending: 是否保留上一轮媒体搜索会话
    """
    chain = MessageChain()
    chain.runtime_config = replace(
        chain.runtime_config,
        ai_agent_enable=True,
        ai_agent_global=True,
    )
    meta = _build_meta("星际穿越")
    medias = [
        MediaInfo(title="星际穿越", year="2014"),
        MediaInfo(title="Interstellar", year="2014"),
    ]
    if has_pending:
        media_interaction_manager.create_or_replace(
            user_id="10001", channel=NotificationChannel.Telegram, source="telegram-test",
            username="tester", action="Search", keyword="测试",
        )

    with (
        patch.object(chain, "_record_user_message"),
        patch(
            "app.chain.media.MediaChain.search",
            return_value=(meta, medias),
        ) as search_media,
        patch("app.chain.interaction.MediaInteractionChain.post_medias_message") as post_medias_message,
        patch.object(chain, "_handle_ai_message") as handle_ai,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="/noai 星际穿越",
        )

    search_media.assert_called_once_with("星际穿越")
    post_medias_message.assert_called_once()
    handle_ai.assert_not_called()

    request = media_interaction_manager.get_by_user("10001")
    assert request is not None
    assert request.action == "Search"
    assert request.keyword == "星际穿越"
    assert len(request.items) == 2


@pytest.mark.parametrize(
    ("ai_enabled", "global_ai"),
    [(True, True), (True, False), (False, True), (False, False)],
)
@pytest.mark.parametrize(
    ("text", "implicit_search"),
    [("全局测试", True), ("搜索 全局测试", False), ("下载 全局测试", False)],
)
def test_pending_media_title_routing_respects_global_ai(
    monkeypatch: pytest.MonkeyPatch, ai_enabled: bool, global_ai: bool,
    text: str, implicit_search: bool,
) -> None:
    """
    只有已启用的全局 Agent 应接管旧媒体会话之后的新片名文本。

    :param monkeypatch: 当前用例的配置恢复工具
    :param ai_enabled: 是否启用智能助手
    :param global_ai: 是否配置全局接管
    :param text: 新片名文本或带明确操作前缀的媒体指令
    :param implicit_search: 是否需要通过片名猜测发起搜索
    """
    chain = MessageChain()
    monkeypatch.setattr(
        chain, "runtime_config", replace(chain.runtime_config, ai_agent_enable=ai_enabled, ai_agent_global=global_ai)
    )
    pending = media_interaction_manager.create_or_replace(
        user_id="10001", channel=NotificationChannel.Telegram, source="telegram-test",
        username="tester", action="Search", keyword="测试",
    )
    with (
        patch.object(chain, "_record_user_message"),
        patch("app.chain.media.MediaChain.search", return_value=(_build_meta("全局测试"), [])) as search_media,
        patch.object(chain, "post_message"),
        patch.object(chain, "_handle_ai_message", return_value=True) as handle_ai,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram, source="telegram-test", userid="10001",
            username="tester", text=text,
        )

    if ai_enabled and global_ai and implicit_search:
        handle_ai.assert_called_once()
        assert handle_ai.call_args.kwargs["text"] == "全局测试"
        search_media.assert_not_called()
        assert media_interaction_manager.get_by_user("10001") is pending
    else:
        search_media.assert_called_once_with("全局测试")
        handle_ai.assert_not_called()


@pytest.mark.parametrize(
    ("text", "page_delta", "finished"),
    [("1", 0, False), ("下一页", 1, False), ("上一页", -1, False), ("退出", 0, True)],
)
def test_global_ai_preserves_pending_media_controls(
    monkeypatch: pytest.MonkeyPatch, text: str, page_delta: int, finished: bool,
) -> None:
    """
    全局 Agent 接管新文本时仍允许继续选择、翻页及退出媒体会话。

    :param monkeypatch: 当前用例的配置恢复工具
    :param text: 明确的媒体交互指令
    :param page_delta: 执行指令后的预期页码变化
    :param finished: 指令是否结束媒体会话
    """
    chain = MessageChain()
    monkeypatch.setattr(
        chain, "runtime_config", replace(chain.runtime_config, ai_agent_enable=True, ai_agent_global=True)
    )
    pending = media_interaction_manager.create_or_replace(
        user_id="10001", channel=NotificationChannel.Telegram, source="telegram-test",
        username="tester", action="Search", keyword="测试",
        items=[MediaInfo(title=f"测试{index}") for index in range(24)],
    )
    pending.page = 1
    with (
        patch.object(chain, "_record_user_message"),
        patch.object(chain, "post_message"),
        patch("app.chain.interaction.MediaInteractionChain.post_message"),
        patch("app.chain.interaction.MediaInteractionChain._handle_media_selection") as select_media,
        patch("app.chain.interaction.MediaInteractionChain._render_interaction"),
        patch.object(chain, "_handle_ai_message") as handle_ai,
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram, source="telegram-test", userid="10001",
            username="tester", text=text,
        )

    handle_ai.assert_not_called()
    assert pending.page == 1 + page_delta
    assert (media_interaction_manager.get_by_user("10001") is None) is finished
    if text == "1":
        select_media.assert_called_once()
        assert select_media.call_args.kwargs["page_index"] == 1
    else:
        select_media.assert_not_called()


def test_callback_routes_to_media_interaction_chain():
    """
    媒体按钮回调应路由到媒体交互链。
    """
    chain = MessageChain()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[MediaInfo(title="星际穿越", year="2014")],
    )

    with patch(
        "app.chain.interaction.MediaInteractionChain.handle_callback_interaction",
        return_value=True,
    ) as handle_callback:
        chain._handle_callback(
            callback_data=f"media:{request.request_id}:page-next",
            context=InteractionContext(
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                user_id="10001",
                username="tester",
            ),
        )

    handle_callback.assert_called_once()


def test_media_interaction_starts_search_and_posts_media_list():
    """
    传统媒体交互应能搜索媒体并发送候选列表。
    """
    chain = MediaInteractionChain()
    meta = _build_meta("星际穿越")
    medias = [
        MediaInfo(title="星际穿越", year="2014"),
        MediaInfo(title="Interstellar", year="2014"),
    ]

    with (
        patch(
            "app.chain.media.MediaChain.search",
            return_value=(meta, medias),
        ),
        patch.object(chain, "post_medias_message") as post_medias_message,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="星际穿越",
        )

    assert handled
    post_medias_message.assert_called_once()
    notification = post_medias_message.call_args.args[0]
    assert notification.save_history is False
    assert notification.buttons
    assert notification.buttons[0][0]["callback_data"].startswith("media:")

    request = media_interaction_manager.get_by_user("10001")
    assert request is not None
    assert request.action == "Search"
    assert len(request.items) == 2


def test_media_interaction_legacy_page_callback_updates_existing_request():
    """
    旧格式翻页回调仍应更新当前媒体交互请求。
    """
    chain = MediaInteractionChain()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[MediaInfo(title=f"资源 {index}", year="2024") for index in range(1, 11)],
    )

    with patch.object(chain, "post_medias_message") as post_medias_message:
        handled = chain.handle_callback_interaction(
            callback_data="page_n",
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            original_message_id=123,
            original_chat_id="456",
        )

    assert handled
    assert request.page == 1
    post_medias_message.assert_called_once()
    notification = post_medias_message.call_args.args[0]
    assert notification.original_message_id == 123
    assert notification.original_chat_id == "456"


def test_torrent_selection_prompts_download_dir_buttons_before_download():
    """
    匹配当前媒体的目录有多个时，应先发送下载目录按钮而不是立即下载。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "torrent"

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_multiple_movie_download_dirs(),
        ),
        patch.object(chain, "post_message") as post_message,
        patch("app.chain.interaction.DownloadChain.download_single") as download_single,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="1",
        )

    assert handled
    download_single.assert_not_called()
    assert request.phase == "download-dir"
    post_message.assert_called_once()
    notification = post_message.call_args.args[0]
    assert notification.save_history is False
    assert "请选择下载目录" in notification.title
    assert "1. 自动匹配目录" in notification.text
    assert "2. 电影下载 (/downloads/movies)" in notification.text
    assert "3. 4K电影下载 (/downloads/uhd-movies)" in notification.text
    assert "动画下载" not in notification.text
    assert notification.buttons[0][0]["callback_data"] == f"media:{request.request_id}:download-dir:1"


def test_torrent_selection_skips_download_dir_when_only_one_dir_matches_media():
    """
    匹配当前媒体的目录只有一个时，应跳过目录选择并交给下载链自动匹配。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "torrent"

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_download_dirs(),
        ),
        patch.object(chain, "post_message") as post_message,
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash",
        ) as download_single,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="1",
        )

    assert handled
    assert request.phase == "torrent"
    post_message.assert_not_called()
    download_single.assert_called_once()
    assert download_single.call_args.args[0] is context
    assert "save_path" not in download_single.call_args.kwargs
    # 用户在交互里选中了具体资源，属于手动指定种子（已暂停的已有任务会被恢复）。
    assert download_single.call_args.kwargs["user_specified"] is True


def test_torrent_selection_skips_download_dir_when_user_has_single_dir():
    """
    用户只有一个下载目录时，也应跳过目录选择并交给下载链自动匹配。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "torrent"

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_single_download_dir(),
        ),
        patch.object(chain, "post_message") as post_message,
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash",
        ) as download_single,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            text="1",
        )

    assert handled
    assert request.phase == "torrent"
    post_message.assert_not_called()
    download_single.assert_called_once()
    assert download_single.call_args.args[0] is context
    assert "save_path" not in download_single.call_args.kwargs


def test_torrent_selection_prompts_text_download_dir_for_plain_channel():
    """
    不支持按钮的渠道在多个匹配目录时，应提示用户回复数字选择下载目录。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="wechat-user",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "torrent"

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_multiple_movie_download_dirs(),
        ),
        patch.object(chain, "post_message") as post_message,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="wechat-user",
            username="tester",
            text="1",
        )

    assert handled
    notification = post_message.call_args.args[0]
    assert notification.save_history is False
    assert "请回复对应数字" in notification.title
    assert notification.buttons is None
    assert "1. 自动匹配目录" in notification.text
    assert "2. 电影下载 (/downloads/movies)" in notification.text
    assert "3. 4K电影下载 (/downloads/uhd-movies)" in notification.text
    assert "动画下载" not in notification.text


def test_download_dir_callback_runs_pending_single_download_without_save_path_for_auto():
    """
    下载目录选择自动匹配时，应不传 save_path 继续执行挂起的单资源下载。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "download-dir"
    request.pending_download_mode = "single"
    request.pending_download_context = context

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_multiple_movie_download_dirs(),
        ),
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash",
        ) as download_single,
    ):
        request.download_dirs = chain._get_download_dirs(context.media_info)
        handled = chain.handle_callback_interaction(
            callback_data=f"media:{request.request_id}:download-dir:1",
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
        )

    assert handled
    assert request.phase == "torrent"
    download_single.assert_called_once()
    assert download_single.call_args.args[0] is context
    assert download_single.call_args.kwargs["save_path"] is None


def test_download_dir_callback_runs_pending_single_download_with_save_path():
    """
    下载目录按钮回调应使用所选 save_path 继续执行挂起的单资源下载。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "download-dir"
    request.pending_download_mode = "single"
    request.pending_download_context = context

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_multiple_movie_download_dirs(),
        ),
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash",
        ) as download_single,
    ):
        request.download_dirs = chain._get_download_dirs(context.media_info)
        handled = chain.handle_callback_interaction(
            callback_data=f"media:{request.request_id}:download-dir:2",
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
        )

    assert handled
    assert request.phase == "torrent"
    download_single.assert_called_once()
    assert download_single.call_args.args[0] is context
    assert download_single.call_args.kwargs["save_path"] == "/downloads/movies"
    # 选完下载目录后提交的仍是用户选中的那个资源，属于手动指定种子。
    assert download_single.call_args.kwargs["user_specified"] is True


def test_download_dir_text_reply_runs_pending_single_download_without_save_path():
    """
    下载目录文本回复选择自动匹配时应不传 save_path。
    """
    chain = MediaInteractionChain()
    context = _build_context()
    request = media_interaction_manager.create_or_replace(
        user_id="wechat-user",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="Search",
        keyword="星际穿越",
        title="星际穿越",
        meta=_build_meta("星际穿越"),
        items=[context],
    )
    request.phase = "download-dir"
    request.pending_download_mode = "single"
    request.pending_download_context = context

    with (
        patch(
            "app.chain.interaction.DirectoryHelper.get_download_dirs",
            return_value=_build_multiple_movie_download_dirs(),
        ),
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash",
        ) as download_single,
    ):
        request.download_dirs = chain._get_download_dirs()
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Wechat,
            source="wechat-test",
            userid="wechat-user",
            username="tester",
            text="1",
        )

    assert handled
    assert request.phase == "torrent"
    download_single.assert_called_once()
    assert download_single.call_args.args[0] is context
    assert download_single.call_args.kwargs["save_path"] is None


def test_get_download_dirs_keeps_matching_tv_category_dir():
    """
    目录列表应保留匹配当前电视剧类别的下载目录。
    """
    chain = MediaInteractionChain()
    context = _build_tv_context()

    with patch(
        "app.chain.interaction.DirectoryHelper.get_download_dirs",
        return_value=_build_download_dirs(),
    ):
        download_dirs = chain._get_download_dirs(context.media_info)

    assert [download_dir.name for download_dir in download_dirs] == [
        "动画下载",
    ]
    assert download_dirs[0].save_path == "rclone:/media/anime"


def test_torrent_selection_converts_douban_context_to_tmdb_when_recognize_source_is_tmdb():
    """
    消息交互选中豆瓣来源资源且全局识别源为 TMDB 时，应转换为 TMDB 主身份并保留原搜索项。
    """
    chain = MediaInteractionChain()
    douban_media = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="36847425",
        douban_id="36847425",
        type=MediaType.MOVIE,
        title="可能的爱",
        year="2026",
    )
    tmdb_media = MediaInfo(
        tmdb_info={
            "id": 1483525,
            "media_type": MediaType.MOVIE,
            "title": "可能的爱",
            "release_date": "2026-01-01",
        }
    )
    context = Context(
        meta_info=MetaInfo("Possible.Love.2026.1080p"),
        media_info=douban_media,
        torrent_info=TorrentInfo(title="Possible.Love.2026.1080p"),
    )
    request = media_interaction_manager.create_or_replace(
        user_id="10099",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="可能的爱",
        title="可能的爱",
        meta=_build_meta("可能的爱"),
        items=[context],
    )
    request.phase = "torrent"

    fake_media_chain = MagicMock()
    fake_media_chain.convert_media_identity.return_value = {
        "id": 1483525,
        "media_type": MediaType.MOVIE,
    }
    fake_media_chain.recognize_media.return_value = tmdb_media

    with (
        patch("app.chain.interaction.is_tmdb_recognize_source", return_value=True),
        patch("app.chain.interaction.MediaChain", return_value=fake_media_chain),
        patch("app.chain.interaction.DirectoryHelper.get_download_dirs", return_value=[]),
        patch(
            "app.chain.interaction.DownloadChain.download_single",
            return_value="hash-tmdb",
        ) as download_single,
    ):
        handled = chain.handle_text_interaction(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10099",
            username="tester",
            text="1",
        )

    assert handled
    submitted = download_single.call_args.args[0]
    assert submitted is not context
    assert submitted.media_info is tmdb_media
    assert submitted.media_info.media_source == MediaSource.TMDB
    assert submitted.media_info.media_id == "1483525"
    assert submitted.media_info.douban_id == "36847425"
    assert submitted.origin_media == {"media_source": "douban", "media_id": "36847425"}
    # 原搜索列表中的条目保持原身份不被原地篡改。
    assert context.media_info is douban_media


def test_auto_download_converts_douban_tv_batch_and_remaps_no_exists_key():
    """
    交互自动择优下载豆瓣剧集时，应同步转换批量上下文和缺集键，避免下载与补订身份不一致。
    """
    chain = MediaInteractionChain()
    douban_tv = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35932853",
        type=MediaType.TV,
        title="绝望写手 第三季",
        year="2024",
    )
    tmdb_tv = MediaInfo(
        tmdb_info={
            "id": 124101,
            "media_type": MediaType.TV,
            "name": "绝望写手",
            "seasons": [
                {"season_number": 1, "episode_count": 10},
                {"season_number": 2, "episode_count": 8},
                {"season_number": 3, "episode_count": 9},
            ],
        }
    )
    candidate = Context(
        meta_info=MetaInfo("Hacks.E01-E09.1080p", mtype=MediaType.TV),
        media_info=douban_tv,
        torrent_info=TorrentInfo(title="Hacks.E01-E09.1080p"),
    )
    request = media_interaction_manager.create_or_replace(
        user_id="10100",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="绝望写手",
        title="绝望写手 第三季",
        meta=MetaInfo("绝望写手", mtype=MediaType.TV),
        items=[candidate],
    )
    request.current_media = douban_tv
    no_exists = {
        "douban:35932853": {
            3: NotExistMediaInfo(season=3, episodes=[], total_episode=9, start_episode=1),
        }
    }
    fake_media_chain = MagicMock()
    fake_media_chain.convert_media_identity.return_value = {
        "id": 124101,
        "media_type": MediaType.TV,
        "season": 3,
    }
    fake_media_chain.recognize_media.return_value = tmdb_tv

    with (
        patch("app.chain.interaction.is_tmdb_recognize_source", return_value=True),
        patch("app.chain.interaction.MediaChain", return_value=fake_media_chain),
        patch(
            "app.chain.interaction.DownloadChain.batch_download",
            return_value=([candidate], {}),
        ) as batch_download,
    ):
        chain._auto_download(
            request=request,
            cache_list=[candidate],
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10100",
            username="tester",
            no_exists=no_exists,
        )

    batch_download.assert_called_once()
    kwargs = batch_download.call_args.kwargs
    assert list(kwargs["no_exists"].keys()) == ["tmdb:124101"]
    assert 3 in kwargs["no_exists"]["tmdb:124101"]
    remapped = kwargs["contexts"][0]
    assert remapped.media_info is tmdb_tv
    assert remapped.meta_info.begin_season == 3
    assert remapped.origin_media == {"media_source": "douban", "media_id": "35932853"}
    assert candidate.media_info is douban_tv


def test_auto_download_keeps_origin_identity_when_tmdb_seasons_incompatible():
    """
    交互自动择优下载的目标缺集季号不在转换后的 TMDB 季清单内时，应整批保留原身份不改写缺集键。
    """
    chain = MediaInteractionChain()
    douban_tv = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35932853",
        type=MediaType.TV,
        title="绝望写手",
        year="2024",
    )
    tmdb_tv = MediaInfo(
        tmdb_info={
            "id": 124101,
            "media_type": MediaType.TV,
            "name": "绝望写手",
            "seasons": [
                {"season_number": 1, "episode_count": 10},
                {"season_number": 2, "episode_count": 8},
            ],
        }
    )
    candidate = Context(
        meta_info=MetaInfo("Hacks.S03E01-E09.1080p", mtype=MediaType.TV),
        media_info=douban_tv,
        torrent_info=TorrentInfo(title="Hacks.S03E01-E09.1080p"),
    )
    request = media_interaction_manager.create_or_replace(
        user_id="10101",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        username="tester",
        action="Search",
        keyword="绝望写手",
        title="绝望写手",
        meta=MetaInfo("绝望写手", mtype=MediaType.TV),
        items=[candidate],
    )
    request.current_media = douban_tv
    no_exists = {
        "douban:35932853": {
            3: NotExistMediaInfo(season=3, episodes=[], total_episode=9, start_episode=1),
        }
    }
    fake_media_chain = MagicMock()
    fake_media_chain.convert_media_identity.return_value = {
        "id": 124101,
        "media_type": MediaType.TV,
    }
    fake_media_chain.recognize_media.return_value = tmdb_tv

    with (
        patch("app.chain.interaction.is_tmdb_recognize_source", return_value=True),
        patch("app.chain.interaction.MediaChain", return_value=fake_media_chain),
        patch(
            "app.chain.interaction.DownloadChain.batch_download",
            return_value=([candidate], {}),
        ) as batch_download,
    ):
        chain._auto_download(
            request=request,
            cache_list=[candidate],
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10101",
            username="tester",
            no_exists=no_exists,
        )

    batch_download.assert_called_once()
    kwargs = batch_download.call_args.kwargs
    assert list(kwargs["no_exists"].keys()) == ["douban:35932853"]
    assert kwargs["contexts"][0] is candidate
    assert kwargs["contexts"][0].media_info is douban_tv
    assert kwargs["contexts"][0].origin_media is None
