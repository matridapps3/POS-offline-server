"""Settings for the offline server, read once from .env at start.

Every value has a safe default, so the server starts on a fresh machine with
no .env at all. It then simply cannot see the main server, and says so on
/status, rather than refusing to start the counter's billing.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Where this server listens. 127.0.0.1 is the counter PC only; the kitchen
    # device on the Wi-Fi needs 0.0.0.0, decided after the browser test.
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)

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

    @property
    def main_server(self) -> str:
        """The main server address without a trailing slash."""
        return self.main_server_url.strip().rstrip("/")

    @property
    def cors_origin_list(self) -> list[str]:
        """cors_origins split into a clean list."""
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
