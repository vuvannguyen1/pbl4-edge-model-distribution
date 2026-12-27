"""P2P qua WebRTC cho client Python: trao miếng với máy khác mạng (và với trình duyệt).

Cổng HTTP của `client/peer.py` chỉ máy cùng LAN gọi được; hai máy sau hai router khác nhau thì
không. WebRTC "đục lỗ" NAT nhờ STUN (hoặc đi qua TURN), server chỉ chuyển tiếp tin nhắn mở kết nối.
Giao thức trên DataChannel giống hệt trang `/app` (`server/webclient/js/p2p.js`, docs/protocol.md
mục 10.3), nên client Python và trình duyệt gửi miếng cho nhau được.

Cần thư viện tuỳ chọn `aiortc` (`pip install aiortc`). Thiếu thì client chạy như cũ: P2P bằng HTTP
trong LAN, không có thì tải từ server.

aiortc chạy trên asyncio còn client thì không, nên `WebRtcPeer` giữ một event loop trong luồng nền:
- luồng `webrtc-poll`: long-poll `/api/signal/<id>`, chuyển tin nhắn vào loop;
- luồng `webrtc-loop`: mọi đối tượng aiortc chỉ được dùng ở đây;
- luồng tải miếng gọi `fetch()`, hàm này chờ kết quả từ loop.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from client.api import ApiClient, ApiError, SignalPoller, build_signal

PIECE_BYTES = 64 * 1024
BUFFER_HIGH = 1024 * 1024
ANSWER_TIMEOUT_S = 15.0  # máy kia phải thu thập ICE candidate rồi mới trả lời
OPEN_TIMEOUT_S = 15.0
IDLE_TIMEOUT_S = 20.0  # đang chờ miếng mà không nhận được byte nào: coi như đứt
RETRY_S = 2.0
CHANNEL_LABEL = "chunks"

Printer = Callable[[str], None]
# (variant_id, index) -> byte của miếng, None nếu máy này không chia sẻ miếng đó
ChunkReader = Callable[[str, int], bytes | None]


class WebRtcError(OSError):
    """Không nối được tới peer, hoặc kết nối đứt giữa chừng."""


def webrtc_available() -> bool:
    return importlib.util.find_spec("aiortc") is not None


def parse_candidate(data: dict[str, Any] | None) -> Any:
    """ICE candidate dạng JSON của trình duyệt -> aiortc; `None` là hết candidate."""
    from aiortc.sdp import candidate_from_sdp

    raw = (data or {}).get("candidate")
    if not raw or not raw.get("candidate"):
        return None
    candidate = candidate_from_sdp(raw["candidate"].removeprefix("candidate:"))
    candidate.sdpMid = raw.get("sdpMid")
    candidate.sdpMLineIndex = raw.get("sdpMLineIndex")
    return candidate


class _Session:
    """Một RTCPeerConnection và các candidate đến trước khi nó sẵn sàng nhận."""

    def __init__(self, peer: str) -> None:
        self.peer = peer
        self.pc: Any = None
        self.ready = False
        self.early: list[dict[str, Any] | None] = []
        self.tasks: set[asyncio.Task[None]] = set()

    async def add_candidate(self, data: dict[str, Any] | None) -> None:
        if self.ready:
            await self.pc.addIceCandidate(parse_candidate(data))
        else:
            self.early.append(data)

    async def set_remote(self, sdp: dict[str, str]) -> None:
        from aiortc import RTCSessionDescription

        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp["sdp"], type=sdp["type"]))
        self.ready = True
        early, self.early = self.early, []
        for data in early:
            await self.pc.addIceCandidate(parse_candidate(data))

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.pc is not None:
            await self.pc.close()


class _Link:
    """Kênh đã mở tới một máy có model: xin nhiều miếng cùng lúc, nhận lần lượt."""

    def __init__(self, session_id: str, session: _Session, channel: Any) -> None:
        self.session_id = session_id
        self.session = session
        self.channel = channel
        self.error: WebRtcError | None = None
        self._next_req = 1
        self._waiting: dict[int, asyncio.Future[bytes]] = {}
        self._current: tuple[int, int, bytearray] | None = None  # (req, size, dữ liệu)
        self._last_data = time.monotonic()
        channel.on("message", self._on_message)
        channel.on("close", lambda: self.fail(f"{session.peer} đã ngắt kết nối"))

    def _on_message(self, message: str | bytes) -> None:
        self._last_data = time.monotonic()
        if isinstance(message, str):
            msg = json.loads(message)
            waiter = self._waiting.get(msg.get("req"))
            if waiter is None or waiter.done():
                return
            if msg.get("op") == "error":
                waiter.set_exception(WebRtcError(str(msg.get("message"))))
            elif msg.get("op") == "chunk":
                self._current = (msg["req"], int(msg["size"]), bytearray())
            return
        if self._current is None:
            return
        req, size, data = self._current
        data += message
        if len(data) >= size:
            self._current = None
            waiter = self._waiting.get(req)
            if waiter is not None and not waiter.done():
                waiter.set_result(bytes(data))

    async def get(self, variant_id: str, item: dict[str, Any]) -> bytes:
        if self.error is not None:
            raise self.error
        req, self._next_req = self._next_req, self._next_req + 1
        waiter: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        if not self._waiting:
            self._last_data = time.monotonic()
        self._waiting[req] = waiter
        request = {
            "op": "get",
            "req": req,
            "variant": variant_id,
            "index": item["index"],
            "offset": item["offset"],
            "size": item["size_bytes"],
        }
        try:
            self.channel.send(json.dumps(request))
            while True:
                # Máy gửi trả từng miếng một, nên miếng xếp sau chờ lâu là bình thường trên mạng
                # chậm. Chỉ coi là đứt khi cả kênh không còn byte nào chạy.
                done, _ = await asyncio.wait({waiter}, timeout=1.0)
                if done:
                    return waiter.result()
                if time.monotonic() - self._last_data > IDLE_TIMEOUT_S:
                    self.fail(f"{self.session.peer} không gửi dữ liệu trong {IDLE_TIMEOUT_S:g} s")
        finally:
            self._waiting.pop(req, None)

    def fail(self, message: str) -> None:
        """Hỏng một lần là bỏ hẳn kênh: các miếng sau chuyển ngay sang server, không chờ tiếp."""
        if self.error is None:
            self.error = WebRtcError(message)
        for waiter in self._waiting.values():
            if not waiter.done():
                waiter.set_exception(self.error)


class WebRtcPeer:
    def __init__(
        self,
        server_url: str,
        device_id: str,
        read_chunk: ChunkReader,
        on_served: Callable[[], None] = lambda: None,
        log: Printer = print,
    ) -> None:
        self.api = ApiClient(server_url)
        self.device_id = device_id
        self.read_chunk = read_chunk
        self.on_served = on_served
        self.log = log
        self._poller = SignalPoller(server_url, device_id)
        self._loop = asyncio.new_event_loop()
        self._threads: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._sessions: dict[str, _Session] = {}
        self._answers: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._links: dict[str, asyncio.Task[_Link]] = {}

    # ------------------------------------------------------------ vòng đời

    def start(self) -> None:
        if self._threads:
            return
        for name, target in (("webrtc-loop", self._run_loop), ("webrtc-poll", self._poll_forever)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()

    @property
    def running(self) -> bool:
        return bool(self._threads) and not self._stopping.is_set()

    def stop(self) -> None:
        if not self.running:
            return
        self._stopping.set()
        try:  # như trang /app khi đóng: server ngừng giao máy này làm peer ngay
            self.api.signal(build_signal(self.device_id, self.device_id, "bye", "offline"))
        except ApiError:
            pass
        self._poller.abort()
        closing = asyncio.run_coroutine_threadsafe(self._close_all(), self._loop)
        try:
            closing.result(timeout=5)
        except Exception:  # đóng kết nối hỏng thì cũng sắp dừng loop
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        for thread in self._threads:
            thread.join(timeout=5)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()
        self._loop.close()

    async def _close_all(self) -> None:
        sessions, self._sessions = list(self._sessions.values()), {}
        self._links.clear()
        await asyncio.gather(*(s.close() for s in sessions), return_exceptions=True)

    # ------------------------------------------------------------ signaling

    def _poll_forever(self) -> None:
        while not self._stopping.is_set():
            try:
                messages = self._poller.wait()
            except (OSError, ValueError, KeyError):
                # server tắt, mất mạng, hoặc server vừa khởi động lại nên chưa biết máy này
                self._stopping.wait(RETRY_S)
                continue
            for msg in messages:
                if not self._stopping.is_set():
                    asyncio.run_coroutine_threadsafe(self._handle(msg), self._loop)

    async def _send(self, to_device: str, kind: str, session: str, data: Any = None) -> bool:
        payload = build_signal(self.device_id, to_device, kind, session, data)
        return bool((await asyncio.to_thread(self.api.signal, payload)).get("delivered"))

    async def _handle(self, msg: dict[str, Any]) -> None:
        kind, session_id, data = msg["type"], msg["session"], msg.get("data")
        session = self._sessions.get(session_id)
        try:
            if kind == "offer" and session is None:
                await self._answer(msg["from_device"], session_id, data)
            elif session is None or session.peer != msg["from_device"]:
                return  # phiên đã đóng, hoặc máy thứ ba chen vào phiên của người khác
            elif kind == "answer":
                waiter = self._answers.get(session_id)
                if waiter is not None and not waiter.done():
                    waiter.set_result(data)
            elif kind == "candidate":
                await session.add_candidate(data)
            elif kind == "bye":
                await self._drop(session_id)
        except Exception as exc:  # tin nhắn hỏng của một máy không được làm chết luồng nền
            self.log(f"  [webrtc] bỏ qua {kind} từ {msg['from_device']}: {exc}")
            if kind == "offer":
                await self._drop(session_id)

    async def _connection(self, session_id: str, peer: str) -> _Session:
        from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

        session = self._sessions[session_id] = _Session(peer)  # trước await: giữ candidate đến sớm
        try:
            servers = await asyncio.to_thread(self.api.ice_servers, self.device_id)
        except ApiError:
            servers = []  # server bản cũ: vẫn nối được trong LAN
        config = RTCConfiguration(iceServers=[RTCIceServer(**s) for s in servers])
        session.pc = pc = RTCPeerConnection(config)

        @pc.on("connectionstatechange")
        async def changed() -> None:
            if pc.connectionState in ("failed", "closed"):
                await self._drop(session_id)

        return session

    async def _drop(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is not None:
            await session.close()

    # ------------------------------------------------------------ máy gửi (đã có model)

    async def _answer(self, peer: str, session_id: str, data: dict[str, Any]) -> None:
        session = await self._connection(session_id, peer)
        name = data.get("name") or peer

        @session.pc.on("datachannel")
        def opened(channel: Any) -> None:
            queue: asyncio.Queue[str | bytes] = asyncio.Queue()
            channel.on("message", queue.put_nowait)
            session.tasks.add(asyncio.ensure_future(self._serve(channel, queue, name)))

        await session.set_remote(data["sdp"])
        await session.pc.setLocalDescription(await session.pc.createAnswer())
        await self._send(peer, "answer", session_id, {"sdp": _sdp_json(session.pc)})
        await self._send(peer, "candidate", session_id, {"candidate": None})

    async def _serve(self, channel: Any, queue: asyncio.Queue[str | bytes], name: str) -> None:
        drained = asyncio.Event()
        channel.bufferedAmountLowThreshold = BUFFER_HIGH // 4
        channel.on("bufferedamountlow", drained.set)
        try:
            while True:
                req = json.loads(await queue.get())
                if req.get("op") == "get":
                    await self._send_chunk(channel, drained, req, name)
        except Exception as exc:  # kênh đóng giữa chừng, hoặc yêu cầu sai dạng
            self.log(f"  [webrtc] ngừng gửi cho {name}: {type(exc).__name__}: {exc}")

    async def _send_chunk(
        self, channel: Any, drained: asyncio.Event, req: dict[str, Any], name: str
    ) -> None:
        variant, index = str(req["variant"]), int(req["index"])
        data = await asyncio.to_thread(self.read_chunk, variant, index)
        if data is None or len(data) != req["size"]:
            error = {"op": "error", "req": req["req"], "message": "Máy này không có miếng đó"}
            channel.send(json.dumps(error))
            return
        channel.send(json.dumps({"op": "chunk", "req": req["req"], "size": len(data)}))
        for pos in range(0, len(data), PIECE_BYTES):
            if channel.bufferedAmount > BUFFER_HIGH:
                drained.clear()
                await drained.wait()
            channel.send(data[pos : pos + PIECE_BYTES])
        self.on_served()
        self.log(f"  [webrtc] gửi miếng {index} của {variant} ({len(data):,} byte) cho {name}")

    # ------------------------------------------------------------ máy nhận (đang tải model)

    async def _connect(self, peer: str) -> _Link:
        session_id = secrets.token_hex(8)
        answer = self._answers[session_id] = self._loop.create_future()
        opened = asyncio.Event()
        try:
            session = await self._connection(session_id, peer)
            channel = session.pc.createDataChannel(CHANNEL_LABEL)
            channel.on("open", opened.set)
            await session.pc.setLocalDescription(await session.pc.createOffer())
            offer = {"sdp": _sdp_json(session.pc), "name": self.device_id}
            if not await self._send(peer, "offer", session_id, offer):
                raise WebRtcError(f"{peer} không còn online")
            # SDP của aiortc đã chứa đủ candidate: báo hết để bên kia sớm biết khi không nối được
            await self._send(peer, "candidate", session_id, {"candidate": None})
            reply = await _within(answer, ANSWER_TIMEOUT_S, f"{peer} không trả lời")
            await session.set_remote(reply["sdp"])
            await _within(
                opened.wait(),
                OPEN_TIMEOUT_S,
                f"không mở được đường trực tiếp tới {peer} (NAT chặn và server chưa có TURN?)",
            )
        except BaseException:
            await self._drop(session_id)
            raise
        finally:
            self._answers.pop(session_id, None)
        self.log(f"  [webrtc] đã nối tới {peer}")
        return _Link(session_id, session, channel)

    async def _fetch(self, peer: str, variant_id: str, item: dict[str, Any]) -> bytes:
        # Mỗi peer nối một lần; không nối được thì các miếng sau nhận ngay lỗi đó, không chờ lại
        task = self._links.get(peer)
        if task is None:
            task = self._links[peer] = asyncio.ensure_future(self._connect(peer))
        link = await asyncio.shield(task)
        return await link.get(variant_id, item)

    def fetch(self, url: str, item: dict[str, Any]) -> bytes:
        """Tải miếng `webrtc://<device_id>/chunks/<variant_id>/<index>`. Gọi từ luồng bất kỳ."""
        peer, _, variant_id, _ = url.removeprefix("webrtc://").split("/")
        if not self.running:
            raise WebRtcError("WebRTC chưa bật")
        future = asyncio.run_coroutine_threadsafe(self._fetch(peer, variant_id, item), self._loop)
        try:
            return future.result()
        except WebRtcError:
            raise
        except Exception as exc:  # lỗi của aiortc/signaling: để downloader lấy lại từ server
            raise WebRtcError(f"{type(exc).__name__}: {exc}") from exc

    def close_links(self) -> None:
        """Tải xong: trả kết nối cho máy gửi. Lượt tải sau nối lại từ đầu."""
        if self.running:
            asyncio.run_coroutine_threadsafe(self._close_links(), self._loop)

    async def _close_links(self) -> None:
        links, self._links = self._links, {}
        for peer, task in links.items():
            try:
                link = await task
                await self._send(peer, "bye", link.session_id)
                await self._drop(link.session_id)
            except (OSError, ApiError):
                pass  # chưa từng nối được, hoặc mất server: máy kia tự đóng khi kênh đứt


def _sdp_json(pc: Any) -> dict[str, str]:
    return {"type": pc.localDescription.type, "sdp": pc.localDescription.sdp}


async def _within(awaitable: Any, timeout_s: float, message: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, timeout_s)
    except asyncio.TimeoutError:  # noqa: UP041 - Python 3.10: khác TimeoutError có sẵn
        raise WebRtcError(message) from None
