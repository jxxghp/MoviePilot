"""
验证局域网发现的监听范围、服务记录及关闭行为，不访问真实网卡或组播网络。
"""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.adapters.network import mdns
from app.runtime.tasks import TaskRegistry


def test_listening_addresses(monkeypatch):
    """
    通配监听只覆盖在线内网地址，指定监听时不得泄漏其他网卡地址。
    """
    entries = {
        "lan": ["192.168.1.2", "10.0.0.1", "127.0.0.1", "8.8.8.8", "0.0.0.0"],
        "down": ["172.16.1.1"],
    }
    stats = {key: SimpleNamespace(isup=key == "lan") for key in entries}
    interfaces = {
        key: [SimpleNamespace(family=socket.AF_INET, address=ip) for ip in ips]
        for key, ips in entries.items()
    }
    interfaces["lan"].append(SimpleNamespace(family=socket.AF_INET6, address="::1"))
    monkeypatch.setattr(mdns.psutil, "net_if_stats", lambda: stats)
    monkeypatch.setattr(mdns.psutil, "net_if_addrs", lambda: interfaces)
    assert mdns._listening_addresses("0.0.0.0") == {"192.168.1.2", "10.0.0.1"}
    assert mdns._listening_addresses("10.0.0.1") == {"10.0.0.1"}
    assert not mdns._listening_addresses("127.0.0.1")
    monkeypatch.setattr(mdns.psutil, "net_if_addrs", MagicMock(side_effect=OSError("unavailable")))
    assert not mdns._listening_addresses("0.0.0.0")


@pytest.mark.asyncio
@pytest.mark.parametrize("name, label", [(" ", "MoviePilot"), (" 客厅.NAS ", "客厅-NAS"), ("家" * 40, "家" * 19)])
async def test_service_record_and_cleanup(monkeypatch, name, label):
    """
    使用真实服务记录和隔离发布器，确认实例名与主机分离并在取消后释放资源。
    """
    address = "192.168.1.2"
    registered = asyncio.Event()
    publisher = MagicMock()
    publisher.__aenter__.return_value = publisher

    async def register(info, *, allow_name_change):
        """
        记录注册参数并模拟异步通告完成。
        """
        assert allow_name_change
        assert info.name == f"{label}._moviepilot._tcp.local."
        assert info.server == "moviepilot-192-168-1-2.local."
        assert info.parsed_addresses() == [address]
        assert info.port == 4321 and not info.properties
        registered.set()
        return asyncio.sleep(0)

    publisher.async_register_service = register
    factory = MagicMock(return_value=publisher)
    monkeypatch.setattr(mdns, "AsyncZeroconf", factory)
    monkeypatch.setattr(mdns, "_listening_addresses", lambda host: {address})
    tasks = TaskRegistry()
    await mdns.advertise_moviepilot(tasks, "0.0.0.0", 4321, name)
    try:
        await asyncio.wait_for(registered.wait(), timeout=2)
        factory.assert_called_once_with(interfaces=[address], ip_version=mdns.IPVersion.V4Only)
    finally:
        assert await tasks.shutdown()
    publisher.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_multicast_unavailable(monkeypatch):
    """
    组播端口不可用时记录警告，允许主服务继续运行。
    """
    warning = MagicMock()
    monkeypatch.setattr(mdns.logger, "warning", warning)
    monkeypatch.setattr(mdns, "_listening_addresses", lambda host: {"10.0.0.1"})
    monkeypatch.setattr(mdns, "AsyncZeroconf", MagicMock(side_effect=OSError("unavailable")))
    tasks = TaskRegistry()
    await mdns.advertise_moviepilot(tasks, "0.0.0.0", 3001, "MoviePilot")
    await tasks.records[0].task
    warning.assert_called_once()
