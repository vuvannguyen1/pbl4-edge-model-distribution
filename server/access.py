"""Chặn dashboard với người truy cập từ Internet.

`/admin-api` không có đăng nhập (upload, tắt model, đọc log): trong LAN thì chấp nhận được, nhưng
khi mở server ra Internet (tunnel, reverse proxy, mở cổng router) thì ai có link cũng vào được. Từ
ngoài chỉ dùng được trang `/app`, Protocol 1.0 (`/api/*`) và hai endpoint mà client cần.
"""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import RedirectResponse

from server.http_utils import error_response
from server.netinfo import lan_ipv4, real_ip

# Tunnel và reverse proxy chạy trên chính máy server nên kết nối đến từ 127.0.0.1; các header này
# cho biết request thật ra đến từ nơi khác.
PROXY_HEADERS = ("x-forwarded-for", "cf-connecting-ip", "forwarded")
PROTECTED_PREFIXES = ("/admin-api", "/ui", "/docs", "/redoc", "/openapi.json")
PUBLIC_PREFIX = "/ui/shared"  # CSS/JS/font dùng chung với trang /app
PUBLIC_ENDPOINTS = (
    ("GET", re.compile(r"/admin-api/variants")),  # danh sách model để người dùng chọn
    ("POST", re.compile(r"/admin-api/devices/[^/]+/heartbeat")),  # client Python báo còn chạy
)


@lru_cache(maxsize=1)
def _own_ips() -> frozenset[str]:
    return frozenset(lan_ipv4())


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def is_external(scope: Any, public_host: str = "") -> bool:
    """True nếu request đến từ ngoài mạng nội bộ."""
    headers = Headers(scope=scope)
    if any(name in headers for name in PROXY_HEADERS):
        return True
    if public_host and urlsplit(f"//{headers.get('host', '')}").hostname == public_host:
        return True
    ip = real_ip(scope.get("client"))
    try:
        # máy server có IP công khai (VPS, mạng trường) vẫn tự mở được dashboard của mình
        return ipaddress.ip_address(ip).is_global and ip not in _own_ips()
    except ValueError:
        return False  # không phải IP (TestClient)


def is_protected(method: str, path: str) -> bool:
    if _under(path, PUBLIC_PREFIX):
        return False
    if any(method == m and pattern.fullmatch(path) for m, pattern in PUBLIC_ENDPOINTS):
        return False
    return any(_under(path, prefix) for prefix in PROTECTED_PREFIXES)


class ExternalAccessGuard:
    """Middleware ASGI thuần (cùng lý do với `IsolationHeaders`: giữ được is_disconnected)."""

    def __init__(self, app: Any, public_host: str = "") -> None:
        self.app = app
        self.public_host = public_host

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and is_external(scope, self.public_host):
            if scope["path"] == "/":
                # "/" bình thường dẫn tới dashboard; người ở ngoài cần trang client
                await RedirectResponse("/app/")(scope, receive, send)
                return
            if is_protected(scope["method"], scope["path"]):
                response = error_response(
                    "BAD_REQUEST", "Dashboard chỉ mở được từ mạng nội bộ của server.", 403
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
