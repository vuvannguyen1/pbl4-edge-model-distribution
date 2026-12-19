"""Danh sách ICE server (STUN/TURN) cho P2P WebRTC giữa hai máy khác mạng.

Hai máy ở hai mạng khác nhau chỉ biết IP nội bộ của mình. STUN cho mỗi máy biết IP:cổng công khai
mà router (NAT) cấp, đủ để "đục lỗ" NAT và truyền thẳng. Vài mạng (4G, NAT đối xứng, tường lửa chặn
UDP) không đục được: cần TURN chuyển tiếp dữ liệu (đã mã hoá DTLS). Không có TURN thì client lấy
miếng từ server như cũ.

TURN nhận một trong hai kiểu tài khoản:
- `turn_secret` (coturn `use-auth-secret`): server ký tài khoản tạm cho từng thiết bị, tự hết hạn.
- `turn_username` + `turn_credential`: tài khoản cố định của nhà cung cấp, mọi client đều thấy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

from server.config import Settings

TURN_TTL_S = 3600  # chỉ cần còn hạn lúc mở kết nối; client xin lại sau vài phút


def turn_problem(settings: Settings) -> str | None:
    """Lý do TURN không dùng được, None nếu ổn (hoặc không cấu hình TURN).

    TURN thiếu tài khoản thì trình duyệt từ chối tạo RTCPeerConnection: hỏng cả P2P trong LAN.
    """
    if not settings.turn_urls or settings.turn_secret:
        return None
    if settings.turn_username and settings.turn_credential:
        return None
    return (
        "có PBL4_TURN_URLS nhưng thiếu PBL4_TURN_USERNAME/PBL4_TURN_CREDENTIAL "
        "(hoặc PBL4_TURN_SECRET): bỏ qua TURN, chỉ dùng STUN"
    )


def ice_servers(
    settings: Settings, device_id: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Đúng dạng `RTCConfiguration.iceServers` của WebRTC. Rỗng: chỉ nối được trong LAN."""
    servers: list[dict[str, Any]] = []
    if settings.stun_urls:
        servers.append({"urls": list(settings.stun_urls)})
    if settings.turn_urls and turn_problem(settings) is None:
        username, credential = settings.turn_username, settings.turn_credential
        if settings.turn_secret:
            expires = int((time.time() if now is None else now) + TURN_TTL_S)
            username = f"{expires}:{device_id}"
            digest = hmac.new(settings.turn_secret.encode(), username.encode(), hashlib.sha1)
            credential = base64.b64encode(digest.digest()).decode()
        servers.append(
            {"urls": list(settings.turn_urls), "username": username, "credential": credential}
        )
    return servers
