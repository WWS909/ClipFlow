"""
Configuration from environment variables (.env).

Only what a deploy needs lives here. Everything changed while the service
runs (channels, accounts, montage presets, schedule) is in the database and
edited in the mini app.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _flag(key: str, default: bool = False) -> bool:
    return _env(key, "1" if default else "0").lower() in ("1", "true", "yes", "on")


def _ids(key: str) -> set[int]:
    raw = _env(key).replace(" ", "")
    return {int(x) for x in raw.split(",") if x.lstrip("-").isdigit()}


def _kept_secret(data_dir: Path) -> str:
    """A random key stored in data/ when .env has none (started by hand)."""
    path = data_dir / ".secret_key"
    try:
        if path.exists():
            value = path.read_text().strip()
            if len(value) >= 32:
                return value
        data_dir.mkdir(parents=True, exist_ok=True)
        value = secrets.token_hex(32)
        path.write_text(value)
        os.chmod(path, 0o600)
        return value
    except OSError:
        return ""


class Settings:
    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        self.bot_token = _env("BOT_TOKEN")
        domain = _env("DOMAIN")
        self.public_url = (_env("PUBLIC_URL") or (f"https://{domain}" if domain else "")
                           or "http://localhost:8000").rstrip("/")
        self.data_dir = Path(_env("DATA_DIR", "./data")).resolve()
        self.database_url = _env("DATABASE_URL", f"sqlite:///{self.data_dir / 'relay.db'}")
        self.secret_key = _env("SECRET_KEY")
        if len(self.secret_key) < 32:
            self.secret_key = _kept_secret(self.data_dir) or self.secret_key

        # Owners: full access to the mini app and the bot. Team members with
        # smaller rights are added in the mini app (Settings -> Team).
        self.owner_ids = _ids("OWNER_IDS") | _ids("ADMIN_TELEGRAM_IDS")
        self.default_lang = (_env("DEFAULT_LANG", "ru").lower()[:2] or "ru")
        self.timezone = _env("TZ", "Europe/Moscow") or "Europe/Moscow"

        # Register the webhook, the menu button and commands at start.
        self.bot_setup = _flag("BOT_SETUP", True)
        # A local Bot API server lifts the 20 MB download / 50 MB upload limits.
        self.tg_api_base = _env("TG_API_BASE", "https://api.telegram.org").rstrip("/")

        # Tunnel mode: the metrics address of the cloudflared container. The
        # service follows the *.trycloudflare.com address when it changes.
        self.tunnel_metrics_url = _env("TUNNEL_METRICS_URL").rstrip("/")

        # Browser for uploads: the Chrome/Chromium executable (empty = the
        # one Playwright installed). HEADFUL runs it under Xvfb (Docker image).
        self.browser_path = _env("BROWSER_PATH")
        self.browser_headful = _flag("BROWSER_HEADFUL", False)

        # yt-dlp: a proxy for downloading (YouTube blocked or slow from the server).
        self.download_proxy = _env("DOWNLOAD_PROXY")

        # GitHub repository for update checks ("owner/name").
        self.github_repo = _env("GITHUB_REPO", "WWS909/shortsrelay")
        self.github_branch = _env("GITHUB_BRANCH", "main")
        self.github_token = _env("GITHUB_TOKEN")

        # Development only: background jobs off (tests start the app without them).
        self.no_jobs = _flag("RELAY_NO_JOBS", False)

    @property
    def https(self) -> bool:
        return self.public_url.startswith("https://")

    def problems(self) -> list[str]:
        out = []
        if not self.bot_token:
            out.append("BOT_TOKEN is empty: the bot and the mini app will not work")
        if not self.owner_ids:
            out.append("OWNER_IDS is empty: nobody can open the mini app")
        if not self.https:
            out.append("PUBLIC_URL is not https: Telegram opens mini apps over https only")
        return out


settings = Settings()
