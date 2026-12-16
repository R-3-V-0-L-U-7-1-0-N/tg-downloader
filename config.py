import base64
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv_file(env_path: Path) -> None:
    """Load key=value pairs from a local .env file without extra dependencies."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


load_dotenv_file(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = parse_int_env("OWNER_ID", 0)
PUBLIC_URL = (
    os.getenv("PUBLIC_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")
PORT = parse_int_env("PORT", 8080)
USE_WEBHOOK = os.getenv("USE_WEBHOOK", "0").strip() == "1"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or None
WEBHOOK_PATH = "/webhook"
PROXY_URL = os.getenv("PROXY_URL", "").strip() or None

DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

COOKIES_FILE = DATA_DIR / "cookies.txt"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"

MAX_TG_UPLOAD_BYTES = 49 * 1024 * 1024  # 49MB safety cap for Bot API (50MB hard limit)
TG_HARD_LIMIT_BYTES = 50 * 1024 * 1024

INSPECT_TIMEOUT_SEC = 60
DOWNLOAD_TIMEOUT_SEC = 240
PROGRESS_REFRESH_SEC = 1.6


def init_cookies_from_env() -> None:
    """Decode COOKIES_B64 env var into cookies.txt if provided."""
    cookies_b64 = os.getenv("COOKIES_B64", "").strip()
    if not cookies_b64:
        return
    try:
        raw_bytes = base64.b64decode(cookies_b64)
        if raw_bytes:
            COOKIES_FILE.write_bytes(raw_bytes)
    except Exception as exc:
        logging.warning("Failed to decode COOKIES_B64: %s", exc)


@dataclass
class UserSettings:
    mode: str = "ask"  # "ask" (inline options card) or "instant" (auto-download)
    default_quality: int = 1080  # 1080, 720, 480
    auto_compress: bool = True
    send_caption: bool = True
    show_live_logs: bool = True

    def save(self) -> None:
        SETTINGS_FILE.write_text(
            json.dumps(asdict(self), indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls) -> "UserSettings":
        if not SETTINGS_FILE.exists():
            return cls()
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            valid = {
                k: v for k, v in data.items() if k in cls.__dataclass_fields__
            }
            return cls(**valid)
        except Exception:
            return cls()


@dataclass
class HistoryStore:
    entries: list[dict[str, Any]] = field(default_factory=list)
    max_items: int = 15

    def add(self, entry: dict[str, Any]) -> None:
        self.entries.insert(0, entry)
        self.entries = self.entries[: self.max_items]
        self.save()

    def clear(self) -> None:
        self.entries = []
        self.save()

    def save(self) -> None:
        HISTORY_FILE.write_text(
            json.dumps(self.entries, indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls) -> "HistoryStore":
        if not HISTORY_FILE.exists():
            return cls()
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return cls(entries=data[:15])
        except Exception:
            pass
        return cls()
