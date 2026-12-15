"""
验证媒体服务器模块基类按条目刷新分发与异常隔离。
"""

from pathlib import Path
from unittest.mock import MagicMock

from app.modules.jellyfin import JellyfinModule
from app.schemas.mediaserver import RefreshMediaItem
from app.schemas.types import MediaType


def _module_with_instances(*instances) -> JellyfinModule:
    """
    构造仅持有模拟媒体服务器实例的模块。
    """
    module = object.__new__(JellyfinModule)
    module._instances = {f"server-{index}": instance for index, instance in enumerate(instances)}
    return module


def test_mediaserver_refresh_items_fans_out_and_isolates_failures() -> None:
    """
    刷新请求分发到所有支持的实例，单个实例异常不影响其余实例。
    """
    success = MagicMock()
    failure = MagicMock()
    failure.refresh_library_by_items.side_effect = RuntimeError("refresh failed")
    legacy = object()
    module = _module_with_instances(success, failure, legacy)
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]

    module.mediaserver_refresh_items(items)

    success.refresh_library_by_items.assert_called_once_with(items)
    failure.refresh_library_by_items.assert_called_once_with(items)


def test_mediaserver_refresh_items_ignores_empty_request() -> None:
    """
    空请求不触发任何媒体服务器刷新。
    """
    server = MagicMock()
    module = _module_with_instances(server)

    module.mediaserver_refresh_items([])

    server.refresh_library_by_items.assert_not_called()
