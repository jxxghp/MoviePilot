"""
验证插件公开 SDK 的导出与兼容调用契约。
"""

import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.schemas.types import MessageType
from app.sdk.cache import Cache, cached
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import (
    MediaInfo,
    MetaBase,
    MetaInfo,
    MetaMusic,
    NfoReader,
    set_custom_separator,
)
from app.sdk.network import RequestUtils, RssHelper, SitesHelper
# 惰性导出，静态分析不可见。
from app.sdk.plugin import ModuleManager, PluginChain, PluginManager, _PluginBase  # pylint: disable=no-name-in-module
from app.sdk.plugin import base as plugin_base
from app.sdk.services import NotificationHelper
from app.sdk.utilities import StringUtils as UtilityStringUtils
from app.sdk.utilities import convert, decrypt, encrypt


PROJECT_ROOT = Path(__file__).parents[3]


def test_sdk_exports_canonical_plugin_interfaces():
    """
    SDK 应复用 canonical 对象，不复制实现或制造第二套单例。
    """
    from app.domain.context import MediaInfo as CanonicalMediaInfo
    from app.domain.meta.customization import (
        set_custom_separator as canonical_set_custom_separator,
    )
    from app.domain.meta.metabase import MetaBase as CanonicalMetaBase
    from app.domain.meta.metamusic import MetaMusic as CanonicalMetaMusic
    from app.domain.metainfo import MetaInfo as CanonicalMetaInfo
    from app.domain.scraper import NfoReader as CanonicalNfoReader
    LegacyDomainStringUtils = importlib.import_module(
        "app.domain.string"
    ).StringUtils
    from app.foundation.crypto import CryptoJsUtils
    from app.foundation.text import convert as canonical_convert
    from app.runtime.extensions.module.manager import ModuleManager as CanonicalModuleManager
    from app.runtime.extensions.plugin.manager import PluginManager as CanonicalPluginManager
    from app.adapters.network.http import RequestUtils as CanonicalRequestUtils
    from app.application.rss import RssHelper as CanonicalRssHelper
    # 此用例覆盖运行时惰性导出，静态检查无法解析该公开入口。
    from app.application.site.sites import SitesHelper as CanonicalSitesHelper  # pylint: disable=import-error,no-name-in-module
    from app.runtime.cache import Cache as CanonicalCache
    from app.runtime.cache import cached as canonical_cached
    from app.runtime.config import settings as canonical_settings
    from app.runtime.events import Event as CanonicalEvent
    from app.runtime.events import eventmanager as canonical_eventmanager
    from app.runtime.log import logger as canonical_logger
    from app.application.notification import NotificationHelper as CanonicalNotificationHelper

    assert Cache is CanonicalCache
    assert cached is canonical_cached
    assert settings is canonical_settings
    assert Event is CanonicalEvent
    assert eventmanager is canonical_eventmanager
    assert logger is canonical_logger
    assert MediaInfo is CanonicalMediaInfo
    assert set_custom_separator is canonical_set_custom_separator
    assert MetaBase is CanonicalMetaBase
    assert MetaInfo is CanonicalMetaInfo
    assert MetaMusic is CanonicalMetaMusic
    assert NfoReader is CanonicalNfoReader
    assert RequestUtils is CanonicalRequestUtils
    assert RssHelper is CanonicalRssHelper
    assert SitesHelper is CanonicalSitesHelper
    assert NotificationHelper is CanonicalNotificationHelper
    assert UtilityStringUtils is LegacyDomainStringUtils
    assert decrypt is CryptoJsUtils.decrypt
    assert encrypt is CryptoJsUtils.encrypt
    assert convert is canonical_convert
    assert ModuleManager is CanonicalModuleManager
    assert PluginManager is CanonicalPluginManager
    assert CanonicalPluginManager.__module__ == "app.runtime.extensions.plugin.manager"


def test_legacy_common_crypto_aliases_round_trip():
    """
    v1 插件使用的 common 加解密符号应保持 CryptoJS 密文兼容。
    """
    legacy_common = importlib.import_module("app.utils.common")
    legacy_decrypt = legacy_common.decrypt
    legacy_encrypt = legacy_common.encrypt

    message = b"moviepilot-plugin-compat"
    passphrase = b"0123456789abcdef"

    assert legacy_decrypt(legacy_encrypt(message, passphrase), passphrase) == message


def test_sdk_plugin_package_exports_contract_base_and_managers():
    """
    插件 SDK 包根导出契约基类与管理器，并复用 canonical 身份。
    """
    from app.chain.base import ChainBase
    from app.runtime.extensions.module.manager import (
        ModuleManager as CanonicalModuleManager,
    )
    from app.runtime.extensions.plugin.manager import (
        PluginManager as CanonicalPluginManager,
    )
    from app.sdk.plugin.base import PluginChain as CanonicalPluginChain
    from app.sdk.plugin.base import _PluginBase as CanonicalPluginBase

    assert _PluginBase is CanonicalPluginBase
    assert PluginChain is CanonicalPluginChain
    assert issubclass(PluginChain, ChainBase)
    assert ModuleManager is CanonicalModuleManager
    assert PluginManager is CanonicalPluginManager


def test_sdk_plugin_contract_import_does_not_load_managers():
    """
    仅导入契约基类不得连带拉起插件与模块管理器。
    """
    script = """
import sys
from app.sdk.plugin import _PluginBase

assert _PluginBase is not None
for name in (
    "app.sdk.plugin.manager",
    "app.runtime.extensions.plugin.manager",
    "app.runtime.extensions.module.manager",
):
    assert name not in sys.modules, name
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_browser_sdk_import_is_provider_free():
    """
    仅导入浏览器 SDK 不得加载浏览器或虚拟显示实现。
    """
    script = """
import sys
import app.sdk.browser

for name in (
    "cloakbrowser",
    "pyvirtualdisplay",
    "app.adapters.network.browser",
    "app.adapters.system.display.resource",
):
    assert name not in sys.modules, name
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_feishu_sdk_exports_host_long_connection():
    """
    飞书 SDK 复用宿主传输实现，插件与宿主飞书模块是同一个类。
    """
    from app.adapters.network import feishu as feishu_adapter
    from app.sdk import feishu as feishu_sdk

    assert feishu_sdk.FeishuLongConnection is feishu_adapter.FeishuLongConnection
    assert feishu_sdk.FatalConnectionError is feishu_adapter.FatalConnectionError
    assert feishu_sdk.FEISHU_DOMAIN == "https://open.feishu.cn"


def test_browser_sdk_exports_queue_status_and_cancellation_contracts():
    """
    浏览器 SDK 应复用 canonical 队列状态、取消边界与异常类型，不复制运行时状态。
    """
    from app.runtime import browser as runtime_browser
    from app.sdk import browser as browser_sdk

    assert browser_sdk.BrowserQueueStatus is runtime_browser.BrowserQueueStatus
    assert (
        browser_sdk.BrowserQueueCancelledError
        is runtime_browser.BrowserQueueCancelledError
    )
    assert (
        browser_sdk.BrowserOperationTimeoutError
        is runtime_browser.BrowserOperationTimeoutError
    )
    assert browser_sdk.browser_request is runtime_browser.browser_request
    assert (
        browser_sdk.get_browser_queue_status
        is runtime_browser.get_browser_queue_status
    )


def test_browser_sdk_delegates_sync_and_async_launch(monkeypatch):
    """
    SDK 只转发浏览器参数，不复制宿主生命周期实现。
    """
    from app.sdk import browser as browser_sdk
    from app.adapters.network import browser as browser_adapter

    sync_context = object()
    async_context = object()
    sync_launch = MagicMock(return_value=sync_context)
    async_launch = AsyncMock(return_value=async_context)
    monkeypatch.setattr(browser_adapter, "launch_browser_context", sync_launch)
    monkeypatch.setattr(browser_adapter, "launch_browser_context_async", async_launch)

    assert browser_sdk.launch_browser_context(headless=False, locale="zh-CN") is sync_context

    async def run_async():
        return await browser_sdk.launch_browser_context_async(
            headless=True,
            timezone="Asia/Shanghai",
        )

    import asyncio

    assert asyncio.run(run_async()) is async_context
    sync_launch.assert_called_once_with(headless=False, locale="zh-CN")
    async_launch.assert_awaited_once_with(
        headless=True,
        timezone="Asia/Shanghai",
    )


def test_browser_sdk_delegates_sync_and_async_context(monkeypatch):
    """
    SDK 浏览器任务上下文应转发取消条件、排队超时与其余参数，不复制生命周期逻辑。
    """
    import asyncio
    from contextlib import asynccontextmanager, contextmanager

    from app.adapters.network import browser as browser_adapter
    from app.sdk import browser as browser_sdk

    sync_context = object()
    async_context = object()
    sync_calls: list[dict] = []
    async_calls: list[dict] = []

    @contextmanager
    def fake_browser_context(**kwargs):
        sync_calls.append(kwargs)
        yield sync_context

    @asynccontextmanager
    async def fake_browser_context_async(**kwargs):
        async_calls.append(kwargs)
        yield async_context

    def cancel_check() -> bool:
        return False

    monkeypatch.setattr(browser_adapter, "browser_context", fake_browser_context)
    monkeypatch.setattr(
        browser_adapter,
        "browser_context_async",
        fake_browser_context_async,
    )

    with browser_sdk.browser_context(
        headless=False,
        cancelled=cancel_check,
        queue_timeout=12.5,
        locale="zh-CN",
    ) as entered_sync:
        assert entered_sync is sync_context

    async def run_async():
        async with browser_sdk.browser_context_async(
            headless=True,
            cancelled=cancel_check,
            queue_timeout=8.0,
            timezone="Asia/Shanghai",
        ) as entered_async:
            assert entered_async is async_context

    asyncio.run(run_async())
    assert sync_calls == [
        {
            "headless": False,
            "cancelled": cancel_check,
            "queue_timeout": 12.5,
            "locale": "zh-CN",
        }
    ]
    assert async_calls == [
        {
            "headless": True,
            "cancelled": cancel_check,
            "queue_timeout": 8.0,
            "timezone": "Asia/Shanghai",
        }
    ]


@pytest.mark.parametrize(("plugin_icon", "override", "expected"), [
    ("signin.png", None, "plugin:signin.png"),
    ("signin.png", "site:7", "site:7"),
    (None, None, None),
])
def test_plugin_notifications_default_to_declared_icon(monkeypatch, plugin_icon, override, expected):
    """
    插件通知缺省携带自身图标引用，显式传入的来源图标优先，未声明图标时保持为空。
    """
    monkeypatch.setattr(plugin_base, "settings", SimpleNamespace(MP_DOMAIN=lambda path: None))
    plugin = SimpleNamespace(chain=Mock(), plugin_icon=plugin_icon)
    extra = {"icon": override} if override else {}
    _PluginBase.post_message(plugin, mtype=MessageType.Plugin, title="签到完成", **extra)
    message = plugin.chain.post_message.call_args.args[0]
    assert message.icon == expected
    assert message.image is None and message.poster is None
