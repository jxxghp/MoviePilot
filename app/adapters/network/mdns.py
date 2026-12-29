"""
通过 DNS-SD 向同一局域网内的电视发布 MoviePilot HTTP 服务。
"""

import asyncio
import socket
from ipaddress import IPv4Address, IPv4Network

import psutil
from zeroconf import IPVersion, ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

from app.runtime.log import logger
from app.runtime.tasks import TaskRegistry

_SERVICE_TYPE = "_moviepilot._tcp.local."
_LAN_NETWORKS = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))


def _listening_addresses(host: str) -> set[str]:
    """
    只选择启用中的局域网网卡，避免向其他网络发布未监听的地址。

    :param host: 后端绑定的 IPv4 地址，0.0.0.0 表示全部网卡
    :return: 与监听范围相符的本地 IPv4 地址
    """
    try:
        stats = psutil.net_if_stats()
        interfaces = psutil.net_if_addrs()
    except (OSError, psutil.Error) as exc:
        logger.warning("读取局域网网卡失败：%s", exc)
        return set()
    return {
        entry.address
        for interface, entries in interfaces.items()
        if interface in stats and stats[interface].isup
        for entry in entries
        if entry.family == socket.AF_INET and host in ("0.0.0.0", entry.address)
        and any(IPv4Address(entry.address) in network for network in _LAN_NETWORKS)
    }


async def _publish(address: str, port: int, name: str) -> None:
    """
    每张网卡只通告自己的地址。任务取消时由异步上下文撤销记录并关闭套接字。

    :param address: 该网卡的局域网地址
    :param port: 后端 HTTP 端口
    :param name: 供电视显示的实例名
    """
    try:
        info = ServiceInfo(
            _SERVICE_TYPE,
            f"{name}.{_SERVICE_TYPE}",
            parsed_addresses=[address],
            port=port,
            server=f"moviepilot-{address.replace('.', '-')}.local.",
        )
        async with AsyncZeroconf(interfaces=[address], ip_version=IPVersion.V4Only) as publisher:
            announced = await publisher.async_register_service(info, allow_name_change=True)
            await announced
            logger.info("已发布局域网发现服务 %s，端口 %s", info.name, port)
            await asyncio.Event().wait()
    except Exception as exc:
        logger.warning("网卡 %s 的局域网发现服务不可用：%s", address, exc)


async def advertise_moviepilot(tasks: TaskRegistry, host: str, port: int, name: str) -> None:
    """
    在后台登记可用的局域网服务，网卡不可用时保留手动连接能力。

    :param tasks: 当前应用的后台任务登记器，负责在关停时撤销各网卡广播
    :param host: API 监听地址
    :param port: API 实际监听端口
    :param name: 自定义实例名，空白时使用产品名
    """
    enumeration = tasks.create_sync(_listening_addresses, host, owner="startup.mdns.addresses")
    addresses = await asyncio.shield(enumeration)
    # 实例名是单个 DNS 标签，为同名自动编号预留字节，并保留完整的中文字符。
    label = name.strip().replace(".", "-").encode("utf-8")[:59].decode("utf-8", "ignore") or "MoviePilot"
    for address in addresses:
        tasks.create(_publish(address, port, label), owner="startup.mdns.interface")
