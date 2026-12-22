"""Application configuration loaded from environment variables."""

from __future__ import annotations

import datetime as dt
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


# Older copies of .env.example shipped this value, so anyone can sign sessions with it.
PUBLISHED_PLACEHOLDER_SECRET = "change-me-to-a-long-random-string"
MIN_SECRET_LENGTH = 32
MIN_WIDGET_TOKEN_LENGTH = 16
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class ConfigError(ValueError):
    """The configuration would leave the portal open, so the app refuses to start."""


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_emails(value: str | None) -> frozenset[str]:
    if not value:
        return frozenset()
    return frozenset(e.strip().lower() for e in value.split(",") if e.strip())


@dataclass(frozen=True)
class Settings:
    app_secret_key: str
    base_url: str
    host: str
    port: int
    local_tz_name: str
    data_dir: Path
    db_path: Path
    gtfs_cache_dir: Path
    google_client_id: str
    google_client_secret: str
    allowed_google_emails: frozenset[str]
    myarc_owner_emails: frozenset[str]
    myarc_email: str
    myarc_password: str
    myarc_lockout_cooldown_minutes: int
    allow_dev_auth: bool
    dev_auth_email: str
    widget_token: str = ""

    @property
    def local_tz(self) -> ZoneInfo:
        return ZoneInfo(self.local_tz_name)

    @property
    def is_https(self) -> bool:
        return self.base_url.lower().startswith("https://")

    @property
    def google_oauth_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    def now_local(self) -> dt.datetime:
        """Current timezone-aware datetime in LOCAL_TZ (America/Edmonton)."""
        return dt.datetime.now(self.local_tz)

    def today_local(self) -> dt.date:
        """Current calendar date in LOCAL_TZ (America/Edmonton)."""
        return self.now_local().date()


def is_loopback_url(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOOPBACK_HOSTS


def _load_secret(base_url: str) -> str:
    """Returns the cookie-signing key. A portal with a public address must have a private one."""
    secret = os.environ.get("APP_SECRET_KEY", "").strip()
    if secret == PUBLISHED_PLACEHOLDER_SECRET:
        secret = ""
    if is_loopback_url(base_url):
        # Local runs may omit it: a throwaway key only means signing in again after a restart.
        return secret or secrets.token_urlsafe(32)
    if len(secret) < MIN_SECRET_LENGTH:
        raise ConfigError(
            f"APP_SECRET_KEY must be a private random value of at least {MIN_SECRET_LENGTH} "
            f"characters when BASE_URL is {base_url}. Anyone who knows it can sign in as you. "
            'Generate one: python3 -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return secret


def load_settings(env_file: str | Path | None = None) -> Settings:
    """Loads settings from .env (if present) and process environment."""
    if env_file is not None:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
    db_path = Path(os.environ.get("DB_PATH", str(data_dir / "bus_tracker.db"))).resolve()
    gtfs_cache_dir = Path(
        os.environ.get("GTFS_CACHE_DIR", str(data_dir / "gtfs_cache"))
    ).resolve()

    base_url = os.environ.get("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
    secret = _load_secret(base_url)

    allow_dev_auth = _parse_bool(os.environ.get("ALLOW_DEV_AUTH"), default=False)
    if allow_dev_auth and not is_loopback_url(base_url):
        raise ConfigError(
            f"ALLOW_DEV_AUTH=true lets anyone sign in without a password, so it only works when "
            f"BASE_URL is localhost. BASE_URL is {base_url}. Set ALLOW_DEV_AUTH=false."
        )

    widget_token = os.environ.get("WIDGET_TOKEN", "").strip()
    if widget_token and len(widget_token) < MIN_WIDGET_TOKEN_LENGTH and not is_loopback_url(base_url):
        raise ConfigError(
            f"WIDGET_TOKEN must be a random value of at least {MIN_WIDGET_TOKEN_LENGTH} characters: "
            "anyone who guesses it sees your recent rides. "
            'Generate one: python3 -c "import secrets; print(secrets.token_urlsafe(32))"'
        )

    allowed_emails = _parse_emails(os.environ.get("ALLOWED_GOOGLE_EMAILS"))
    owner_emails = _parse_emails(os.environ.get("MYARC_OWNER_EMAILS"))

    return Settings(
        app_secret_key=secret,
        base_url=base_url,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
        local_tz_name=os.environ.get("LOCAL_TZ", "America/Edmonton"),
        data_dir=data_dir,
        db_path=db_path,
        gtfs_cache_dir=gtfs_cache_dir,
        google_client_id=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        allowed_google_emails=allowed_emails,
        myarc_owner_emails=owner_emails,
        myarc_email=os.environ.get("MYARC_EMAIL", "").strip(),
        myarc_password=os.environ.get("MYARC_PASSWORD", "").strip(),
        myarc_lockout_cooldown_minutes=int(
            os.environ.get("MYARC_LOCKOUT_COOLDOWN_MINUTES", "30")
        ),
        allow_dev_auth=allow_dev_auth,
        dev_auth_email=os.environ.get("DEV_AUTH_EMAIL", "dev@localhost").strip().lower(),
        widget_token=widget_token,
    )
