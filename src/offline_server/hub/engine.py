"""The cafe's rules, run by the hub while live cannot be reached.

Each route here answers one POS call the same way live does (same path, same
JSON shape, same error words where the POS reads them), working on the hub's
copy of live (store.py). Every change is saved on the order and queued to go
back to live (mirror.py), where it is stored as billed.

Routes register themselves with @route(method, pattern). Patterns use {name}
for a path part, and the matched parts arrive in ctx.params.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from .store import HubStore

Handler = Callable[["Context"], tuple[int, Any]]
_ROUTES: list[tuple[str, re.Pattern, Handler]] = []


@dataclass
class Context:
    store: HubStore
    request: Request | None
    token: str | None
    query: dict
    body: dict
    params: dict = field(default_factory=dict)
    _staff: dict | None = None

    @property
    def staff(self) -> dict | None:
        """The signed-in staff member, or None."""
        if self._staff is None:
            self._staff = self.store.session(self.token)
        return self._staff


class Refused(Exception):
    """An answer the POS reads as an error: live's status code and words."""

    def __init__(self, status: int, error: str, **extra: Any) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.error, **self.extra}


def route(method: str, pattern: str):
    regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

    def register(fn: Handler) -> Handler:
        _ROUTES.append((method.upper(), regex, fn))
        return fn

    return register


def match(method: str, path: str) -> tuple[Handler, dict] | None:
    for m, regex, fn in _ROUTES:
        if m == method.upper():
            found = regex.match(path)
            if found:
                return fn, found.groupdict()
    return None


# Roles, the way live ranks them (SERVER/lib/auth.js, requireRole): owner
# passes everything, manager passes counter, kitchen passes only kitchen.
RANK = {"owner": 3, "manager": 2, "counter": 1}


def allowed(staff: dict | None, *roles: str) -> bool:
    role = (staff or {}).get("role")
    if not role:
        return False
    if role == "owner":
        return True
    for wanted in roles:
        if wanted == role:
            return True
        if wanted == "kitchen" or role == "kitchen":
            continue
        if RANK.get(role, 0) >= RANK.get(wanted, 99):
            return True
    return False


def need(ctx: Context, *roles: str) -> dict:
    """The signed-in staff member if their role may do this, or refuse as live does."""
    staff = ctx.staff
    if not staff:
        raise Refused(401, "Login required")
    if roles and not allowed(staff, *roles):
        raise Refused(403, "Not allowed for your role")
    return staff


# Routes live in their own modules and register on import.
from . import routes_auth, routes_cafe  # noqa: F401
