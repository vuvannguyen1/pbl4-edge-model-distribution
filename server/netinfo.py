"""Địa chỉ mạng: IPv4 LAN của máy server (in link, mã QR), IP thật của client, hai máy có gọi thẳng
được nhau qua HTTP không."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Sequence
from typing import Any


def lan_ipv4() -> list[str]:
    """IPv4 của máy trên mạng LAN, card mạng ra Internet đứng đầu; bỏ loopback và 169.254.x.x."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # UDP không gửi gói nào, chỉ để hệ điều hành chọn card mạng
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [
            info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        ]
    except OSError:
        pass
    result: list[str] = []
    for ip in found:
        addr = ipaddress.ip_address(ip)
        if not (addr.is_loopback or addr.is_link_local) and ip not in result:
            result.append(ip)
    return result


# Cổng HTTPS của server.serve chuyển nguyên byte sang cổng HTTP, nên ứng dụng thấy mọi client là
# 127.0.0.1. Bảng này giữ: cổng nguồn của kết nối nội bộ -> IP thật ở đầu kia.
_forwarded: dict[int, str] = {}


def remember_forwarded(port: int, ip: str) -> None:
    _forwarded[port] = ip


def forget_forwarded(port: int) -> None:
    _forwarded.pop(port, None)


def real_ip(client: Sequence[Any] | None) -> str:
    """IP của client từ `(host, port)` mà uvicorn báo, nhìn xuyên qua cổng HTTPS nội bộ."""
    if not client:
        return ""
    host, port = client[0], client[1]
    return _forwarded.get(port, host) if host == "127.0.0.1" else host


def directly_reachable(requester_ip: str, peer_ip: str) -> bool:
    """Máy `requester_ip` có mở được `http://<peer_ip>:<cổng>` không, theo IP mà server thấy.

    IP công khai là IP của router (NAT), gọi vào đó không tới được máy phía sau. IP không công khai
    (192.168.x, 10.x, cả 100.64.x của Tailscale/VPN) thì hai máy cùng mạng với server.
    """
    try:
        requester, peer = ipaddress.ip_address(requester_ip), ipaddress.ip_address(peer_ip)
    except ValueError:
        return True  # tên host, không suy ra được mạng: cứ thử, lỗi thì lấy từ server
    if peer.is_loopback:
        return requester.is_loopback
    return not (requester.is_global or peer.is_global)
