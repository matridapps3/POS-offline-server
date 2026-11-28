"""Watching the main server: is the internet there or not.

Two parts, kept apart so the decision can be tested without a network:

  - HealthMonitor decides the mode from a row of yes/no results. One miss is
    a blip, not an outage: the mode flips only after `switch_after` results
    in a row point the other way. The very first result sets the mode
    straight away, since at start there is no earlier mode to protect.
  - watch() is the loop that asks Railway's /healthz every few seconds and
    feeds each answer to the monitor.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx

log = logging.getLogger("offline_server.health")

Mode = Literal["unknown", "online", "offline"]


@dataclass
class HealthMonitor:
    switch_after: int = 2
    mode: Mode = "unknown"
    mode_since: datetime | None = None
    last_check_at: datetime | None = None
    last_ok_at: datetime | None = None
    # Results in a row that disagree with the current mode.
    against_in_a_row: int = 0

    def record(self, ok: bool, now: datetime | None = None) -> Mode:
        """Take one check result and answer the mode after it."""
        now = now or datetime.now(UTC)
        self.last_check_at = now
        if ok:
            self.last_ok_at = now
        seen: Mode = "online" if ok else "offline"

        if self.mode == "unknown":
            self._switch(seen, now)
        elif seen == self.mode:
            self.against_in_a_row = 0
        else:
            self.against_in_a_row += 1
            if self.against_in_a_row >= self.switch_after:
                self._switch(seen, now)
        return self.mode

    def _switch(self, mode: Mode, now: datetime) -> None:
        log.warning("main server is now %s", mode)
        self.mode = mode
        self.mode_since = now
        self.against_in_a_row = 0


async def check_once(client: httpx.AsyncClient, base_url: str, timeout: float) -> bool:
    """One look at Railway. True only for a 200 that says ok."""
    try:
        res = await client.get(f"{base_url}/healthz", timeout=timeout)
        if res.status_code != 200:
            return False
        body = res.json()
        # A Wi-Fi login page or a proxy can answer 200 with something that is
        # not the health JSON at all, even a bare list or string.
        return isinstance(body, dict) and body.get("ok") is True
    except httpx.HTTPError, ValueError:
        # No network, a timeout, or an answer that is not the health JSON.
        return False


async def watch(
    monitor: HealthMonitor,
    client: httpx.AsyncClient,
    base_url: str,
    interval: float,
    timeout: float,
) -> None:
    """Check forever, until the server shuts down and cancels this."""
    while True:
        try:
            monitor.record(await check_once(client, base_url, timeout))
        except Exception:
            # Never let one odd moment stop the watcher for good: the mode
            # would freeze and nothing would ever sync again.
            log.exception("health check failed unexpectedly, will check again")
        await asyncio.sleep(interval)
