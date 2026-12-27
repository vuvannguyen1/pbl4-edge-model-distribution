"""Link Internet cho server bằng Cloudflare Quick Tunnel (`python -m server.serve --tunnel`).

Không cần IP công khai, không mở cổng router, không cần tài khoản: `cloudflared` mở kết nối ra ngoài
và nhận một link `https://<ngẫu nhiên>.trycloudflare.com` có chứng chỉ hợp lệ. Link đổi mỗi lần chạy
và chết khi tắt server. Cần cài `cloudflared` (Windows: `winget install Cloudflare.cloudflared`).

Cloudflare cấp link ngay, nhưng có lúc vài phút sau mới tạo bản ghi DNS của link (thường 4-10 phút,
có khi lâu hơn; cloudflared issue #1835). Mở link trước lúc đó báo ERR_NAME_NOT_RESOLVED, và máy
vừa mở còn nhớ lỗi ấy thêm một lúc. Xin link khác thì phải chờ lại từ đầu, nên
`announce_when_ready` giữ
nguyên link, hỏi DNS trong luồng nền và chỉ báo khi link mở được.
"""

from __future__ import annotations

import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import requests

START_TIMEOUT_S = 30.0
DNS_EVERY_S = 10.0
DNS_CONFIRMATIONS = 2  # DNS mới tạo có lúc trả lời có, lúc không
PROGRESS_EVERY_S = 60.0
# DNS qua HTTPS: không dùng DNS của Windows, nơi câu trả lời "không có" cũng bị nhớ lại
DNS_RESOLVERS = ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve")
# "api.trycloudflare.com" xuất hiện trong thông báo lỗi, không phải link của tunnel
_URL = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")
CLOUDFLARED_CANDIDATES = (
    Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
    Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
)


def find_cloudflared() -> str | None:
    found = shutil.which("cloudflared")
    if found:
        return found
    return next((str(p) for p in CLOUDFLARED_CANDIDATES if p.is_file()), None)


class Tunnel:
    def __init__(self, process: subprocess.Popen[str], url: str) -> None:
        self.process = process
        self.url = url
        self.ready = False  # đã có DNS, mở được link

    def stop(self) -> None:
        _terminate(self.process)


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def open_tunnel(
    port: int, command: list[str] | None = None, timeout_s: float = START_TIMEOUT_S
) -> Tunnel:
    """Mở tunnel tới cổng HTTP của server, chờ đến khi có link. Ném RuntimeError nếu không được."""
    if command is None:
        exe = find_cloudflared()
        if exe is None:
            raise RuntimeError(
                "chưa có cloudflared: chạy `winget install Cloudflare.cloudflared` rồi mở lại cmd"
            )
        command = [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines: queue.Queue[str | None] = queue.Queue()
    ready = threading.Event()

    def drain() -> None:
        # đọc suốt đời tiến trình: không ai đọc thì ống stderr đầy và cloudflared bị treo
        assert process.stderr is not None
        for line in process.stderr:
            if not ready.is_set():
                lines.put(line)
        lines.put(None)

    threading.Thread(target=drain, name="cloudflared", daemon=True).start()
    deadline = time.monotonic() + timeout_s
    last = ""
    while True:
        try:
            line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            _terminate(process)
            raise RuntimeError(f"cloudflared không trả link sau {timeout_s:g} s") from None
        if line is None:
            _terminate(process)
            raise RuntimeError(f"cloudflared đã dừng: {last or 'không có thông báo'}")
        last = line.strip() or last
        match = _URL.search(line)
        if match:
            ready.set()
            return Tunnel(process, match.group(0))


def dns_ready(url: str) -> bool | None:
    """Link đã có bản ghi DNS chưa; `None` nếu không hỏi được máy chủ DNS nào."""
    answers: list[bool] = []
    for resolver in DNS_RESOLVERS:
        try:
            resp = requests.get(
                resolver,
                params={"name": urlsplit(url).hostname, "type": "A"},
                headers={"Accept": "application/dns-json"},
                timeout=5,
            )
            resp.raise_for_status()
            answers.append(bool(resp.json().get("Answer")))
        except (requests.RequestException, ValueError):
            continue
    return all(answers) if answers else None


def wait_dns(
    tunnel: Tunnel,
    out: Callable[[str], None],
    check: Callable[[str], bool | None] = dns_ready,
    every_s: float = DNS_EVERY_S,
) -> bool:
    """Chờ đến khi link có DNS. False: cloudflared đã dừng trước đó."""
    started = reported = time.monotonic()
    confirmed = 0
    while tunnel.process.poll() is None:
        confirmed = confirmed + 1 if check(tunnel.url) else 0
        if confirmed >= DNS_CONFIRMATIONS:
            tunnel.ready = True
            return True
        now = time.monotonic()
        if now - reported >= PROGRESS_EVERY_S:
            reported = now
            out(f"Link Internet chưa mở được, đã chờ {(now - started) / 60:.0f} phút...")
        time.sleep(every_s)
    return False


def announce_when_ready(tunnel: Tunnel, out: Callable[[str], None]) -> None:
    """In link Internet khi mở được. Chạy nền: server và LAN dùng được ngay, không phải chờ."""

    def run() -> None:
        if wait_dns(tunnel, out):
            line = "=" * 72
            out(
                f"\n{line}\n LINK INTERNET ĐÃ MỞ ĐƯỢC, dùng cho máy khác mạng:\n"
                f"   {tunnel.url}/app/\n"
                " Từ Internet không mở được dashboard; ai có link trên đều xin được model.\n"
                f"{line}\n"
            )

    threading.Thread(target=run, name="tunnel-dns", daemon=True).start()


# Tunnel của tiến trình này, để dashboard biết link đã mở được chưa
current: Tunnel | None = None


def is_ready(public_url: str) -> bool:
    """Link không do `--tunnel` tạo (`--public-url`) thì coi như luôn mở được."""
    return current is None or current.url != public_url or current.ready
