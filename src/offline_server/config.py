"""Settings for the offline server, read once from .env at start.

Every value has a safe default, so the server starts on a fresh machine with
no .env at all. It then simply cannot see the main server, and says so on
/status, rather than refusing to start the counter's billing.
"""

import os
import sys
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _home() -> Path:
    """The folder the server keeps its .env, database and logs in: CTC_OFFLINE_HOME
    if set, next to the program once installed, else the folder it was started from."""
    if os.environ.get("CTC_OFFLINE_HOME"):
        return Path(os.environ["CTC_OFFLINE_HOME"])
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


HOME = _home()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=HOME / ".env", extra="ignore")

    # Where this server listens. 127.0.0.1 is the counter PC only; the kitchen
    # device on the Wi-Fi needs 0.0.0.0, decided after the browser test.
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)

    db_path: str = "data/offline.db"
    db_key: str = ""

    # The main server on Railway. Left empty, the watcher stays off and the
    # mode stays "unknown", which is what the tests want.
    main_server_url: str = ""

    # Watcher timing: one check every interval, each allowed timeout seconds,
    # and the mode flips only after switch_after results in a row.
    health_interval_seconds: float = Field(default=5, gt=0)
    health_timeout_seconds: float = Field(default=3, gt=0)
    health_switch_after: int = Field(default=2, ge=1)

    # Browser sites allowed to call this server, comma separated: the live
    # POS address, and a local POS address while developing.
    cors_origins: str = ""

    # The secret this server shows Railway when it sends bills. Must match
    # OFFLINE_SERVER_KEY on Railway. Left empty, bills are kept but never sent.
    offline_server_key: str = ""

    # Sync: how often to look for waiting bills while online, how many to send
    # at once (Railway takes 200 at most), and the longest wait between
    # retries after a failed send.
    sync_interval_seconds: float = Field(default=10, gt=0)
    sync_batch_size: int = Field(default=50, ge=1, le=200)
    sync_max_backoff_seconds: float = Field(default=300, gt=0)

    # The menu, tables and bill settings copied from Railway, refreshed this
    # often while online.
    catalog_interval_seconds: float = Field(default=300, gt=0)

    # Synced bills the kitchen finished are deleted after this many days.
    # Waiting and refused bills are never deleted.
    cleanup_after_days: float = Field(default=30, gt=0)

    # The kitchen screen shows bills from this many hours back; older ones
    # nobody tapped are taken as served.
    kitchen_window_hours: float = Field(default=12, gt=0)

    # A bill still waiting this long while the internet is up counts as stuck
    # and is flagged on /status.
    stuck_after_minutes: float = Field(default=30, gt=0)

    # Devices other than this PC itself (the kitchen tablet on the Wi-Fi) must
    # give this password. Empty means only this PC can use the server at all.
    lan_password: str = ""

    # The cafe hub: how often its copy of live is refreshed while online, and
    # where the POS screens it serves to the cafe's devices are kept.
    hub_refresh_seconds: float = Field(default=8, gt=0)
    pos_dir: str = "pos"

    @property
    def pos_dir_path(self) -> Path | None:
        """pos_dir, with a relative path taken from the server's home folder."""
        if not self.pos_dir:
            return None
        p = Path(self.pos_dir)
        return p if p.is_absolute() else HOME / p

    @property
    def db_file(self) -> str:
        """db_path, with a relative path taken from the server's home folder."""
        p = Path(self.db_path)
        return str(p if p.is_absolute() else HOME / p)

    @property
    def main_server(self) -> str:
        """The main server address without a trailing slash."""
        return self.main_server_url.strip().rstrip("/")

    @property
    def cors_origin_list(self) -> list[str]:
        """cors_origins split into a clean list of origins. A browser sends only
        scheme://host[:port], so anything after it (a path, a #screen pasted
        from the address bar) is cut off rather than left to never match."""
        out = []
        for raw in self.cors_origins.split(","):
            origin = origin_of(raw)
            if origin and origin not in out:
                out.append(origin)
        return out


def origin_of(value: str) -> str:
    """https://pos.example.com/#orders -> https://pos.example.com"""
    from urllib.parse import urlsplit

    value = (value or "").strip()
    if not value:
        return ""
    parts = urlsplit(value if "://" in value else f"https://{value}")
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


settings = Settings()
