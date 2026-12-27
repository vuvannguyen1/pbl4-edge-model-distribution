"""Chọn peer cho một lượt tải: máy khác đã có đủ variant và nói cùng cách P2P."""

from __future__ import annotations

from server.config import Settings
from server.devices import WEB_RUNTIME, Device, DeviceStore
from server.netinfo import directly_reachable
from server.planner import PeerSource
from server.signaling import SignalHub
from server.state import StateStore


def find_peers(
    requester: Device,
    variant_id: str,
    *,
    settings: Settings,
    state: StateStore,
    devices: DeviceStore,
    signals: SignalHub,
) -> list[PeerSource]:
    """Peer hợp lệ: khác thiết bị, đã complete variant, chưa bị báo sai, và cùng cách P2P.

    Không xét lớp thiết bị: cùng variant là cùng một file, mỗi miếng đều được kiểm SHA-256,
    nên hai máy khác cấu hình vẫn chia sẻ được. Lớp thiết bị chỉ dùng để chọn model.

    Mỗi cặp máy dùng một trong hai cách, ưu tiên cách trên:

    - HTTP `http://<ip>:<peer_port>`: hai client Python cùng mạng nội bộ. Nhanh nhất, nhưng
      không đi qua được router (NAT) và trình duyệt không gọi được.
    - WebRTC `webrtc://<device_id>`: trình duyệt, hoặc client Python có aiortc; chạy được cả khi
      hai máy khác mạng. Máy gửi phải đang online (long-poll /api/signal trong vòng 12 s).
    """
    if not settings.peer_enabled:
        return []
    speaks_http = requester.runtime_family != WEB_RUNTIME
    peers: list[PeerSource] = []
    for device_id in state.devices_with_complete(variant_id):
        if device_id == requester.device_id:
            continue
        device = devices.get(device_id)
        if device is None:
            continue
        origin = None
        if speaks_http and directly_reachable(requester.ip, device.ip):
            origin = device.peer_origin
            if origin is not None and origin == requester.peer_origin:
                continue
        if origin is None and requester.speaks_webrtc and signals.is_online(device_id):
            origin = device.webrtc_origin
        if origin is None or state.is_banned(origin):
            continue
        peers.append(PeerSource(device_id=device_id, origin=origin, name=device.name))
    return peers
