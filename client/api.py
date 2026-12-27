"""Gọi REST API của server và dựng các gói JSON theo docs/protocol.md.

Các hàm `build_*` là nơi duy nhất tạo payload client gửi lên, để test có thể
kiểm mọi gói theo docs/protocol.schema.json.
"""

from __future__ import annotations

import http.client
import json
import socket
import time
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import requests

PROTOCOL_VERSION = "1.0"
# Bài toán hiện tại của hệ thống (Registry chỉ còn model phát hiện vật thể)
TASK = "object_detection"


class ApiError(Exception):
    """Server trả error envelope, hoặc không kết nối được."""

    def __init__(self, status: int | None, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------- payload


def build_register(
    *,
    device_id: str,
    platform: str,
    cpu_arch: str,
    ram_mb: int,
    runtime: str,
    peer_port: int | None,
    webrtc: bool = False,
    share: bool = True,
) -> dict[str, Any]:
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "device_id": device_id,
        "platform": platform,
        "cpu_arch": cpu_arch,
        "ram_mb": int(ram_mb),
        "runtime": runtime,
        "peer_port": peer_port or None,
    }
    if webrtc:  # trường tuỳ chọn: máy này nhận (và gửi, nếu share) miếng qua WebRTC
        payload["capabilities"] = {"p2p": "webrtc", "share": share}
    return payload


def build_signal(
    from_device: str, to_device: str, kind: str, session: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Tin nhắn mở kết nối WebRTC, server chuyển tiếp cho `to_device`."""
    return {
        "from_device": from_device,
        "to_device": to_device,
        "type": kind,
        "session": session,
        "data": data,
    }


def build_model_request(
    *,
    device_id: str,
    bandwidth_kbps: float | None,
    deadline_s: float,
    free_storage_mb: float | None,
    preferred_variant: str | None,
    have_variants: Iterable[str],
    mode: str | None = None,
) -> dict[str, Any]:
    payload = {
        "device_id": device_id,
        "task": TASK,
        "bandwidth_kbps": round(bandwidth_kbps, 1) if bandwidth_kbps else None,
        "deadline_s": deadline_s,
        "free_storage_mb": free_storage_mb,
        "preferred_variant": preferred_variant,
        "have_variants": sorted(set(have_variants)),
    }
    if mode is not None:  # trường tuỳ chọn: server lọc model theo tốc độ suy luận của máy
        payload["mode"] = mode
    return payload


def build_have(
    *,
    device_id: str,
    request_id: str,
    variant_id: str,
    chunks: Iterable[int],
    complete: bool,
    bandwidth_kbps: float | None,
    bad_chunks: Sequence[tuple[int, str]],
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "request_id": request_id,
        "variant_id": variant_id,
        "chunks": sorted(set(int(i) for i in chunks)),
        "complete": bool(complete),
        "bandwidth_kbps": round(bandwidth_kbps, 1) if bandwidth_kbps else None,
        "bad_chunks": [{"index": int(i), "source_url": url} for i, url in bad_chunks],
    }


def build_feedback(
    *,
    device_id: str,
    request_id: str,
    variant_id: str,
    download_ms: float,
    chunks_from_peer: int,
    chunks_from_server: int,
    load_ms: float,
    latency_ms_median: float,
    runs: int,
    peak_ram_mb: float | None,
    top1_label: str | None,
    top1_confidence: float | None,
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "request_id": request_id,
        "variant_id": variant_id,
        "download_ms": round(max(0.0, download_ms), 1),
        "chunks_from_peer": int(chunks_from_peer),
        "chunks_from_server": int(chunks_from_server),
        "load_ms": round(max(0.0, load_ms), 1),
        "latency_ms_median": round(max(0.0, latency_ms_median), 2),
        "runs": int(runs),
        "peak_ram_mb": round(peak_ram_mb, 1) if peak_ram_mb is not None else None,
        "top1_label": top1_label,
        "top1_confidence": (
            round(min(1.0, max(0.0, top1_confidence)), 4) if top1_confidence is not None else None
        ),
    }


def build_manual_feedback(
    *,
    feedback_id: str,
    device_id: str,
    variant_id: str,
    rating: int,
    correct: bool,
    prediction: str | None,
    confidence: float | None,
    expected_label: str | None,
    comment: str | None,
    request_id: str | None,
    detected_at: str | None,
    created_at: str,
) -> dict[str, Any]:
    """Đánh giá người dùng nhập bằng `client.feedback_cli` (gửi cùng `/api/feedback`)."""

    def text(value: str | None) -> str | None:
        value = value.strip() if value is not None else None
        return value or None

    return {
        "feedback_id": feedback_id,
        "device_id": device_id,
        "variant_id": variant_id,
        "rating": int(rating),
        "correct": bool(correct),
        "prediction": text(prediction),
        "confidence": (
            round(min(1.0, max(0.0, confidence)), 4) if confidence is not None else None
        ),
        "expected_label": text(expected_label),
        "comment": text(comment),
        "request_id": text(request_id),
        "detected_at": text(detected_at),
        "created_at": created_at,
    }


# ---------------------------------------------------------------- HTTP


def new_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # mạng LAN/hotspot: không đi qua proxy của hệ thống
    return session


def normalize_server_url(url: str) -> str:
    """Bỏ "/" cuối và đổi `localhost` thành `127.0.0.1`.

    Trên Windows, `localhost` thử IPv6 (::1) trước; uvicorn `--host 0.0.0.0` chỉ
    nghe IPv4 nên mỗi kết nối mới bị trễ khoảng 2 giây.
    """
    parts = urlsplit(url.strip().rstrip("/"))
    if parts.hostname == "localhost":
        netloc = "127.0.0.1" + (f":{parts.port}" if parts.port else "")
        parts = parts._replace(netloc=netloc)
    return urlunsplit(parts)


class ApiClient:
    def __init__(
        self, server_url: str, timeout: float = 30.0, connect_timeout: float = 5.0
    ) -> None:
        self.server_url = normalize_server_url(server_url)
        # chờ mở kết nối ngắn: server tắt thì sớm chuyển sang offline
        self.timeout = (min(connect_timeout, timeout), timeout)
        self.session = new_session()

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = self.session.post(f"{self.server_url}{path}", json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ApiError(
                None, "CONNECTION", f"Không kết nối được {self.server_url}: {exc}"
            ) from exc
        return self._parse(resp)

    @staticmethod
    def _parse(resp: requests.Response) -> dict[str, Any]:
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code != 200:
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                err = body["error"]
                raise ApiError(resp.status_code, str(err.get("code")), str(err.get("message")))
            raise ApiError(resp.status_code, "HTTP", f"HTTP {resp.status_code}: {resp.text[:200]}")
        if not isinstance(body, dict):
            raise ApiError(resp.status_code, "HTTP", "Server trả nội dung không phải JSON object")
        return body

    def register(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/register", payload)

    def request_model(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/request", payload)

    def have(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/have", payload)

    def feedback(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/feedback", payload)

    def signal(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/signal", payload)

    def ice_servers(self, device_id: str) -> list[dict[str, Any]]:
        """STUN/TURN để mở kết nối WebRTC, đúng dạng `iceServers` của WebRTC."""
        url = f"{self.server_url}/api/ice/{quote(device_id, safe='')}"
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ApiError(
                None, "CONNECTION", f"Không kết nối được {self.server_url}: {exc}"
            ) from exc
        return self._parse(resp).get("ice_servers") or []

    def heartbeat(self, device_id: str, timeout_s: float = 2.0) -> bool:
        """Báo server máy này còn chạy (dashboard tính là đang hoạt động). Không ném lỗi."""
        url = f"{self.server_url}/admin-api/devices/{quote(device_id, safe='')}/heartbeat"
        try:
            return self.session.post(url, timeout=timeout_s).status_code == 200
        except requests.RequestException:
            return False

    def submit_feedback(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Gửi đánh giá thủ công (`build_manual_feedback`), cùng endpoint `/api/feedback`."""
        return self._post("/api/feedback", payload)

    def probe(self, size_kb: int = 256) -> tuple[int, float]:
        """Tải /api/probe, trả (số byte, số giây). Băng thông = bytes × 8 / 1000 / giây."""
        url = f"{self.server_url}/api/probe?size_kb={size_kb}"
        start = time.perf_counter()
        try:
            with self.session.get(url, stream=True, timeout=self.timeout) as resp:
                if resp.status_code != 200:
                    self._parse(resp)
                total = sum(len(block) for block in resp.iter_content(64 * 1024))
        except requests.RequestException as exc:
            raise ApiError(None, "CONNECTION", f"Không đo được băng thông: {exc}") from exc
        return total, time.perf_counter() - start


class SignalPoller:
    """Long-poll `/api/signal/<device_id>`, dừng được ngay từ luồng khác.

    `requests` không huỷ được một request đang chờ. Nếu không huỷ, long-poll cũ còn sống tới 20 giây
    sau khi dừng và lấy mất tin nhắn của lượt chạy mới cùng `device_id`.
    """

    def __init__(self, server_url: str, device_id: str, wait_s: float = 20.0) -> None:
        parts = urlsplit(normalize_server_url(server_url))
        secure = parts.scheme == "https"
        self._connection_cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        self._host, self._port = parts.hostname or "", parts.port
        self._path = f"{parts.path}/api/signal/{quote(device_id, safe='')}?wait={wait_s:g}"
        self._timeout = wait_s + 15
        self._conn: http.client.HTTPConnection | None = None
        self._aborted = False

    def wait(self) -> list[dict[str, Any]]:
        """Tin nhắn đang chờ; rỗng nếu hết giờ. Ném OSError khi mất kết nối hoặc server báo lỗi."""
        conn = self._conn = self._connection_cls(self._host, self._port, timeout=self._timeout)
        try:
            conn.connect()
            if self._aborted:
                return []
            conn.request("GET", self._path)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise OSError(f"signaling HTTP {resp.status}")
            return json.loads(body)["messages"]
        except http.client.HTTPException as exc:
            raise OSError(f"signaling: {exc}") from exc
        finally:
            conn.close()

    def abort(self) -> None:
        self._aborted = True
        sock = self._conn.sock if self._conn is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # đã đóng
