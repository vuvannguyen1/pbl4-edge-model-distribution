"""Cấu hình server, đọc từ biến môi trường và có giá trị mặc định.

| Biến                   | Mặc định                       |
|------------------------|--------------------------------|
| PBL4_REGISTRY_PATH     | registry/model_registry.json   |
| PBL4_MODEL_STORE       | models                         |
| PBL4_RATE_LIMIT_KBPS   | 0 (không giới hạn)             |
| PBL4_PUBLIC_BASE_URL   | rỗng (lấy từ header Host)      |
| PBL4_PEER_ENABLED      | true                           |
| PBL4_LATENCY_SLO_MS    | 500                            |
| PBL4_DATA_DIR          | data                           |
| PBL4_DATABASE_URL      | sqlite tại <PBL4_DATA_DIR>/pbl4.db |
| PBL4_HTTPS_PORT        | rỗng (`python -m server.serve` tự đặt) |
| PBL4_HTTP_PORT         | rỗng (`python -m server.serve` tự đặt) |
| PBL4_LINK_IP           | rỗng (`python -m server.serve` tự đặt) |
| PBL4_PUBLIC_URL        | rỗng (`python -m server.serve --public-url/--tunnel` tự đặt) |
| PBL4_STUN_URLS         | STUN của Google và Cloudflare; đặt rỗng để chỉ P2P trong LAN |
| PBL4_TURN_URLS         | rỗng, ví dụ turn:turn.example.com:3478 (nhiều URL cách nhau dấu phẩy) |
| PBL4_TURN_SECRET       | rỗng (coturn static-auth-secret) |
| PBL4_TURN_USERNAME     | rỗng (tài khoản TURN cố định, khi không dùng secret) |
| PBL4_TURN_CREDENTIAL   | rỗng |

PBL4_PUBLIC_URL là link Internet cho người ở mạng khác (dashboard vẽ mã QR). Khác với
PBL4_PUBLIC_BASE_URL: biến đó ép URL miếng trong mọi plan, kể cả của máy trong LAN.

Đường dẫn tương đối tính từ gốc repo, không tính từ thư mục đang đứng.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# Model Card của từng variant (sinh bằng tools/curate_detection_registry.py)
MODEL_CARDS_DIR = REPO_ROOT / "metadata" / "model_cards"

CHUNK_SIZE = 1024 * 1024  # 1 MiB, theo Protocol 1.0
PROTOCOL_VERSION = "1.0"

# STUN chỉ trả lời "IP công khai của bạn là gì", không thấy nội dung model
DEFAULT_STUN_URLS = "stun:stun.l.google.com:19302,stun:stun.cloudflare.com:3478"

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def _resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (REPO_ROOT / path)


def _parse_bool(name: str, value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(f"{name}={value!r} không phải giá trị true/false")


def _parse_non_negative(name: str, value: str) -> float:
    number = float(value)
    if number < 0:
        raise ValueError(f"{name} phải >= 0, nhận {value!r}")
    return number


def _parse_urls(name: str, value: str, schemes: tuple[str, ...]) -> tuple[str, ...]:
    urls = tuple(part.strip() for part in value.split(",") if part.strip())
    for url in urls:
        if not url.startswith(schemes):
            raise ValueError(f"{name}: {url!r} phải bắt đầu bằng {' hoặc '.join(schemes)}")
    return urls


def _parse_public_url(value: str) -> str:
    url = value.strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise ValueError(f"PBL4_PUBLIC_URL phải bắt đầu bằng http:// hoặc https://, nhận {value!r}")
    return url


def _parse_port(value: str) -> int | None:
    return int(value) if value.strip() else None


@dataclass(frozen=True)
class Settings:
    registry_path: Path
    model_store: Path
    rate_limit_kbps: float
    public_base_url: str
    peer_enabled: bool
    latency_slo_ms: float
    data_dir: Path
    # Cổng HTTPS của `python -m server.serve`; trang /m/ mở qua HTTP dùng để chỉ sang bản HTTPS
    https_port: int | None = None
    # Cổng HTTP, để dashboard in link/QR đúng cả khi đang mở qua cổng HTTPS
    http_port: int | None = None
    link_ip: str = ""  # IP ghi trên link client; rỗng: IP của card mạng ra Internet
    public_url: str = ""  # link Internet của server, cho máy khác mạng
    # P2P WebRTC giữa hai máy khác mạng (server/ice.py); để trống thì chỉ nối được trong LAN
    stun_urls: tuple[str, ...] = ()
    turn_urls: tuple[str, ...] = ()
    turn_secret: str = ""
    turn_username: str = ""
    turn_credential: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        return cls(
            registry_path=_resolve_path(
                env.get("PBL4_REGISTRY_PATH", "registry/model_registry.json")
            ),
            model_store=_resolve_path(env.get("PBL4_MODEL_STORE", "models")),
            rate_limit_kbps=_parse_non_negative(
                "PBL4_RATE_LIMIT_KBPS", env.get("PBL4_RATE_LIMIT_KBPS", "0")
            ),
            public_base_url=env.get("PBL4_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            peer_enabled=_parse_bool("PBL4_PEER_ENABLED", env.get("PBL4_PEER_ENABLED", "true")),
            latency_slo_ms=_parse_non_negative(
                "PBL4_LATENCY_SLO_MS", env.get("PBL4_LATENCY_SLO_MS", "500")
            ),
            data_dir=_resolve_path(env.get("PBL4_DATA_DIR", "data")),
            https_port=_parse_port(env.get("PBL4_HTTPS_PORT", "")),
            http_port=_parse_port(env.get("PBL4_HTTP_PORT", "")),
            link_ip=env.get("PBL4_LINK_IP", "").strip(),
            public_url=_parse_public_url(env.get("PBL4_PUBLIC_URL", "")),
            stun_urls=_parse_urls(
                "PBL4_STUN_URLS",
                env.get("PBL4_STUN_URLS", DEFAULT_STUN_URLS),
                ("stun:", "stuns:"),
            ),
            turn_urls=_parse_urls(
                "PBL4_TURN_URLS", env.get("PBL4_TURN_URLS", ""), ("turn:", "turns:")
            ),
            turn_secret=env.get("PBL4_TURN_SECRET", "").strip(),
            turn_username=env.get("PBL4_TURN_USERNAME", "").strip(),
            turn_credential=env.get("PBL4_TURN_CREDENTIAL", "").strip(),
        )

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def feedback_dir(self) -> Path:
        return self.data_dir / "feedback"

    @property
    def user_feedback_log(self) -> Path:
        """Nhận xét dạng chữ từ `/api/user-feedback` (đầu vào của selector/retrain.py)."""
        return self.data_dir / "user_feedbacks.jsonl"

    @property
    def database_url(self) -> str:
        """`PBL4_DATABASE_URL` nếu có, ngược lại SQLite tại <data_dir>/pbl4.db."""
        url = os.environ.get("PBL4_DATABASE_URL", "").strip()
        return url or f"sqlite:///{(self.data_dir / 'pbl4.db').as_posix()}"
