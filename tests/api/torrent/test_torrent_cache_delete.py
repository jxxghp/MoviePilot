"""
种子缓存删除接口回归测试。
"""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

from app.api.endpoints.torrent import delete_cache
from app.chain.torrents import TorrentsChain
from app.domain.context import Context, TorrentInfo
from app.foundation.crypto import HashUtils


def _mock_chain(cache_data: dict) -> Mock:
    """
    构造可记录缓存读写的种子链替身。
    """
    chain = Mock()
    chain.async_get_torrents = AsyncMock(return_value=cache_data)
    chain.split_cache_contexts = TorrentsChain.split_cache_contexts
    chain.cache_files = Mock(return_value=("video-cache", "music-cache"))
    chain.async_save_cache = AsyncMock()
    return chain


def _torrent_hash(torrent_info: TorrentInfo) -> str:
    """
    与删除接口一致的种子 hash 计算。
    """
    return HashUtils.md5(f"{torrent_info.title}{torrent_info.description}")


def test_delete_cache_keeps_none_torrent_info_items():
    """
    缓存同时含 None 项和目标项时，删除目标后 None 项应保留。
    """
    target = TorrentInfo(title="目标种子", description="目标描述")
    none_item = Context()
    cache = {"site.example": [none_item, Context(torrent_info=target)]}
    chain = _mock_chain(cache)

    with patch("app.api.endpoints.torrent.TorrentsChain", return_value=chain):
        response = asyncio.run(
            delete_cache(domain="site.example", torrent_hash=_torrent_hash(target), _=Mock())
        )

    assert response.success is True
    video_cache, _ = chain.async_save_cache.await_args_list[0].args
    kept = video_cache["site.example"]
    assert [context.torrent_info for context in kept] == [None]


def test_delete_cache_reports_missing_when_only_none_items_present():
    """
    目标不存在但缓存只有 None 项时，应返回未找到而不是删除成功。
    """
    none_item = Context()
    cache = {"site.example": [none_item]}
    chain = _mock_chain(cache)

    with patch("app.api.endpoints.torrent.TorrentsChain", return_value=chain):
        response = asyncio.run(
            delete_cache(
                domain="site.example",
                torrent_hash=HashUtils.md5("不存在的标题不存在的描述"),
                _=Mock(),
            )
        )

    assert response.success is False
    chain.async_save_cache.assert_not_awaited()
