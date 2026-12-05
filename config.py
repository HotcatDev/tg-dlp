from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent


def _read_env_file(path: Path) -> dict[str, str]:
    """Read token.env without overwriting already exported environment variables."""
    values = dotenv_values(path) if path.exists() else {}
    result: dict[str, str] = {}
    for key, value in values.items():
        if key and value is not None:
            result[key] = str(value)
    return result


def _env(name: str, values: dict[str, str], default: str = "") -> str:
    return os.environ.get(name, values.get(name, default)).strip()


def _truthy(value: str, default: bool = False) -> bool:
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on", "да"}


def parse_blacklist(value: str) -> set[str]:
    """Accept comma/semicolon-separated Telegram numeric IDs and usernames."""
    return {item.strip().lstrip("@").casefold() for item in value.replace(";", ",").split(",") if item.strip()}


@dataclass(slots=True)
class AppConfig:
    bot_token: str
    password: str
    owner_id: int | None = None
    blacklist: set[str] = field(default_factory=set)
    proxy: Optional[str] = None
    download_dir: Path = ROOT / "temp"
    database_path: Path = ROOT / "tg-dlp.sqlite3"
    log_path: Path = ROOT / "logs" / "tg-dlp.log"
    default_quality: str = "Best"
    default_codec: str = "Best"
    default_audio_only: bool = False
    default_cookie_browser: str = "none"
    waterfox_profile: str = ""
    librewolf_profile: str = ""
    max_failed_attempts: int = 5
    lock_minutes: int = 5
    max_files_per_job: int = 10
    max_upload_mb: int = 49
    locale: str = "ru"

    @classmethod
    def load(cls, env_path: Path | None = None) -> "AppConfig":
        path = env_path or ROOT / "token.env"
        values = _read_env_file(path)
        bot_token = _env("BOT_TOKEN", values)
        password = _env("PASSWORD", values)
        if not bot_token:
            raise RuntimeError(f"BOT_TOKEN is missing. Create {path.name} from token.env.example")
        if not password:
            raise RuntimeError("PASSWORD is missing in token.env")

        owner_id_raw = _env("OWNER_ID", values)
        try:
            owner_id = int(owner_id_raw) if owner_id_raw else None
        except ValueError as exc:
            raise RuntimeError("OWNER_ID must be a numeric Telegram user ID") from exc
        if owner_id is not None and owner_id <= 0:
            raise RuntimeError("OWNER_ID must be a positive numeric Telegram user ID")

        proxy_text = _env("PROXY", values, "none")
        proxy = None if proxy_text.lower() in {"", "none", "off", "false"} else proxy_text

        def resolve_path(value: str, fallback: Path) -> Path:
            candidate = Path(value).expanduser() if value else fallback
            if not candidate.is_absolute():
                candidate = ROOT / candidate
            return candidate

        config = cls(
            bot_token=bot_token,
            password=password,
            owner_id=owner_id,
            blacklist=parse_blacklist(_env("BLACKLIST", values)),
            proxy=proxy,
            download_dir=resolve_path(_env("DOWNLOAD_DIR", values, "temp"), ROOT / "temp"),
            database_path=resolve_path(_env("DATABASE_PATH", values, "tg-dlp.sqlite3"), ROOT / "tg-dlp.sqlite3"),
            log_path=resolve_path(_env("LOG_PATH", values, "logs/tg-dlp.log"), ROOT / "logs" / "tg-dlp.log"),
            default_quality=_env("DEFAULT_QUALITY", values, "Best"),
            default_codec=_env("DEFAULT_CODEC", values, "Best"),
            default_audio_only=_truthy(_env("DEFAULT_AUDIO_ONLY", values, "false")),
            default_cookie_browser=_env("DEFAULT_COOKIE_BROWSER", values, "none").lower(),
            waterfox_profile=_env("WATERFOX_PROFILE", values),
            librewolf_profile=_env("LIBREWOLF_PROFILE", values),
            max_failed_attempts=max(1, int(_env("MAX_FAILED_ATTEMPTS", values, "5"))),
            lock_minutes=max(1, int(_env("LOCK_MINUTES", values, "5"))),
            max_files_per_job=max(1, int(_env("MAX_FILES_PER_JOB", values, "10"))),
            max_upload_mb=max(1, int(_env("MAX_UPLOAD_MB", values, "49"))),
            locale=_env("LOCALE", values, "ru").lower(),
        )
        config.download_dir.mkdir(parents=True, exist_ok=True)
        config.database_path.parent.mkdir(parents=True, exist_ok=True)
        config.log_path.parent.mkdir(parents=True, exist_ok=True)
        if config.default_cookie_browser not in {"none", "firefox", "chrome", "brave", "waterfox", "librewolf"}:
            config.default_cookie_browser = "none"
        if config.default_quality not in {"Best", "SD(480p)", "HD(720p)", "FullHD(1080p)", "2K(1440p)", "4K(2160p)", "8K(4320p)"}:
            config.default_quality = "Best"
        if config.default_codec not in {"Best", "AVC (h.264)", "VP9 / AV1"}:
            config.default_codec = "Best"
        return config
