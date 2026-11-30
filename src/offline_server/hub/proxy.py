"""Passing the POS's calls through to live while the internet is up.

In the cafe every POS screen is loaded from the hub, so every /api call comes
here first. While live answers, the call is simply handed on and live's
answer handed back, byte for byte: online, the cafe runs on live's own rules
and nothing here can make a bill differ from live.

Two kinds of failure are told apart, because they mean different things:

  - Unreachable: the request never left (no network, the connection was
    refused or timed out while connecting). Nothing happened on live, so the
    hub may safely do the same thing itself.
  - Unsure: the request went out but no answer came back. Live may or may
    not have done it. Doing it again here could make a second order, so the
    POS is told plainly to check before trying again.
"""

import http.cookiejar
import logging
from dataclasses import dataclass

import httpx
from fastapi import Request
from fastapi.responses import Response

log = logging.getLogger("offline_server.hub.proxy")

# Hop-by-hop headers, and ones httpx has already undone (it decompresses the
# body), are not passed on in either direction. Nor are cookies: the POS signs
# in with a token on every call, and a login cookie passed along would let one
# person's sign-in stand in for another's (live prefers the cookie).
# Origin and Referer name the hub's own page, which live does not know: the
# hub checks a write came from its own page (gateway.py) and live sees the hub.
DROP_REQUEST = {"host", "content-length", "connection", "keep-alive", "accept-encoding", "transfer-encoding", "cookie",
                "origin", "referer"}
DROP_RESPONSE = {"content-length", "connection", "keep-alive", "content-encoding", "transfer-encoding", "set-cookie"}

CONNECT_TIMEOUT = 3.0
# Long enough for a big report, short enough that a till is not left hanging.
READ_TIMEOUT = 25.0


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


def new_client() -> httpx.AsyncClient:
    """The one connection to live. It never keeps a cookie: a login cookie
    kept here would go out with every later call, whoever made it."""
    return httpx.AsyncClient(cookies=http.cookiejar.CookieJar(policy=_NoCookies()))


class Unreachable(Exception):
    """Live could not be reached at all. Nothing happened there."""


class Unsure(Exception):
    """The request went out but no answer came back."""


@dataclass
class Forwarded:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def json(self):
        import json

        try:
            return json.loads(self.body)
        except ValueError:
            return None

    def response(self) -> Response:
        out = Response(content=self.body, status_code=self.status)
        for k, v in self.headers:
            out.headers.append(k, v)
        return out


async def forward(
    request: Request, client: httpx.AsyncClient, base_url: str, body: bytes, path: str | None = None
) -> Forwarded:
    """Hand one call to live as it is. Raises Unreachable or Unsure."""
    url = f"{base_url}{path or request.url.path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in DROP_REQUEST]
    try:
        res = await client.request(
            request.method,
            url,
            headers=headers,
            content=body,
            timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as err:
        raise Unreachable(type(err).__name__) from err
    except httpx.HTTPError as err:
        raise Unsure(type(err).__name__) from err
    # Railway's edge answers 502/503 itself when the server behind it is down
    # or restarting: the request never reached live's code.
    if res.status_code in (502, 503) and not _from_live(res):
        raise Unreachable(f"HTTP {res.status_code} from the host")
    return Forwarded(
        status=res.status_code,
        headers=[(k, v) for k, v in res.headers.multi_items() if k.lower() not in DROP_RESPONSE],
        body=res.content,
    )


def _from_live(res: httpx.Response) -> bool:
    """True when the answer is live's own JSON rather than the host's error page."""
    return res.headers.get("content-type", "").startswith("application/json")


def bearer(request: Request) -> str | None:
    """The staff session token the POS sends on every call."""
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        token = header[7:].strip()
        return token or None
    return None
