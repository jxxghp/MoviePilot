"""
验证音乐订阅的元数据构造、历史值兼容和缺集缓存。
"""

import asyncio
from contextlib import contextmanager
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.adapters.system import rust as rust_accel
from app.application.rules import RuleHelper
from app.application.subscription.activity import SubscriptionActivityService
from app.application.subscription.contract import (
    SubscriptionIdentity,
    SubscriptionPatch,
    SubscriptionSnapshot,
    build_subscribe_meta,
    subscribe_media_keys,
)
from app.application.subscription.execution import (
    SubscriptionExecutionAdmission,
    SubscriptionExecutionContext,
)
from app.application.subscription.mutation import SubscriptionMutation
from app.application.subscription.sitebudget import SubscriptionSearchCancelled
from app.chain.music_interaction import subscribe as subscription_interaction
from app.chain.search import SearchChain
from app.chain.subscribe.facade import SubscribeChain
from app.domain.context import (
    MUSIC_ENTITY_ALBUM,
    MUSIC_ENTITY_ARTIST,
    MUSIC_ENTITY_RECORDING,
    Context,
    MusicInfo,
    TorrentInfo,
)
from app.domain.meta.metamusic import MetaMusic
from app.modules.filter import FilterModule
from app.schemas.category import ClassificationSelection
from app.schemas.rule import FilterRuleGroup
from app.schemas.types import MediaSource, MediaType, NotificationChannel, SystemConfigKey
from tests.support.music.subscriptions import (
    _subscribe,
)


@pytest.fixture(autouse=True)
def music_site_directory(monkeypatch):
    """
    使用合成启用目录隔离音乐站点解析，常规影视站不应出现在音乐订阅中。
    """
    sites = [{"id": 1, "media_type": "music"}, {"id": 2, "media_type": "movie"},
             {"id": 3, "category": {"music": [1], "movie": [2]}}]
    monkeypatch.setattr("app.chain.subscribe.query.SitesHelper", lambda: SimpleNamespace(get_indexers=lambda: sites))


def test_revoked_member_cannot_submit_music_subscription(monkeypatch):
    """
    识别音乐之后、创建订阅之前撤权，原会话只收到拒绝提示。
    """
    authorization = Mock()
    authorization.resolve_operation.side_effect = PermissionError("订阅权限已停用")
    monkeypatch.setattr(subscription_interaction, "get_channel_authorization", lambda: authorization)
    subscribe_chain = Mock()
    monkeypatch.setattr(subscription_interaction, "SubscribeChain", subscribe_chain)
    host = Mock()
    request = SimpleNamespace(original_chat_id="group:music")

    subscription_interaction.subscribe_media(
        host, request, _music_info(), NotificationChannel.QQ, "fixture", "member", "username",
    )

    authorization.resolve_operation.assert_called_once_with(NotificationChannel.QQ.value, "fixture", "member",
                                                            "subscription.add")
    subscribe_chain.assert_not_called()
    host.post_message.assert_called_once()
    message = host.post_message.call_args.args[0]
    assert message.title == "订阅权限已停用" and message.original_chat_id == "group:music"


def _music_info() -> MusicInfo:
    """
    构造音乐订阅测试使用的标准目标。
    """
    return MusicInfo(
        media_source="musicbrainz",
        media_id="recording-1",
        title="晴天",
        artists=["周杰伦"],
        album="叶惠美",
        year=2003,
    )


def _search_chain_for_torrents(contexts: list[Context]) -> SearchChain:
    """
    只替换站点 I/O，保留真实共用搜索、解析、过滤和匹配流程。
    """
    chain = SearchChain()
    chain._SearchChain__search_all_sites = Mock(return_value=[context.torrent_info for context in contexts])
    chain.process = Mock(wraps=chain.process)
    return chain


def _music_recognition_chain(
        recognized: MusicInfo | None = None,
) -> Mock:
    """
    构造同时支持同步、异步识别与分类收口的媒体链替身。
    """
    media_chain = Mock()
    media_chain.recognize_media.return_value = recognized
    media_chain.async_recognize_media = AsyncMock(return_value=recognized)
    media_chain._finalize_recognition_result.side_effect = (
        lambda mediainfo, **_kwargs: mediainfo
    )
    return media_chain


def _configure_subscription_write(chain, repository) -> None:
    """
    为音乐测试链注入显式同步修改作用域。
    """
    chain.subscription_repository = repository

    @contextmanager
    def mutation_scope():
        """
        把同步修改命令委托给当前测试 repository。
        """
        def update(subscribe_id, payload, _actor, existing=None, scene="update"):
            """
            按生产命令返回结构记录测试写入。
            """
            repository.update(subscribe_id, SubscriptionPatch(payload))
            old = {
                field.name: getattr(existing, field.name, None)
                for field in fields(SubscriptionSnapshot)
            }
            new = {**old, **payload}
            return SubscriptionMutation(
                snapshot=SubscriptionSnapshot(**new),
                old=old,
                new=new,
            )

        yield SimpleNamespace(update=update)

    chain.sync_subscription_mutation_scope = mutation_scope


def _execution_context(*, cancelled=None, operation="search", allow_paused_search=True) -> SubscriptionExecutionContext:
    """
    构造音乐订阅使用的独立执行上下文。
    """
    admission = SubscriptionExecutionAdmission()
    lease = admission.try_acquire(
        subscription_id=7,
        operation=operation,
        ttl_seconds=60,
    )
    assert lease is not None
    return SubscriptionExecutionContext(
        lease=lease,
        admission=admission,
        task_id="music-task-7",
        cancel_requested=cancelled,
        allow_paused_search=allow_paused_search,
    )


def test_build_subscribe_meta_returns_music_meta():
    """
    音乐订阅应构造 MetaMusic，而不是交给影视标题解析器。
    """
    meta = build_subscribe_meta(_subscribe())

    assert isinstance(meta, MetaMusic)
    assert meta.type == MediaType.MUSIC
    assert meta.media_id == "recording-1"
    assert meta.original_name == "晴天"
    assert meta.year == 2003


def test_build_subscribe_meta_ignores_non_numeric_music_year():
    """
    历史脏年份不能阻断音乐订阅元数据构造。
    """
    meta = build_subscribe_meta(_subscribe(year="unknown"))

    assert isinstance(meta, MetaMusic)
    assert meta.year is None


def test_subscribe_media_keys_returns_canonical_and_legacy_keys():
    """
    音乐订阅缺集缓存同时保留来源键和旧纯 ID 键。
    """
    assert subscribe_media_keys(_subscribe()) == [
        "musicbrainz:recording-1",
        "recording-1",
    ]


def test_music_subscribe_recovers_completion_from_persisted_download_note():
    """
    进程重启后音乐订阅应像电影一样用已确认下载备注恢复完成状态。
    """
    subscribe = _subscribe(note=[1])
    subscribe.total_episode = 0
    subscribe.manual_total_episode = False
    download_chain = Mock()
    download_chain.get_no_exists_info.return_value = (False, {})

    with patch("app.chain.subscribe.refresh.DownloadChain", return_value=download_chain):
        satisfied, no_exists = SubscribeChain().resolve_subscribe_missing(
            subscribe=subscribe,
            meta=build_subscribe_meta(subscribe),
            mediainfo=_music_info(),
        )

    assert satisfied is True
    assert no_exists == {}


def test_music_subscribe_reuses_search_download_and_finish_flow():
    """
    音乐订阅应复用站点搜索、批量下载和订阅完成主流程。
    """
    subscribe = _subscribe(keyword="周杰伦 晴天")
    target = _music_info()
    context = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 FLAC",
            site=1, category=MediaType.MUSIC.value,
        )
    )
    search_chain = _search_chain_for_torrents([context])
    download_chain = Mock()
    download_chain.batch_download.side_effect = lambda **kwargs: (kwargs["contexts"], None)
    chain = SubscribeChain()
    chain.finish_subscribe_or_not = Mock()
    chain.check_and_handle_existing_media = Mock(return_value=(False, {}))
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])
    subscribe_oper = Mock()
    subscribe_oper.get.return_value = subscribe
    chain.subscription_repository = subscribe_oper

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=target), \
            patch("app.chain.subscribe.search.SearchChain", return_value=search_chain), \
            patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._search_music_subscribe(subscribe)

    search_chain.process.assert_called_once()
    assert search_chain.process.call_args.kwargs["keyword"] == "周杰伦 晴天"
    assert search_chain.process.call_args.kwargs["sites"] == [1, 3]
    download_chain.batch_download.assert_called_once()
    matched_context = download_chain.batch_download.call_args.kwargs["contexts"][0]
    assert matched_context is not context
    assert matched_context.media_info.media_id == target.media_id
    assert isinstance(matched_context.meta_info, MetaMusic)
    assert matched_context.meta_info.org_string == "周杰伦 - 晴天 FLAC"
    assert matched_context.meta_info.audio_format == "FLAC"
    assert matched_context.meta_info.audio_lossless is True
    chain.finish_subscribe_or_not.assert_called_once()


@pytest.mark.parametrize("entry", ["search", "rss"])
@pytest.mark.parametrize("title,reason", [
    ("周杰伦 - 叶惠美 FLAC", "仅匹配到单曲所属专辑，无法确认目标单曲，需人工确认"),
    ("Jay Chou - 晴天 FLAC", "资源艺术家与目标的对应关系尚未确认"),
    ("周杰伦 - 晴天 (Live) FLAC", "资源录音版本与订阅目标不一致"),
])
def test_music_subscription_records_unconfirmed_identity(
        entry: str, title: str, reason: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    关联专辑和待确认单曲不能静默消失，搜索与 RSS 均须保留拒因且不提交下载。
    """
    subscribe = _subscribe(keyword="晴天", activity_key="music-identity-rejection")
    target = _music_info()
    context = Context(torrent_info=TorrentInfo(
        title=title, site=1, site_name="MusicSite", category=MediaType.MUSIC.value,
        enclosure="https://music.example/download?passkey=private",
    ))
    search_chain = SearchChain()
    monkeypatch.setattr(search_chain, "_SearchChain__search_all_sites", Mock(
        return_value=[context.torrent_info, context.torrent_info],
    ))
    chain = SubscribeChain()
    monkeypatch.setattr(chain, "check_and_handle_existing_media", Mock(return_value=(False, {})))
    monkeypatch.setattr(chain, "finish_subscribe_or_not", Mock())
    repository = Mock()
    repository.get.return_value = subscribe
    monkeypatch.setattr(chain, "subscription_repository", repository)
    saved = []
    service = SubscriptionActivityService(SimpleNamespace(save=saved.append))
    monkeypatch.setattr(chain, "subscription_activity", service)

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=target), \
            patch("app.chain.subscribe.search.SearchChain", return_value=search_chain), \
            patch("app.chain._music.DownloadChain") as download_chain, \
            patch("app.chain.search.result.logger.info") as search_log, \
            patch("app.chain._music.logger.scoped_info") as rss_log:
        if entry == "search":
            chain._search_music_subscribe(subscribe)
        else:
            with service.scope(subscribe, "refresh", "automatic"):
                chain._match_music_subscribe(subscribe, [context, context])

    download_chain.assert_not_called()
    event = saved[-1]
    assert event.counts["related"] == event.counts["rejected"] == 1
    assert event.counts["qualified"] == event.counts["submitted"] == event.counts["download_failed"] == 0
    assert event.details["resources"][0]["decision"] == "rejected"
    assert event.details["resources"][0]["reason"] == reason
    assert event.details["rejection_reasons"] == {reason: 1}
    assert reason in event.details["reason"]
    assert "private" not in str(event)
    log = search_log if entry == "search" else rss_log
    assert any(title in str(call) and reason in str(call) for call in log.call_args_list)
    assert context.media_info is None


def test_music_rss_does_not_count_unrelated_resources_as_rejections() -> None:
    """
    RSS 共享缓存中的其它作品不能污染当前音乐订阅的相关候选与拒绝统计。
    """
    subscribe = _subscribe(activity_key="unrelated-music-rss")
    context = Context(torrent_info=TorrentInfo(
        title="周杰伦 - 七里香 FLAC", site=1, category=MediaType.MUSIC.value,
    ))
    service = SubscriptionActivityService(SimpleNamespace(save=Mock()))
    with service.scope(subscribe, "refresh", "automatic") as activity:
        matched = SubscribeChain()._filter_music_subscribe_contexts(subscribe, _music_info(), [context])

    assert matched == []
    assert activity.counts["related"] == activity.counts["rejected"] == 0


@pytest.mark.parametrize("accelerated", [False, True], ids=["python", "rust"])
def test_music_rss_records_priority_rejection(monkeypatch: pytest.MonkeyPatch, accelerated: bool) -> None:
    """
    音乐实体匹配后，活动展示实际排除该音源的规则组及引擎提供的档位。
    """
    group = FilterRuleGroup(name="无损音源", media_type=MediaType.MUSIC.value, rule_string="FLAC")
    subscribe = _subscribe(activity_key="music-priority", filter_groups=[group.name])
    context = Context(torrent_info=TorrentInfo(
        title="周杰伦 - 晴天 MP3 320kbps", site=1, category=MediaType.MUSIC.value,
    ))
    enabled = accelerated and rust_accel.is_available()
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: enabled)
    module = FilterModule()
    module.rule_set = module.builtin_rule_set
    chain = object.__new__(SubscribeChain)
    chain.run_module = Mock(side_effect=lambda method, **params: getattr(module, method)(**params))
    service = SubscriptionActivityService(SimpleNamespace(save=Mock()))
    with RuleHelper.use_rule_group_snapshot(group), service.scope(subscribe, "refresh", "automatic") as activity:
        assert chain._filter_music_subscribe_contexts(subscribe, _music_info(), [context]) == []

    chain.run_module.assert_called_once()
    assert activity.counts["rejected"] == 1
    resource = activity.details["resources"][0]
    assert resource["reason"] == "未命中优先级规则组「无损音源」"
    if enabled and not getattr(rust_accel._moviepilot_rust, "SUPPORTS_FILTER_LEVELS", False):
        assert "priority_levels" not in resource
    else:
        assert resource["priority_levels"] == [{"priority": 1, "expression": "FLAC", "reason": "FLAC 未命中包含条件"}]


def test_music_search_honours_cancel_before_external_work():
    """
    音乐搜索在安全边界收到取消后不得继续访问站点。
    """
    subscribe = _subscribe()
    chain = SubscribeChain()
    execution_context = _execution_context(cancelled=lambda: True)

    with patch("app.chain.subscribe.search.SearchChain") as search_chain, \
            pytest.raises(SubscriptionSearchCancelled):
        chain._search_music_subscribe(
            subscribe,
            execution_context=execution_context,
        )

    search_chain.assert_not_called()


def test_music_best_version_filters_before_stopping_keyword_search():
    """
    首关键词只有当前音质时，应继续换词直到找到满足洗版条件的资源。
    """
    subscribe = _subscribe(best_version=1, current_priority=90)
    target = _music_info()
    chain = SubscribeChain()
    chain.subscription_repository = Mock()
    chain.subscription_repository.get.return_value = subscribe
    search_chain = SearchChain()
    calls = []

    def search(**kwargs):
        """
        首轮为 CD 音质，组合词返回更高音质。
        """
        calls.append(kwargs["keyword"])
        quality = "16bit 44.1kHz" if len(calls) == 1 else "24bit 96kHz"
        return [TorrentInfo(title=f"周杰伦 - 晴天 FLAC {quality}", site=1, category=MediaType.MUSIC.value)]

    search_chain._SearchChain__search_all_sites = Mock(side_effect=search)
    with (
        patch.object(chain, "_prepare_music_subscribe", return_value=(subscribe, target, MetaMusic.from_music_info(target))),
        patch.object(chain, "_download_music_subscribe") as download,
        patch("app.chain.search.execution.time.sleep"),
        patch.object(search_chain, "consume_subscription_site_budget_failures", wraps=search_chain.consume_subscription_site_budget_failures) as budget,
    ):
        chain._process_search_subscription(subscribe, search_chain)
    assert calls == ["晴天", "周杰伦 晴天"]
    budget.assert_called_once_with(has_results=True)
    download.assert_called_once()
    contexts = download.call_args.args[2]
    assert len(contexts) == 1
    assert contexts[0].meta_info.bit_depth == 24
    assert contexts[0].torrent_info.pri_order > 90


def test_music_download_marks_shared_execution_context_before_side_effect():
    """
    音乐下载必须把取消和副作用边界传入统一下载治理。
    """
    cancelled = [False]
    subscribe = _subscribe()
    target = _music_info()
    downloaded = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 FLAC",
            site=1, category=MediaType.MUSIC.value,
        ),
        meta_info=MetaMusic.from_music_info(target),
        media_info=target,
    )
    execution_context = _execution_context(cancelled=lambda: cancelled[0])
    download_chain = Mock()

    def batch_download(**kwargs):
        """
        模拟下载器边界内开始提交后才收到取消。
        """
        governance = kwargs["governance"]
        assert governance.cancelled() is False
        governance.mark_started()
        cancelled[0] = True
        return [downloaded], None

    download_chain.batch_download.side_effect = batch_download
    repository = Mock()
    repository.get.return_value = subscribe
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.finish_subscribe_or_not = Mock()

    with patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._download_music_subscribe(
            subscribe,
            target,
            [downloaded],
            execution_context=execution_context,
        )

    assert execution_context.download_started is True
    chain.finish_subscribe_or_not.assert_called_once()


def test_music_download_rechecks_paused_state_before_submission():
    """
    没有搜索执行上下文时，暂停的音乐订阅不得提交下载。
    """
    subscribe = _subscribe()
    paused = _subscribe(state="S")
    repository = Mock()
    repository.get.return_value = paused
    chain = SubscribeChain()
    chain.subscription_repository = repository

    with patch("app.chain._music.DownloadChain") as download_chain:
        chain._download_music_subscribe(
            subscribe,
            _music_info(),
            [Context()],
        )

    download_chain.assert_not_called()


@pytest.mark.parametrize("prepared_state", ["R", "S"])
def test_music_accepted_search_downloads_paused_subscription(prepared_state):
    """
    显式搜索和指定暂停订阅补搜能提交候选，不主动恢复订阅状态。
    """
    prepared = _subscribe(state=prepared_state)
    current = _subscribe(state="S")
    target = _music_info()
    candidate = Context(
        torrent_info=TorrentInfo(title="周杰伦 - 晴天 FLAC", site=1, category=MediaType.MUSIC.value),
        meta_info=MetaMusic.from_music_info(target),
        media_info=target,
    )
    execution = _execution_context()
    repository = Mock()
    repository.get.return_value = current
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.finish_subscribe_or_not = Mock()
    download_chain = Mock()

    def submit(**kwargs):
        """
        模拟外部提交，并验证策略传入真实搜索取消和副作用信号。
        """
        assert kwargs["contexts"] == [candidate]
        assert kwargs["governance"].cancelled() is False
        kwargs["governance"].mark_started()
        return [candidate], None

    download_chain.batch_download.side_effect = submit

    with patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._download_music_subscribe(prepared, target, [candidate], execution_context=execution)

    download_chain.batch_download.assert_called_once()
    assert execution.download_started is True
    chain.finish_subscribe_or_not.assert_called_once()
    assert chain.finish_subscribe_or_not.call_args.kwargs["subscribe"] is current
    assert chain.finish_subscribe_or_not.call_args.kwargs["downloads"] == [candidate]
    repository.update.assert_not_called()
    assert current.state == "S"
    assert execution.admission.release(execution.lease) is True


def test_music_automatic_search_cannot_download_after_pause():
    """
    音乐自动搜索也必须在下载提交前遵守最新暂停状态。
    """
    execution = _execution_context(allow_paused_search=False)
    repository = Mock()
    repository.get.return_value = _subscribe(state="S")
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.finish_subscribe_or_not = Mock()

    with patch("app.chain._music.DownloadChain") as download_chain:
        chain._download_music_subscribe(
            _subscribe(), _music_info(), [Context()], execution_context=execution,
        )

    download_chain.assert_not_called()
    chain.finish_subscribe_or_not.assert_not_called()
    assert execution.download_started is False
    assert execution.admission.release(execution.lease) is True


def test_music_paused_match_cannot_submit_download():
    """
    匹配执行上下文不能使用搜索任务的暂停放行规则。
    """
    repository = Mock()
    repository.get.return_value = _subscribe(state="S")
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.finish_subscribe_or_not = Mock()
    execution = _execution_context(operation="match")

    with patch("app.chain._music.DownloadChain") as download_chain:
        chain._download_music_subscribe(
            _subscribe(), _music_info(), [Context()], execution_context=execution,
        )

    download_chain.assert_not_called()
    chain.finish_subscribe_or_not.assert_not_called()
    assert execution.download_started is False
    assert execution.admission.release(execution.lease) is True


@pytest.mark.parametrize("cancel_at", ["entry", "preparing"])
def test_music_paused_search_still_cancels_before_submission(cancel_at):
    """
    暂停搜索的放行不能绕过入口或资源准备阶段的取消。
    """
    cancelled = [cancel_at == "entry"]
    execution = _execution_context(cancelled=lambda: cancelled[0])

    def on_phase(phase, _site_id):
        """
        在指定阶段模拟用户取消，保持搜索暂停放行与取消信号独立。
        """
        if phase == cancel_at:
            cancelled[0] = True

    execution.phase_changed = on_phase
    repository = Mock()
    repository.get.return_value = _subscribe(state="S")
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.finish_subscribe_or_not = Mock()

    with patch("app.chain._music.DownloadChain") as download_chain:
        with pytest.raises(SubscriptionSearchCancelled):
            chain._download_music_subscribe(
                _subscribe(), _music_info(), [Context()], execution_context=execution,
            )

    download_chain.assert_not_called()
    chain.finish_subscribe_or_not.assert_not_called()
    assert execution.download_started is False
    assert execution.admission.release(execution.lease) is True


def test_music_subscribe_filters_declared_bitrate_and_format():
    """
    音乐订阅应按规范化格式和最低码率过滤站点资源。
    """
    subscribe = _subscribe(audio_format="MP3", min_bitrate=320000)
    contexts = [
        Context(torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 MP3 192kbps", site=1, category=MediaType.MUSIC.value,
        )),
        Context(torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 MP3 320kbps", site=1, category=MediaType.MUSIC.value,
        )),
    ]
    chain = SubscribeChain()
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])

    matched = chain._filter_music_subscribe_contexts(subscribe, _music_info(), contexts)

    assert len(matched) == 1
    assert matched[0].meta_info.bitrate == 320000


def test_music_best_version_only_accepts_higher_audio_score():
    """
    音乐洗版只能接收高于当前版本的候选，并把音质分数写入下载优先级。
    """
    subscribe = _subscribe(best_version=1, current_priority=90)
    contexts = [
        Context(torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 FLAC 16bit 44.1kHz", site=1, category=MediaType.MUSIC.value,
        )),
        Context(torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 FLAC 24bit 96kHz", site=1, category=MediaType.MUSIC.value,
        )),
    ]
    chain = SubscribeChain()
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])

    matched = chain._filter_music_subscribe_contexts(subscribe, _music_info(), contexts)

    assert len(matched) == 1
    assert matched[0].meta_info.audio_quality_score == 96
    assert matched[0].torrent_info.pri_order == 96


def test_music_best_version_preserves_configured_format_priority():
    """
    音乐洗版应优先采用用户规则组给出的格式顺序，而非覆盖为自动音质分数。
    """
    subscribe = _subscribe(best_version=1, current_priority=90)
    context = Context(torrent_info=TorrentInfo(
        title="周杰伦 - 晴天 MP3 320kbps",
        site=1, category=MediaType.MUSIC.value,
    ))
    chain = SubscribeChain()

    def apply_rule_priority(**kwargs):
        """
        模拟音乐格式规则组把当前候选排到最高优先级。
        """
        kwargs["torrent_list"][0].pri_order = 100
        return kwargs["torrent_list"]

    chain.filter_torrents = Mock(side_effect=apply_rule_priority)

    matched = chain._filter_music_subscribe_contexts(
        subscribe,
        _music_info(),
        [context],
    )

    assert matched[0].meta_info.audio_quality_score == 80
    assert matched[0].torrent_info.pri_order == 100


def test_music_best_version_persists_downloaded_rule_priority():
    """
    音乐洗版成功后应按实际采用的规则优先级和音频参数更新当前版本。
    """
    subscribe = _subscribe(best_version=1, current_priority=90)
    meta = MetaMusic(title="晴天")
    meta.apply_audio_quality("MP3 320kbps")
    downloaded = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 MP3 320kbps",
            site=1, category=MediaType.MUSIC.value,
            pri_order=100,
        ),
        meta_info=meta,
    )
    download_chain = Mock()
    download_chain.batch_download.return_value = ([downloaded], None)
    subscribe_oper = Mock()
    updated = _subscribe(best_version=1, current_priority=100)
    subscribe_oper.get.return_value = subscribe
    subscribe_oper.update.return_value = updated
    chain = SubscribeChain()
    chain.finish_subscribe_or_not = Mock()
    _configure_subscription_write(chain, subscribe_oper)

    with patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._download_music_subscribe(subscribe, _music_info(), [downloaded])

    subscribe_oper.update.assert_called_once_with(
        subscribe.id,
        SubscriptionPatch({
            "current_priority": 100,
            "current_audio_format": "MP3",
            "current_bitrate": 320_000,
            "current_bit_depth": None,
            "current_sample_rate": None,
        }),
    )
    assert subscribe.current_priority == 90
    chain.finish_subscribe_or_not.assert_called_once()
    persisted = chain.finish_subscribe_or_not.call_args.kwargs["subscribe"]
    assert persisted.current_priority == updated.current_priority
    chain.finish_subscribe_or_not.assert_called_once()


def test_music_filter_keeps_cached_torrent_priority_isolated():
    """
    音乐订阅规则写入优先级时不得污染供其它订阅复用的 RSS 缓存。
    """
    subscribe = _subscribe(best_version=1, current_priority=90)
    source_torrent = TorrentInfo(
        title="周杰伦 - 晴天 MP3 320kbps",
        site=1, category=MediaType.MUSIC.value,
        pri_order=0,
    )
    source_context = Context(torrent_info=source_torrent)
    chain = SubscribeChain()

    def apply_rule_priority(**kwargs):
        """
        模拟过滤模块在传入对象上写入规则优先级。
        """
        kwargs["torrent_list"][0].pri_order = 100
        return kwargs["torrent_list"]

    chain.filter_torrents = Mock(side_effect=apply_rule_priority)

    matched = chain._filter_music_subscribe_contexts(
        subscribe,
        _music_info(),
        [source_context],
    )

    assert len(matched) == 1
    assert matched[0].torrent_info is not source_torrent
    assert matched[0].torrent_info.pri_order == 100
    assert source_torrent.pri_order == 0


def test_music_subscribe_matches_artist_from_resource_description():
    """
    站点主标题只有曲名时，应允许使用副标题中的艺术家完成目标复核。
    """
    subscribe = _subscribe()
    context = Context(torrent_info=TorrentInfo(
        title="晴天 FLAC",
        description="周杰伦 - 叶惠美 2003",
        site=1, category=MediaType.MUSIC.value,
    ))
    chain = SubscribeChain()
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])

    matched = chain._filter_music_subscribe_contexts(
        subscribe,
        _music_info(),
        [context],
    )

    assert len(matched) == 1


def test_music_rss_applies_subscription_words_without_mutating_cache():
    """
    RSS 与主动搜索使用同一订阅识别词，并保持缓存中的资源原文独立。
    """
    subscribe = _subscribe(custom_words="错误曲名 => 晴天")
    torrent = TorrentInfo(title="周杰伦 - 错误曲名 FLAC", site=1, category=MediaType.MUSIC.value)
    original_meta = MetaMusic.parse_resource(torrent.title)
    context = Context(torrent_info=torrent, meta_info=original_meta)
    chain = SubscribeChain()
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])

    matched = chain._filter_music_subscribe_contexts(subscribe, _music_info(), [context])

    assert len(matched) == 1
    assert matched[0].meta_info.title == "晴天"
    assert matched[0].meta_info.apply_words == ["错误曲名 => 晴天"]
    assert matched[0].meta_info is not original_meta
    assert context.meta_info.title == "错误曲名"
    assert context.torrent_info.title == "周杰伦 - 错误曲名 FLAC"


@pytest.mark.parametrize("album_target", [False, True])
def test_music_rss_rejects_subtitle_version_or_partial_album(album_target):
    """
    RSS 不能把副标题现场版或单曲所属专辑当作可自动下载的目标。
    """
    target = _music_info()
    if album_target:
        target.music_type = MUSIC_ENTITY_ALBUM
        target.title = target.album
    context = Context(torrent_info=TorrentInfo(
        title="周杰伦 - 晴天 FLAC",
        description="专辑：叶惠美" if album_target else "版本：Live",
        site=1, category=MediaType.MUSIC.value,
    ))
    chain = SubscribeChain()
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])

    assert chain._filter_music_subscribe_contexts(_subscribe(), target, [context]) == []


def test_album_best_version_waits_for_accumulated_full_coverage():
    """
    专辑洗版在累计曲目达到总数前不更新质量基线，达到后才允许更新。
    """
    subscribe = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        best_version=1,
        current_priority=90,
    )
    album = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        artists=["周杰伦"],
        total_tracks=11,
    )
    meta = MetaMusic.from_music_info(album)
    downloaded = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 叶惠美 FLAC",
            site=1, category=MediaType.MUSIC.value,
            pri_order=100,
        ),
        meta_info=meta,
        media_info=album,
        music_track_keys=["[1,1]"],
    )
    download_chain = Mock()
    download_chain.batch_download.return_value = ([downloaded], None)
    subscribe_oper = Mock()
    subscribe_oper.get.return_value = subscribe
    chain = SubscribeChain()
    _configure_subscription_write(chain, subscribe_oper)

    chain.finish_subscribe_or_not = Mock()
    with patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._download_music_subscribe(subscribe, album, [downloaded])

    subscribe_oper.update.assert_not_called()
    assert subscribe.current_priority == 90
    chain.finish_subscribe_or_not.assert_called_once()

    full_subscribe = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        downloaded_tracks=[f"[{index},1]" for index in range(1, 11)],
        best_version=1,
        current_priority=90,
    )
    updated = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        downloaded_tracks=full_subscribe.downloaded_tracks,
        best_version=1,
        current_priority=100,
    )
    subscribe_oper.reset_mock()
    subscribe_oper.get.return_value = full_subscribe
    subscribe_oper.update.return_value = updated
    chain.finish_subscribe_or_not.reset_mock()
    downloaded.music_track_keys = ["[11,1]"]

    with patch("app.chain._music.DownloadChain", return_value=download_chain):
        chain._download_music_subscribe(full_subscribe, album, [downloaded])

    subscribe_oper.update.assert_called_once()
    assert subscribe_oper.update.call_args.args[1].to_payload()["current_priority"] == 100


def test_music_subscribe_ignores_non_music_category():
    """
    音乐订阅不得自动下载未被站点分类为音乐的资源。
    """
    subscribe = _subscribe()
    context = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 叶惠美 FLAC",
            category=MediaType.MOVIE.value,
        )
    )
    search_chain = _search_chain_for_torrents([context])
    chain = SubscribeChain()
    chain.check_and_handle_existing_media = Mock(return_value=(False, {}))

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=_music_info()), \
            patch("app.chain.subscribe.search.SearchChain", return_value=search_chain), \
            patch("app.chain.search.execution.time.sleep"), \
            patch("app.chain._music.DownloadChain") as download_chain:
        chain._search_music_subscribe(subscribe)

    download_chain.assert_not_called()


def test_music_subscribe_ignores_unrelated_music_title():
    """
    即使站点分类为音乐，资源标题不含目标单曲或专辑名时也不得自动下载。
    """
    subscribe = _subscribe()
    context = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 七里香 FLAC",
            site=1, category=MediaType.MUSIC.value,
        )
    )
    search_chain = _search_chain_for_torrents([context])

    chain = SubscribeChain()
    chain.check_and_handle_existing_media = Mock(return_value=(False, {}))

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=_music_info()), \
            patch("app.chain.subscribe.search.SearchChain", return_value=search_chain), \
            patch("app.chain.search.execution.time.sleep"), \
            patch("app.chain._music.DownloadChain") as download_chain:
        chain._search_music_subscribe(subscribe)

    download_chain.assert_not_called()


def test_music_subscribe_skips_search_when_target_is_already_in_library():
    """
    单曲或完整专辑已在媒体库时应直接完成查重处理，不得重复搜索和下载。
    """
    subscribe = _subscribe()
    chain = SubscribeChain()
    chain.check_and_handle_existing_media = Mock(return_value=(True, {}))

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=_music_info()), \
            patch("app.chain.subscribe.search.SearchChain") as search_chain, \
            patch("app.chain._music.DownloadChain") as download_chain:
        chain._search_music_subscribe(subscribe)

    chain.check_and_handle_existing_media.assert_called_once()
    search_chain.assert_not_called()
    download_chain.assert_not_called()


def test_music_rss_match_reuses_cached_context_without_second_site_search():
    """
    订阅刷新应直接消费 RSS 音乐上下文，不得为每条音乐订阅再次调用站点搜索。
    """
    subscribe = _subscribe()
    target = _music_info()
    source_context = Context(
        torrent_info=TorrentInfo(
            title="周杰伦 - 晴天 FLAC",
            category=MediaType.MUSIC.value,
            site=1,
            site_name="MusicSite",
        )
    )
    subscribe_oper = Mock()
    subscribe_oper.list.return_value = [subscribe]
    subscribe_oper.get.return_value = subscribe
    download_chain = Mock()
    download_chain.batch_download.side_effect = lambda **kwargs: (kwargs["contexts"], None)
    chain = SubscribeChain()
    chain.check_and_handle_existing_media = Mock(return_value=(False, {}))
    chain.get_sub_sites = Mock(return_value=[1])
    chain.get_params = Mock(return_value={})
    chain.filter_torrents = Mock(side_effect=lambda **kwargs: kwargs["torrent_list"])
    chain.finish_subscribe_or_not = Mock()
    chain.subscription_repository = subscribe_oper

    torrent_helper = Mock()
    torrent_helper.filter_torrent.return_value = True
    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=target), \
            patch("app.chain._music.TorrentHelper", return_value=torrent_helper), \
            patch("app.chain._music.DownloadChain", return_value=download_chain), \
            patch.object(chain, "_music_search_chain") as search_chain, \
            patch.object(chain, "_music_media_chain") as media_chain:
        chain.match({"music.example": [source_context]})

    search_chain.assert_not_called()
    media_chain.assert_not_called()
    download_chain.batch_download.assert_called_once()
    matched_context = download_chain.batch_download.call_args.kwargs["contexts"][0]
    assert matched_context is not source_context
    assert matched_context.media_info is target
    assert matched_context.meta_info.org_string == "周杰伦 - 晴天 FLAC"
    chain.finish_subscribe_or_not.assert_called_once()


def test_album_subscription_uses_persisted_snapshot_when_remote_detail_is_unavailable():
    """
    远端详情短暂失败时应从订阅快照恢复专辑语义，不能按标题猜成第一首单曲。
    """
    subscribe = _subscribe(
        name="叶惠美",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        description="周杰伦 · Album · 2003-07-31",
        media_category=" 音乐 / 华语 // 专辑 ",
    )
    media_chain = _music_recognition_chain()

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored.music_type == MUSIC_ENTITY_ALBUM
    assert restored.album == "叶惠美"
    assert restored.artists == ["周杰伦"]
    assert restored.total_tracks == 11
    finalize_call = media_chain._finalize_recognition_result.call_args
    assert finalize_call.args == (restored,)
    assert finalize_call.kwargs["effective_override"] == ClassificationSelection(
        category_path=["音乐", "华语", "专辑"],
        source="subscription",
    )


def test_music_subscription_remote_result_uses_manual_category_override() -> None:
    """
    远端音乐详情应在订阅边界应用去空段后的手工分类覆盖。
    """
    subscribe = _subscribe(media_category=" 音乐 / 华语 // 流行 ")
    remote = _music_info()
    media_chain = _music_recognition_chain(remote)

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is remote
    finalize_call = media_chain._finalize_recognition_result.call_args
    assert finalize_call.args == (remote,)
    assert finalize_call.kwargs["effective_override"] == ClassificationSelection(
        category_path=["音乐", "华语", "流行"],
        source="subscription",
    )


def test_music_subscription_without_manual_category_keeps_automatic_classification() -> None:
    """
    空白手工分类应传入 None，使最终分类服务继续执行自动规则。
    """
    subscribe = _subscribe(media_category=" / / ")
    remote = _music_info()
    automatic = _music_info()
    automatic.set_library_category("音乐/自动")
    media_chain = _music_recognition_chain(remote)
    media_chain._finalize_recognition_result.side_effect = None
    media_chain._finalize_recognition_result.return_value = automatic

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is automatic
    assert restored.library_category == "音乐/自动"
    finalize_call = media_chain._finalize_recognition_result.call_args
    assert finalize_call.args == (remote,)
    assert finalize_call.kwargs["effective_override"] is None


def test_legacy_music_identity_failure_does_not_guess_entity_from_title():
    """
    旧订阅有标准 ID 却无实体类型时，识别失败后应保留订阅而不是误选标题搜索首项。
    """
    subscribe = _subscribe(music_type=None)
    media_chain = _music_recognition_chain()

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is None
    media_chain._finalize_recognition_result.assert_called_once_with(
        None,
        effective_override=None,
    )


def test_album_subscription_without_remote_id_uses_persisted_entity_snapshot():
    """
    专辑快照缺少远端 ID 时也不得退化为单曲识别。
    """
    subscribe = _subscribe(
        name="叶惠美",
        media_source=None,
        media_id=None,
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
    )

    media_chain = _music_recognition_chain()
    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored.music_type == MUSIC_ENTITY_ALBUM
    assert restored.total_tracks == 11
    media_chain.recognize_media.assert_not_called()
    media_chain._finalize_recognition_result.assert_called_once_with(
        restored,
        effective_override=None,
    )


def test_legacy_music_without_identity_uses_recording_recognition_boundary():
    """
    旧订阅缺少标准身份时只能恢复为单曲，不能消费全局搜索中的专辑或艺术家候选。
    """
    subscribe = _subscribe(
        media_source=None,
        media_id=None,
        music_type=None,
    )
    recording = _music_info()
    media_chain = _music_recognition_chain(recording)

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is recording
    media_chain.recognize_media.assert_called_once()
    call = media_chain.recognize_media.call_args
    assert isinstance(call.kwargs["meta"], MetaMusic)
    assert call.kwargs["mtype"] == MediaType.MUSIC


def test_legacy_music_subscription_rejects_artist_recognition_result():
    """
    旧订阅缺少实体类型时不得把艺术家识别结果迁移成可下载订阅。
    """
    subscribe = _subscribe(music_type=None)
    artist = MusicInfo(
        media_source="musicbrainz",
        media_id="artist-1",
        music_type=MUSIC_ENTITY_ARTIST,
        title="周杰伦",
        artists=["周杰伦"],
    )
    media_chain = _music_recognition_chain(artist)

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is None
    media_chain._finalize_recognition_result.assert_called_once_with(
        None,
        effective_override=None,
    )


def test_album_subscription_preserves_track_count_snapshot_when_remote_omits_it():
    """
    专辑远端详情暂缺曲目数时应复用持久化快照，且不得修改共享识别对象。
    """
    subscribe = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        media_id="release-group-1",
    )
    remote = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        artists=["周杰伦"],
        total_tracks=None,
    )
    media_chain = _music_recognition_chain(remote)

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = SubscribeChain._recognize_music_subscribe(subscribe)

    assert restored is not remote
    assert restored.total_tracks == 11
    assert remote.total_tracks is None


def test_async_music_subscription_remote_result_uses_manual_category_override() -> None:
    """
    异步远端识别结果应使用与同步路径一致的订阅分类覆盖。
    """
    subscribe = _subscribe(media_category=" 音乐 / 欧美 / 摇滚 ")
    remote = _music_info()
    media_chain = _music_recognition_chain(remote)

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = asyncio.run(
            SubscribeChain._async_recognize_music_subscribe(subscribe)
        )

    assert restored is remote
    media_chain.async_recognize_media.assert_awaited_once()
    finalize_call = media_chain._finalize_recognition_result.call_args
    assert finalize_call.args == (remote,)
    assert finalize_call.kwargs["effective_override"] == ClassificationSelection(
        category_path=["音乐", "欧美", "摇滚"],
        source="subscription",
    )


def test_async_music_subscription_fallback_snapshot_is_finalized() -> None:
    """
    异步远端失败后的持久化快照也必须经过同一最终分类入口。
    """
    subscribe = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        media_category=None,
    )
    media_chain = _music_recognition_chain()

    with patch("app.chain._music.MediaChain", return_value=media_chain):
        restored = asyncio.run(
            SubscribeChain._async_recognize_music_subscribe(subscribe)
        )

    assert restored.music_type == MUSIC_ENTITY_ALBUM
    assert restored.total_tracks == 11
    media_chain._finalize_recognition_result.assert_called_once_with(
        restored,
        effective_override=None,
    )


def test_album_subscription_finishes_only_after_accumulated_tracks():
    """
    专辑按跨资源累计的独立曲目数完成，单曲仍在任一成功下载后完成。
    """
    album_subscribe = _subscribe(
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
        downloaded_tracks=[f"[{index},1]" for index in range(1, 12)],
    )
    album = MusicInfo(
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        total_tracks=11,
    )

    assert SubscribeChain._is_music_download_complete(
        album_subscribe,
        album,
        [],
    ) is True
    assert SubscribeChain._is_music_download_complete(
        _subscribe(
            music_type=MUSIC_ENTITY_ALBUM,
            total_tracks=11,
            downloaded_tracks=["[1,1]"],
        ),
        album,
        [Context(music_track_keys=["[1,2]"])],
    ) is False
    assert SubscribeChain._is_music_download_complete(
        _subscribe(),
        _music_info(),
        [Context()],
    ) is True


def test_album_download_facts_accumulate_and_finish_at_total_tracks():
    """
    专辑下载事实跨轮次合并去重，达到总曲目数后才触发完成。
    """
    album_subscribe = _subscribe(
        name="叶惠美",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=3,
        downloaded_tracks=["[1,1]"],
    )
    album = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        total_tracks=3,
    )
    download = Context(
        torrent_info=TorrentInfo(title="叶惠美 FLAC", site=1, category=MediaType.MUSIC.value),
        meta_info=MetaMusic.from_music_info(album),
        media_info=album,
        music_track_keys=["[1,2]", "[1,2]", "[1,3]"],
    )
    subscribe_oper = Mock()
    chain = SubscribeChain()
    _configure_subscription_write(chain, subscribe_oper)

    with patch.object(SubscribeChain, "_SubscribeChain__finish_subscribe") as finish:
        chain.finish_subscribe_or_not(
            subscribe=album_subscribe,
            meta=MetaMusic.from_music_info(album),
            mediainfo=album,
            downloads=[download],
        )

    payload = subscribe_oper.update.call_args.args[1].to_payload()
    assert payload["downloaded_tracks"] == ["[1,1]", "[1,2]", "[1,3]"]
    finish.assert_called_once()
    completed = finish.call_args.kwargs["subscribe"]
    assert completed.downloaded_tracks == ["[1,1]", "[1,2]", "[1,3]"]


def test_music_subscribe_target_validation_enforces_entity_semantics():
    """
    单曲无需专辑曲目数，专辑必须有总曲目数，艺术家和实体错配均不可订阅。
    """
    recording = _music_info()
    recording.total_tracks = 11
    album = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        total_tracks=11,
    )

    assert SubscribeChain._validate_music_subscribe_target(
        recording, MUSIC_ENTITY_RECORDING
    ) is None
    assert SubscribeChain._validate_music_subscribe_target(album, MUSIC_ENTITY_ALBUM) is None
    assert "类型不匹配" in (
        SubscribeChain._validate_music_subscribe_target(album, MUSIC_ENTITY_RECORDING) or ""
    )
    album.total_tracks = None
    assert "总曲目数未知" in (
        SubscribeChain._validate_music_subscribe_target(album, MUSIC_ENTITY_ALBUM) or ""
    )
    assert "仅支持单曲或专辑" in (
        SubscribeChain._validate_music_subscribe_target(recording, "artist") or ""
    )


def test_recording_target_sync_clears_stale_album_track_count():
    """
    旧单曲订阅若误存所属专辑曲目数，刷新元数据时应主动清空。
    """
    subscribe = _subscribe(total_tracks=11)
    subscribe_oper = Mock()
    updated = _subscribe(total_tracks=None)
    subscribe_oper.update.return_value = updated

    chain = SubscribeChain()
    _configure_subscription_write(chain, subscribe_oper)
    result = chain._sync_music_subscribe_target(subscribe, _music_info())

    subscribe_oper.update.assert_called_once_with(
        subscribe.id,
        SubscriptionPatch({"total_tracks": None}),
    )
    assert result.total_tracks == updated.total_tracks
    assert subscribe.total_tracks == 11


def test_album_target_sync_does_not_clear_stable_track_count():
    """
    专辑详情缺少曲目数时，同步逻辑不得清空已确认的完整性快照。
    """
    subscribe = _subscribe(
        name="叶惠美",
        music_type=MUSIC_ENTITY_ALBUM,
        total_tracks=11,
    )
    album = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-1",
        music_type=MUSIC_ENTITY_ALBUM,
        title="叶惠美",
        album="叶惠美",
        total_tracks=None,
    )
    subscribe_oper = Mock()

    chain = SubscribeChain()
    chain.subscription_repository = subscribe_oper
    chain._sync_music_subscribe_target(subscribe, album)

    subscribe_oper.update.assert_not_called()
    assert subscribe.total_tracks == 11


def test_prepare_music_subscription_rejects_album_without_track_count():
    """
    搜索入口必须在同步和查库前拒绝无法验证完整覆盖的专辑。
    """
    subscribe = _subscribe(
        name="未知专辑",
        music_type=None,
        total_tracks=None,
    )
    album = MusicInfo(
        media_source="musicbrainz",
        media_id="release-group-unknown",
        music_type=MUSIC_ENTITY_ALBUM,
        title="未知专辑",
        album="未知专辑",
        total_tracks=None,
    )
    chain = SubscribeChain()
    chain.check_and_handle_existing_media = Mock()

    with patch.object(SubscribeChain, "_recognize_music_subscribe", return_value=album), \
            patch.object(SubscribeChain, "_sync_music_subscribe_target") as sync_target:
        prepared = chain._prepare_music_subscribe(subscribe)

    assert prepared is None
    sync_target.assert_not_called()
    chain.check_and_handle_existing_media.assert_not_called()


def test_subscribe_add_music_uses_explicit_entity_recognize():
    """
    带稳定身份的音乐订阅应按来源、ID 和实体直查，不再按标题换目标。
    """
    target = _music_info()
    media_chain = Mock()
    media_chain.recognize_media = Mock(return_value=target)
    # 落库入口已迁到 application/subscription/write.py，链路层能截到的接缝是 add_subscribe，
    # 它收到的正是链路交给写入路径的那份字段
    add_subscribe = Mock(return_value=(1, ""))

    with patch("app.chain.subscribe.create.MediaChain", return_value=media_chain), \
            patch("app.chain.subscribe.create.add_subscribe", add_subscribe), \
            patch("app.startup.composition.chain.MoviePilotServerHelper"), \
            patch.object(SubscribeChain, "_SubscribeChain__post_subscribe_added"):
        sid, err_msg = SubscribeChain().add(
            title="周杰伦 - 晴天",
            year="2003",
            mtype=MediaType.MUSIC,
            media_source="musicbrainz",
            media_id="recording-1",
            music_type=MUSIC_ENTITY_RECORDING,
            message=False,
        )

    assert sid == 1
    assert err_msg == ""
    media_chain.recognize_media.assert_called_once()
    routed_meta = media_chain.recognize_media.call_args.kwargs["meta"]
    assert isinstance(routed_meta, MetaMusic)
    assert routed_meta.media_id == "recording-1"
    assert media_chain.recognize_media.call_args.kwargs["media_source"] == MediaSource.MusicBrainz
    assert media_chain.recognize_media.call_args.kwargs["music_type"] == MUSIC_ENTITY_RECORDING
    media_chain.recognize_by_meta.assert_not_called()


@pytest.mark.parametrize(
    ("media_source", "media_id", "title"),
    [
        ("theaudiodb", "2109619", "Parachutes"),
        ("doubanmusic", "1401853", "范特西"),
    ],
)
def test_subscribe_add_music_routes_new_album_sources(
        media_source: str,
        media_id: str,
        title: str,
):
    """
    新增音乐源的专辑订阅应保留来源、原生 ID 与实体类型。
    """
    target = MusicInfo(
        media_source=media_source,
        media_id=media_id,
        music_type=MUSIC_ENTITY_ALBUM,
        title=title,
        album=title,
        total_tracks=10,
    )
    media_chain = Mock()
    media_chain.recognize_media = Mock(return_value=target)
    add_subscribe = Mock(return_value=(1, ""))

    with patch("app.chain.subscribe.create.MediaChain", return_value=media_chain), \
            patch("app.chain.subscribe.create.add_subscribe", add_subscribe), \
            patch("app.startup.composition.chain.MoviePilotServerHelper"), \
            patch.object(SubscribeChain, "_SubscribeChain__post_subscribe_added"):
        sid, err_msg = SubscribeChain().add(
            title=title,
            year="2000",
            mtype=MediaType.MUSIC,
            media_source=media_source,
            media_id=media_id,
            music_type=MUSIC_ENTITY_ALBUM,
            message=False,
        )

    assert sid == 1
    assert err_msg == ""
    media_chain.recognize_media.assert_called_once()
    assert media_chain.recognize_media.call_args.kwargs["media_source"] == MediaSource(media_source)
    assert media_chain.recognize_media.call_args.kwargs["media_id"] == media_id
    assert media_chain.recognize_media.call_args.kwargs["music_type"] == MUSIC_ENTITY_ALBUM
    assert add_subscribe.call_args.kwargs["media_source"] == MediaSource(media_source)
    assert add_subscribe.call_args.kwargs["media_id"] == media_id
    media_chain.recognize_by_meta.assert_not_called()


def test_subscribe_add_rejects_music_entity_mismatch_before_database_write():
    """
    请求专辑却识别为单曲时必须中止，不能创建完成语义错误的订阅。
    """
    media_chain = Mock()
    media_chain.recognize_media.return_value = _music_info()
    add_subscribe = Mock()

    with patch("app.chain.subscribe.create.MediaChain", return_value=media_chain), \
            patch("app.chain.subscribe.create.add_subscribe", add_subscribe):
        sid, err_msg = SubscribeChain().add(
            title="叶惠美",
            year="2003",
            mtype=MediaType.MUSIC,
            media_source="musicbrainz",
            media_id="recording-1",
            music_type=MUSIC_ENTITY_ALBUM,
            message=False,
        )

    assert sid is None
    assert "类型不匹配" in err_msg
    media_chain.recognize_by_meta.assert_not_called()
    add_subscribe.assert_not_called()


def test_subscribe_add_music_fails_fast_on_offline_fallback():
    """
    统一识别返回离线兜底（无远端 source）时订阅应直接失败，不写入数据库。
    """
    offline = MusicInfo(title="未知曲目", artists=["未知艺术家"])
    media_chain = Mock()
    media_chain.recognize_by_meta = Mock(return_value=offline)
    add_subscribe = Mock(return_value=(1, ""))

    with patch("app.chain.subscribe.create.MediaChain", return_value=media_chain), \
            patch("app.chain.subscribe.create.add_subscribe", add_subscribe):
        sid, err_msg = SubscribeChain().add(
            title="未知曲目",
            year=None,
            mtype=MediaType.MUSIC,
            message=False,
        )

    assert sid is None
    assert err_msg == "未识别到媒体信息"
    add_subscribe.assert_not_called()


def test_follow_preserves_album_entity_and_track_count():
    """
    Follow 专辑分享不得走影视标题解析，并须保留整专完成判定字段。
    """
    share = {
        "share_uid": "follow-user",
        "name": "叶惠美",
        "type": MediaType.MUSIC.value,
        "year": "2003",
        "media_source": "musicbrainz",
        "media_id": "release-group-1",
        "music_type": MUSIC_ENTITY_ALBUM,
        "total_tracks": 11,
        "filter_groups": [],
    }
    subscribe_oper = Mock()
    subscribe_oper.exists.return_value = False
    subscribe_oper.history_exists.return_value = False
    system_config = Mock()
    system_config.get.return_value = ["follow-user"]

    chain = SubscribeChain()
    chain.subscription_repository = subscribe_oper
    with patch("app.chain.subscribe.query.get_configured_system_config", return_value=system_config), \
            patch(
                "app.startup.composition.chain.MoviePilotServerHelper.get_subscribe_shares",
                return_value=[share],
    ), \
            patch("app.chain.subscribe.query.MetaInfo") as video_meta, \
            patch.object(SubscribeChain, "add", return_value=(1, "")) as add:
        chain.follow(repository=subscribe_oper)

    video_meta.assert_not_called()
    identity = SubscriptionIdentity(
        media_source=MediaSource.MusicBrainz,
        media_id="release-group-1",
        type=MediaType.MUSIC.value,
        music_type=MUSIC_ENTITY_ALBUM,
    )
    subscribe_oper.exists.assert_called_once_with(identity)
    subscribe_oper.history_exists.assert_called_once_with(identity)
    assert add.call_args.kwargs["music_type"] == MUSIC_ENTITY_ALBUM
    assert add.call_args.kwargs["total_tracks"] == 11


def test_refresh_enables_music_entry_fetch_when_music_subscribe_exists():
    """
    存在音乐订阅时，订阅刷新应要求种子链额外抓取站点音乐专用入口。
    """
    chain = SubscribeChain()
    subscribe_oper = Mock()
    subscribe_oper.list.side_effect = lambda state=None: [_subscribe(state="R")]
    chain.subscription_repository = subscribe_oper
    torrents_chain = Mock()
    torrents_chain.refresh_for_match.return_value = iter(())

    with patch("app.chain.subscribe.query.get_configured_system_config") as system_config, \
            patch("app.chain.subscribe.refresh.TorrentsChain", return_value=torrents_chain):
        system_config.return_value.get.return_value = []
        chain.refresh()

    torrents_chain.refresh_for_match.assert_called_once()
    assert torrents_chain.refresh_for_match.call_args.kwargs["sites"] == [1, 3]
    assert torrents_chain.refresh_for_match.call_args.kwargs["music_sites"] == {1, 3}


def test_disabled_music_subscriptions_do_not_refresh_or_create(monkeypatch):
    """
    仅剩音乐订阅时不刷新任何站点，不自动追加音乐入口，也不接受新音乐订阅。
    """
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    chain = object.__new__(SubscribeChain)
    chain.subscription_repository = Mock()
    chain.subscription_repository.list.return_value = [SimpleNamespace(type="音乐", state="R")]
    assert chain.get_subscribed_sites() is None
    assert chain.has_music_subscribe() is False
    assert chain.add(title="fixture", year="2026", mtype=MediaType.MUSIC) == (None, "音乐功能已关闭")
    assert asyncio.run(chain.async_add(title="fixture", year="2026", mtype=MediaType.MUSIC)) == (None, "音乐功能已关闭")
    chain.subscription_repository.list.assert_called_once_with()
    assert len(chain.subscription_repository.mock_calls) == 1


@pytest.mark.parametrize("configured, chosen, expected", [
    ([], [], [1, 3]), ([2, 3], [], [3]), ([], [1], [1]), ([1], [3], []), ([99], [], []),
])
def test_music_subscription_scope_is_independent(monkeypatch, configured, chosen, expected):
    """
    主动搜索和共享缓存匹配只认音乐订阅与单条限制的交集，空交集跳过外部工作。
    """
    settings = {SystemConfigKey.RssSites: [2], SystemConfigKey.MusicRssSites: configured,
                SystemConfigKey.MusicIndexerSites: [3]}
    monkeypatch.setattr("app.chain.subscribe.query.get_configured_system_config", lambda: settings)
    subscribe = _subscribe(sites=chosen)
    chain = SubscribeChain()
    assert chain.get_sub_sites(subscribe) == expected
    assert chain.get_sub_sites(_subscribe(type=MediaType.TV.value)) == [2]
    monkeypatch.setattr(chain, "subscription_repository", SimpleNamespace(list=lambda: [subscribe]))
    assert chain.get_subscribed_sites() == (expected or None)
    monkeypatch.setattr(chain, "filter_torrents", lambda **kwargs: kwargs["torrent_list"])
    contexts = [Context(torrent_info=TorrentInfo(
        title="周杰伦 - 晴天 FLAC", site=site, category=MediaType.MUSIC.value,
    )) for site in (1, 2, 3)]
    matches = chain._filter_music_subscribe_contexts(subscribe, _music_info(), contexts)
    assert [item.torrent_info.site for item in matches] == expected
    if not expected:
        search = Mock()
        target = _music_info()
        monkeypatch.setattr(chain, "_prepare_music_subscribe", lambda *_args, **_kwargs: (
            subscribe, target, MetaMusic.from_music_info(target),
        ))
        chain._process_search_subscription(subscribe, search)
        search.process.assert_not_called()


@pytest.mark.parametrize("regular, expected", [([2], [1, 2]), ([], [])])
def test_mixed_refresh_preserves_regular_scope(monkeypatch, regular, expected):
    """
    音乐与影视混合刷新时，影视不设限仍可刷新全部，音乐入口只在单条已选站点启用。
    """
    settings = {SystemConfigKey.RssSites: regular, SystemConfigKey.MusicRssSites: [1, 3]}
    monkeypatch.setattr("app.chain.subscribe.query.get_configured_system_config", lambda: settings)
    chain = SubscribeChain()
    subscriptions = [_subscribe(sites=[1]), _subscribe(sites=[3], state="S"), _subscribe(type=MediaType.TV.value)]
    monkeypatch.setattr(chain, "subscription_repository", SimpleNamespace(list=lambda: subscriptions))
    music_sites = set()
    assert chain.get_subscribed_sites(music_sites=music_sites) == expected
    assert music_sites == {1}
    assert chain.get_subscribed_sites(MediaType.MUSIC.value) == [1]
