"""P2P giữa hai máy khác mạng: ghép peer theo mạng, STUN/TURN, chặn dashboard từ Internet, tunnel,
và client Python trao miếng qua WebRTC thật (cần aiortc, thiếu thì bỏ qua các test đó)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import sys
import threading
import time
from pathlib import Path

import pytest
import requests
from conftest import make_test_image, real_registry_variants, requires_models
from fastapi.testclient import TestClient
from test_p2p import make_agent
from test_webclient import ask, go_online, register_browser
from validate_examples import schema_errors

from client.agent_cli import parse_args
from client.api import build_register
from client.webrtc import webrtc_available
from server import tunnel as internet_tunnel
from server.config import Settings
from server.ice import TURN_TTL_S, ice_servers, turn_problem
from server.netinfo import directly_reachable, forget_forwarded, real_ip, remember_forwarded
from server.serve import banner, tls_forwarder
from server.tunnel import open_tunnel, wait_dns

requires_aiortc = pytest.mark.skipif(not webrtc_available(), reason="pip install aiortc")

HOME_A = "113.160.1.10"  # IP công khai của hai router khác nhau
HOME_B = "27.72.5.20"


def from_ip(client: TestClient, ip: str) -> TestClient:
    """Cùng app, nhưng server thấy request đến từ `ip`."""
    return TestClient(client.app, client=(ip, 50000))


def register_python(client: TestClient, device_id: str, peer_port: int | None, **kw) -> None:
    body = build_register(
        device_id=device_id,
        platform="windows",
        cpu_arch="x86_64",
        ram_mb=16384,
        runtime="onnxruntime 1.31.0",
        peer_port=peer_port,
        **kw,
    )
    assert schema_errors("RegisterRequest", body) == []
    resp = client.post("/api/register", json=body)
    assert resp.status_code == 200, resp.text


def hold_nano(client: TestClient, device_id: str) -> None:
    """Thiết bị khai báo đã có đủ yolox_nano."""
    sha = next(v["sha256"] for v in real_registry_variants() if v["variant_id"] == "yolox_nano")
    body = {"device_id": device_id, "variants": [{"variant_id": "yolox_nano", "sha256": sha}]}
    assert client.post("/api/announce", json=body).json()["accepted"] == ["yolox_nano"]


def ask_python(client: TestClient, device_id: str) -> dict:
    """Băng thông 600 kbps: chỉ yolox_nano tải kịp hạn."""
    return ask(client, device_id, mode=None, target_fps=None, bandwidth_kbps=600)


def origins(resp: dict) -> set[str]:
    return {p["url"].split("/chunks/")[0] for p in resp["plan"] if p["source"] == "peer"}


# ---------------------------------------------------------------- ghép peer theo mạng


@pytest.mark.parametrize(
    ("requester", "peer", "expected"),
    [
        ("192.168.1.5", "192.168.1.6", True),
        ("100.100.1.2", "100.64.0.9", True),  # Tailscale/VPN
        ("127.0.0.1", "127.0.0.1", True),
        ("127.0.0.1", "192.168.1.6", True),
        ("192.168.1.5", "127.0.0.1", False),  # 127.0.0.1 của máy server, không phải của mình
        (HOME_A, HOME_B, False),
        (HOME_A, HOME_A, False),  # cùng sau một router: IP này là của router
        ("192.168.1.5", HOME_B, False),
        ("testclient", "testclient", True),
    ],
)
def test_directly_reachable(requester: str, peer: str, expected: bool) -> None:
    assert directly_reachable(requester, peer) is expected


def test_http_peer_is_not_offered_across_networks(client: TestClient) -> None:
    home_a, home_b = from_ip(client, HOME_A), from_ip(client, HOME_B)
    register_python(home_a, "pyA", 9000)
    hold_nano(home_a, "pyA")
    register_python(home_b, "pyB", 9000)
    assert origins(ask_python(home_b, "pyB")) == set()


def test_python_clients_use_webrtc_across_networks_and_http_in_lan(client: TestClient) -> None:
    lan = from_ip(client, "192.168.1.6")
    register_python(lan, "pyA", 9000, webrtc=True)
    hold_nano(lan, "pyA")
    thread = go_online(client, "pyA")
    outside = from_ip(client, HOME_B)
    register_python(outside, "pyB", None, webrtc=True, share=False)
    assert origins(ask_python(outside, "pyB")) == {"webrtc://pyA"}
    same_lan = from_ip(client, "192.168.1.7")
    register_python(same_lan, "pyC", None, webrtc=True, share=False)
    assert origins(ask_python(same_lan, "pyC")) == {"http://192.168.1.6:9000"}
    thread.join()


def test_browser_and_python_with_webrtc_share_with_each_other(client: TestClient) -> None:
    register_browser(client, "phoneA")
    hold_nano(client, "phoneA")
    register_python(client, "pyA", None, webrtc=True)
    thread = go_online(client, "phoneA")
    assert origins(ask_python(client, "pyA")) == {"webrtc://phoneA"}
    thread.join()

    hold_nano(client, "pyA")
    register_browser(client, "phoneB", p2p="webrtc")
    client.post(  # phoneA đóng trang, chỉ còn pyA
        "/api/signal",
        json={"from_device": "phoneA", "to_device": "phoneA", "type": "bye", "session": "x"},
    )
    thread = go_online(client, "pyA")
    assert origins(ask(client, "phoneB", preferred_variant="yolox_nano")) == {"webrtc://pyA"}
    thread.join()


def test_receive_only_device_is_never_a_peer(client: TestClient) -> None:
    register_python(client, "pyA", None, webrtc=True, share=False)
    hold_nano(client, "pyA")
    register_browser(client, "phoneB")
    thread = go_online(client, "pyA")
    assert origins(ask(client, "phoneB", preferred_variant="yolox_nano")) == set()
    thread.join()


def test_register_payload_is_unchanged_without_webrtc() -> None:
    body = build_register(
        device_id="pyA", platform="linux", cpu_arch="x86_64", ram_mb=1, runtime="x", peer_port=9000
    )
    assert "capabilities" not in body


# ---------------------------------------------------------------- STUN/TURN


def test_settings_read_ice_and_public_url() -> None:
    defaults = Settings.from_env({})
    assert defaults.stun_urls and defaults.turn_urls == () and defaults.public_url == ""
    assert Settings.from_env({"PBL4_STUN_URLS": ""}).stun_urls == ()
    custom = Settings.from_env(
        {
            "PBL4_TURN_URLS": "turn:t.example:3478, turns:t.example:5349",
            "PBL4_PUBLIC_URL": "https://pbl4.example/",
        }
    )
    assert custom.turn_urls == ("turn:t.example:3478", "turns:t.example:5349")
    assert custom.public_url == "https://pbl4.example"
    with pytest.raises(ValueError, match="PBL4_TURN_URLS"):
        Settings.from_env({"PBL4_TURN_URLS": "http://t.example"})
    with pytest.raises(ValueError, match="PBL4_PUBLIC_URL"):
        Settings.from_env({"PBL4_PUBLIC_URL": "pbl4.example"})


def test_turn_secret_gives_temporary_account_per_device() -> None:
    env = {"PBL4_TURN_URLS": "turn:t.example:3478", "PBL4_TURN_SECRET": "s3cret"}
    server = ice_servers(Settings.from_env({**env, "PBL4_STUN_URLS": ""}), "phoneA", now=1000)[0]
    assert server["username"] == f"{1000 + TURN_TTL_S}:phoneA"
    expected = hmac.new(b"s3cret", server["username"].encode(), hashlib.sha1).digest()
    assert base64.b64decode(server["credential"]) == expected


def test_turn_without_account_is_skipped() -> None:
    """Trình duyệt từ chối TURN không có tài khoản: thà chỉ dùng STUN còn hơn hỏng hết P2P."""
    env = {"PBL4_TURN_URLS": "turn:t.example:3478", "PBL4_STUN_URLS": "stun:s.example:3478"}
    for extra in ({}, {"PBL4_TURN_USERNAME": "u"}, {"PBL4_TURN_CREDENTIAL": "p"}):
        settings = Settings.from_env({**env, **extra})
        assert turn_problem(settings) is not None
        assert ice_servers(settings, "phoneA") == [{"urls": ["stun:s.example:3478"]}]
    full = Settings.from_env({**env, "PBL4_TURN_USERNAME": "u", "PBL4_TURN_CREDENTIAL": "p"})
    assert turn_problem(full) is None and len(ice_servers(full, "phoneA")) == 2


def test_ice_endpoint_only_for_registered_devices(app_factory) -> None:
    settings = {
        "stun_urls": ("stun:s.example:3478",),
        "turn_urls": ("turn:t.example:3478",),
        "turn_username": "u",
        "turn_credential": "p",
    }
    with TestClient(app_factory(**settings)) as client:
        assert client.get("/api/ice/ghost").status_code == 404
        register_browser(client, "phoneA")
        body = client.get("/api/ice/phoneA").json()
    assert schema_errors("IceResponse", body) == []
    assert body["ice_servers"] == [
        {"urls": ["stun:s.example:3478"]},  # không có username null: trình duyệt sẽ từ chối
        {"urls": ["turn:t.example:3478"], "username": "u", "credential": "p"},
    ]


# ---------------------------------------------------------------- server mở ra Internet

THROUGH_TUNNEL = {"X-Forwarded-For": "113.160.1.10"}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/ui/"),
        ("GET", "/admin-api/summary"),
        ("GET", "/admin-api/logs"),
        ("POST", "/admin-api/models/upload"),
        ("POST", "/admin-api/variants/yolox_nano/status"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
    ],
)
def test_dashboard_is_blocked_from_internet(client: TestClient, method: str, path: str) -> None:
    resp = client.request(method, path, headers=THROUGH_TUNNEL)
    assert resp.status_code == 403
    assert schema_errors("Error", resp.json()) == []
    assert from_ip(client, HOME_A).request(method, path).status_code == 403
    # trong LAN vẫn như cũ (400 khi thiếu nội dung), kể cả khi mở bằng IP nội bộ
    assert from_ip(client, "192.168.1.5").request(method, path).status_code != 403


def test_client_page_works_from_internet(client: TestClient) -> None:
    for path in ("/app/", "/app/js/p2p.js", "/ui/shared/js/ui.js", "/admin-api/variants"):
        assert client.get(path, headers=THROUGH_TUNNEL).status_code == 200, path
    root = client.get("/", headers=THROUGH_TUNNEL, follow_redirects=False)
    assert root.headers["location"] == "/app/"
    assert client.get("/", follow_redirects=False).headers["location"] == "/ui/"
    register_python(client, "pyA", None)
    beat = client.post("/admin-api/devices/pyA/heartbeat", headers=THROUGH_TUNNEL)
    assert beat.status_code == 200


def test_public_host_is_external_even_without_proxy_headers(app_factory) -> None:
    with TestClient(app_factory(public_url="https://pbl4.example")) as client:
        assert client.get("/ui/", headers={"Host": "pbl4.example"}).status_code == 403
        assert client.get("/ui/", headers={"Host": "192.168.1.2:8000"}).status_code == 200
        assert client.get("/admin-api/links").json()["public_url"] == "https://pbl4.example/app/"


def test_plan_urls_follow_https_public_link(app_factory) -> None:
    """Qua tunnel, server thấy https://: URL miếng là https:// và vẫn đúng schema."""
    with TestClient(app_factory(), base_url="https://abc.trycloudflare.com") as client:
        register_python(client, "pyA", None)
        plan = ask_python(client, "pyA")["plan"]  # ask() kiểm ModelResponse theo schema
    assert all(p["url"].startswith("https://abc.trycloudflare.com/api/chunks/") for p in plan)


def test_https_port_forwards_real_client_ip() -> None:
    remember_forwarded(40001, HOME_A)
    try:
        assert real_ip(("127.0.0.1", 40001)) == HOME_A
        assert real_ip(("127.0.0.1", 40002)) == "127.0.0.1"
        assert real_ip(("192.168.1.5", 40001)) == "192.168.1.5"
    finally:
        forget_forwarded(40001)
    assert real_ip(("127.0.0.1", 40001)) == "127.0.0.1"


def test_tls_forwarder_remembers_ip_only_while_connected() -> None:
    from server import netinfo

    seen: list[dict[int, str]] = []

    async def scenario() -> None:
        async def upstream(reader, writer) -> None:
            await reader.read(1)
            seen.append(dict(netinfo._forwarded))
            writer.close()

        target = await asyncio.start_server(upstream, "127.0.0.1", 0)
        port = target.sockets[0].getsockname()[1]
        front = await asyncio.start_server(tls_forwarder("127.0.0.1", port), "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*front.sockets[0].getsockname()[:2])
        writer.write(b"x")
        await reader.read()
        writer.close()
        for _ in range(50):
            if not netinfo._forwarded:
                break
            await asyncio.sleep(0.02)
        front.close()
        target.close()

    asyncio.run(scenario())
    assert list(seen[0].values()) == ["127.0.0.1"]
    assert netinfo._forwarded == {}


def test_banner_shows_internet_link() -> None:
    text = banner("10.0.0.5", 8000, 8443, "https://abc.trycloudflare.com")
    assert "https://abc.trycloudflare.com/app/" in text
    assert "Internet" not in banner("10.0.0.5", 8000, 8443)


# ---------------------------------------------------------------- tunnel (cloudflared giả)


def fake_cloudflared(script: str) -> list[str]:
    return [sys.executable, "-c", f"import sys, time\n{script}"]


def test_tunnel_reads_url_and_stops_process() -> None:
    script = (
        "print('INF Requesting new quick Tunnel', file=sys.stderr, flush=True)\n"
        "print('INF |  https://red-fox-1.trycloudflare.com  |', file=sys.stderr, flush=True)\n"
        "time.sleep(60)"
    )
    tunnel = open_tunnel(8000, fake_cloudflared(script), timeout_s=20)
    assert tunnel.url == "https://red-fox-1.trycloudflare.com"
    assert tunnel.process.poll() is None
    tunnel.stop()
    assert tunnel.process.poll() is not None


def test_tunnel_reports_why_it_failed() -> None:
    script = "print('ERR https://api.trycloudflare.com/tunnel: no network', file=sys.stderr)"
    with pytest.raises(RuntimeError, match="no network"):
        open_tunnel(8000, fake_cloudflared(script), timeout_s=20)
    with pytest.raises(RuntimeError, match="không trả link"):
        open_tunnel(8000, fake_cloudflared("time.sleep(60)"), timeout_s=0.5)


class FakeTunnel:
    """Tunnel có tiến trình cloudflared sống `alive` lượt hỏi."""

    def __init__(self, alive: int = 1000) -> None:
        self.url = "https://abc.trycloudflare.com"
        self.ready = False
        self.process = self
        self.alive = alive

    def poll(self) -> int | None:
        self.alive -= 1
        return None if self.alive >= 0 else 1


def test_wait_dns_keeps_the_same_link_until_it_resolves() -> None:
    """DNS lên chậm và lúc có lúc không: chờ tiếp, chỉ xong khi có hai lần liền nhau."""
    tunnel = FakeTunnel()
    answers = iter([False, None, True, False, True, True])
    assert wait_dns(tunnel, print, lambda _: next(answers), every_s=0) is True
    assert tunnel.ready and next(answers, "hết") == "hết"


def test_wait_dns_stops_when_cloudflared_dies() -> None:
    tunnel = FakeTunnel(alive=3)
    assert wait_dns(tunnel, print, lambda _: False, every_s=0) is False
    assert not tunnel.ready


def test_dashboard_knows_when_internet_link_works(app_factory, monkeypatch) -> None:
    tunnel = FakeTunnel()
    with TestClient(app_factory(public_url=tunnel.url)) as client:
        assert client.get("/admin-api/links").json()["public_ready"] is True  # --public-url
        monkeypatch.setattr(internet_tunnel, "current", tunnel)
        assert client.get("/admin-api/links").json()["public_ready"] is False
        tunnel.ready = True
        assert client.get("/admin-api/links").json()["public_ready"] is True


# ---------------------------------------------------------------- client Python qua WebRTC thật


def test_cli_can_turn_webrtc_off() -> None:
    assert parse_args(["--device-id", "a"]).webrtc is True
    assert parse_args(["--device-id", "a", "--no-webrtc"]).webrtc is False


@pytest.fixture
def different_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mọi máy test đều là 127.0.0.1: buộc server coi như không gọi thẳng được nhau."""
    monkeypatch.setattr("server.peers.directly_reachable", lambda a, b: False)


@requires_aiortc
@requires_models
def test_python_client_downloads_from_peer_over_webrtc(
    tmp_path: Path, live_server, different_networks
) -> None:
    server = live_server()
    image = make_test_image(tmp_path / "anh.jpg")
    agent_a = make_agent(server.url, "laptopA", tmp_path, image)
    agent_b = make_agent(server.url, "laptopB", tmp_path, image, peer_port=0)
    try:
        assert agent_a.run().download.chunks_from_peer == 0
        result = agent_b.run()
        count = result.variant["chunk_count"]
        assert result.download.chunks_from_peer == count
        assert result.download.chunks_from_server == 0
        assert agent_a.peer_service.served == count
        assert agent_b.webrtc is None, "chỉ nhận: tải xong thì ngừng signaling"
        assert server.app.state.service.signals.is_online("laptopA")
    finally:
        agent_a.close()
        agent_b.close()
    assert not server.app.state.service.signals.is_online("laptopA"), "thoát là hết làm peer"


@requires_aiortc
@requires_models
def test_webrtc_peer_without_model_falls_back_to_server(
    tmp_path: Path, live_server, different_networks
) -> None:
    server = live_server()
    image = make_test_image(tmp_path / "anh.jpg")
    agent_a = make_agent(server.url, "laptopA", tmp_path, image)
    agent_b = make_agent(server.url, "laptopB", tmp_path, image, peer_port=0)
    try:
        agent_a.run()
        agent_a.peer_service._shared.clear()  # model bị xoá sau khi đã báo có
        result = agent_b.run()
        assert result.download.chunks_from_server == result.variant["chunk_count"]
        assert result.download.bad_chunks == []  # lỗi của peer WebRTC không phải miếng sai hash
    finally:
        agent_a.close()
        agent_b.close()


@requires_aiortc
def test_stopped_client_does_not_hold_the_long_poll(live_server) -> None:
    from client.webrtc import WebRtcPeer

    server = live_server()
    requests.post(
        f"{server.url}/api/register",
        json=build_register(
            device_id="pyA",
            platform="linux",
            cpu_arch="x86_64",
            ram_mb=4096,
            runtime="onnxruntime 1",
            peer_port=None,
            webrtc=True,
        ),
        timeout=10,
    ).raise_for_status()
    before = threading.active_count()
    peer = WebRtcPeer(server.url, "pyA", read_chunk=lambda v, i: None, log=lambda _: None)
    peer.start()
    signals = server.app.state.service.signals
    deadline = time.monotonic() + 5
    while not signals.is_online("pyA") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert signals.is_online("pyA")
    started = time.monotonic()
    peer.stop()
    assert time.monotonic() - started < 5
    assert not any(t.name == "webrtc-poll" and t.is_alive() for t in threading.enumerate())
    assert threading.active_count() <= before + 3  # vài luồng của asyncio.to_thread
