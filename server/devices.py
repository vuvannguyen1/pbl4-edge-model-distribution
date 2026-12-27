"""Lưu thiết bị đã đăng ký và tính device_class (mục 7 của protocol)."""

from __future__ import annotations

import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_ARCH_MAP = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7l": "arm32",
    "armv8l": "arm32",
    "x86_64": "x64",
    "amd64": "x64",
}

RAM_LOW_MB = 4096
RAM_HIGH_MB = 8192
WEB_RUNTIME = "onnxruntime-web"
NATIVE_RUNTIME = "onnxruntime"
MOBILE_PLATFORMS = {"android", "android_browser", "ios_browser"}


def clean_name(name: str) -> str:
    """Bỏ khoảng trắng thừa, chuẩn hoá dấu tiếng Việt."""
    return " ".join(unicodedata.normalize("NFC", name).split())


def arch_bucket(cpu_arch: str) -> str | None:
    """`aarch64`/`arm64` -> arm64, `armv7l`/`armv8l` -> arm32, `x86_64`/`amd64` -> x64."""
    return _ARCH_MAP.get(cpu_arch.strip().lower())


def ram_bucket(ram_mb: int) -> str:
    if ram_mb < RAM_LOW_MB:
        return "lt4gb"
    if ram_mb <= RAM_HIGH_MB:
        return "4-8gb"
    return "gt8gb"


def compute_device_class(platform: str, cpu_arch: str, ram_mb: int) -> str:
    """Trả `{platform}_{arch}_{ram}`; ném ValueError nếu kiến trúc không thuộc 3 nhóm."""
    arch = arch_bucket(cpu_arch)
    if arch is None:
        raise ValueError(
            f"Kiến trúc CPU '{cpu_arch}' không được hỗ trợ "
            "(cần aarch64/arm64, armv7l/armv8l hoặc x86_64/amd64)."
        )
    return f"{platform}_{arch}_{ram_bucket(ram_mb)}"


@dataclass(frozen=True)
class Device:
    device_id: str
    platform: str
    cpu_arch: str
    ram_mb: int
    runtime: str
    peer_port: int | None
    ip: str
    device_class: str
    registered_at: str
    capabilities: dict[str, Any] = field(default_factory=dict)
    display_name: str | None = None

    @property
    def name(self) -> str:
        """Tên hiện cho người dùng; máy không đặt tên (client Python) thì dùng device_id."""
        return self.display_name or self.device_id

    @property
    def runtime_family(self) -> str:
        """`onnxruntime-web` (trình duyệt, trang /app) hoặc `onnxruntime` (client Python)."""
        web = self.runtime.strip().lower().startswith(WEB_RUNTIME)
        return WEB_RUNTIME if web else NATIVE_RUNTIME

    @property
    def is_mobile(self) -> bool:
        return self.platform in MOBILE_PLATFORMS

    @property
    def threads(self) -> int:
        return int(self.capabilities.get("threads") or 1)

    @property
    def p2p_transport(self) -> str:
        """Cách chia sẻ chính: `http` (có peer_port), `webrtc` hoặc `none`. Client Python có thể
        dùng cả hai: HTTP cho máy cùng LAN, WebRTC cho máy khác mạng."""
        if self.peer_port is not None:
            return "http"
        return str(self.capabilities.get("p2p") or "none")

    @property
    def speaks_webrtc(self) -> bool:
        """Mở được DataChannel: trình duyệt, hoặc client Python có cài aiortc."""
        return self.capabilities.get("p2p") == "webrtc"

    @property
    def webrtc_origin(self) -> str | None:
        """`webrtc://<device_id>`: nguồn miếng qua DataChannel, server làm signaling. `None` nếu
        thiết bị không nói WebRTC hoặc chỉ nhận, không chia sẻ."""
        if not self.speaks_webrtc or not self.capabilities.get("share", True):
            return None
        return f"webrtc://{self.device_id}"

    @property
    def peer_origin(self) -> str | None:
        """`http://<ip>:<peer_port>` nếu thiết bị có thể phục vụ peer."""
        if self.peer_port is None or not self.ip:
            return None
        host = f"[{self.ip}]" if ":" in self.ip else self.ip
        return f"http://{host}:{self.peer_port}"


class DeviceStore:
    """Thiết bị đã đăng ký, giữ trong RAM của tiến trình server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._devices: dict[str, Device] = {}
        # device_id -> lần cuối gọi API (register/request/have/feedback), cho dashboard
        self._last_seen: dict[str, str] = {}

    def register(
        self,
        *,
        device_id: str,
        platform: str,
        cpu_arch: str,
        ram_mb: int,
        runtime: str,
        peer_port: int | None,
        ip: str,
        capabilities: dict[str, Any] | None = None,
        display_name: str | None = None,
    ) -> tuple[Device, bool]:
        """Đăng ký hoặc cập nhật thiết bị. Trả (thiết bị, có phải đăng ký lại không)."""
        device = Device(
            device_id=device_id,
            platform=platform,
            cpu_arch=cpu_arch,
            ram_mb=ram_mb,
            runtime=runtime,
            peer_port=peer_port,
            ip=ip,
            device_class=compute_device_class(platform, cpu_arch, ram_mb),
            registered_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            capabilities=dict(capabilities or {}),
            display_name=display_name,
        )
        with self._lock:
            existed = device_id in self._devices
            self._devices[device_id] = device
            self._last_seen[device_id] = device.registered_at
        return device, existed

    def get(self, device_id: str) -> Device | None:
        with self._lock:
            return self._devices.get(device_id)

    def touch(self, device_id: str) -> None:
        """Ghi nhận thiết bị đã đăng ký vừa liên lạc; bỏ qua device_id chưa đăng ký."""
        with self._lock:
            if device_id in self._devices:
                self._last_seen[device_id] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )

    def last_seen(self, device_id: str) -> str | None:
        with self._lock:
            return self._last_seen.get(device_id)

    def all(self) -> list[Device]:
        with self._lock:
            return list(self._devices.values())
