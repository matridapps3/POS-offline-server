"""Signing in, switching by PIN and manager approval, with no internet.

The same calls and answers as live (SERVER/routes/auth.js, routes/pin-auth.js,
lib/approval.js), checked against the staff copy's password and PIN hashes.

A till already signed in while the internet was up simply carries on: the hub
saw its token go past and knows whose it is. A sign-in made here gets a token
of the hub's own, which live will not know once the internet is back, so that
person is asked to sign in again then. Nothing is lost by it; the orders they
took are the hub's to send back either way.
"""

import time

from . import engine
from .auth import new_token, verify_password
from .engine import Context, Refused, need, route

APPROVER_ROLES = ("owner", "manager")
PIN_WINDOW = 5 * 60
PIN_MAX_WRONG = 5
PIN_LOCK = 5 * 60

# key -> (recent wrong-PIN times, locked until). In memory, as on live.
_strikes: dict[str, tuple[list[float], float]] = {}


def _assert_not_locked(key: str) -> None:
    _, until = _strikes.get(key, ([], 0.0))
    if until > time.time():
        mins = max(1, -(-int(until - time.time()) // 60))
        raise Refused(429, f"Too many wrong PINs. Try again in {mins} minute{'' if mins == 1 else 's'}.")


def _note_wrong(key: str) -> None:
    now = time.time()
    fails, until = _strikes.get(key, ([], 0.0))
    fails = [t for t in fails if now - t < PIN_WINDOW] + [now]
    if len(fails) >= PIN_MAX_WRONG:
        until, fails = now + PIN_LOCK, []
    _strikes[key] = (fails, until)


def _clear(key: str) -> None:
    _strikes.pop(key, None)


# Password sign-ins: at most 10 wrong tries in 15 minutes per username, the
# limit live keeps, so nobody on the cafe Wi-Fi can keep guessing a password
# while the internet is down.
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_WRONG = 10
_login_fails: dict[str, list[float]] = {}


def _assert_login_allowed(key: str) -> None:
    now = time.time()
    fails = [t for t in _login_fails.get(key, []) if now - t < LOGIN_WINDOW]
    _login_fails[key] = fails
    if len(fails) >= LOGIN_MAX_WRONG:
        mins = max(1, -(-int(LOGIN_WINDOW - (now - fails[0])) // 60))
        raise Refused(429, f"Too many wrong passwords. Try again in {mins} minute{'' if mins == 1 else 's'}.")


def _note_login_fail(key: str) -> None:
    _login_fails.setdefault(key, []).append(time.time())


def public_staff(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "role": row["role"],
        "station": row.get("station") if row["role"] == "kitchen" else None,
    }


def session_staff(row: dict) -> dict:
    return {**public_staff(row), "username": row.get("username")}


def approver_for(ctx: Context, pin) -> dict:
    """Who approves a manager-only action: the signed-in owner or manager, or
    the owner or manager whose PIN was typed (lib/approval.js, approverFor)."""
    staff = ctx.staff
    if not staff or not staff.get("id"):
        raise Refused(401, "Login required")
    if staff.get("role") in APPROVER_ROLES:
        return {"id": staff["id"], "name": staff.get("name"), "role": staff["role"]}
    typed = str(pin or "").strip()
    if not typed:
        raise Refused(400, "Manager PIN needed")
    key = f"staff:{staff['id']}"
    _assert_not_locked(key)
    manager = None
    if typed.isdigit() and 4 <= len(typed) <= 6:
        for s in ctx.store.all_staff():
            if s["active"] and s.get("pin_hash") and s["role"] in APPROVER_ROLES and verify_password(typed, s["pin_hash"]):
                manager = s
                break
    if not manager:
        _note_wrong(key)
        raise Refused(403, "That PIN is not a manager")
    _clear(key)
    return {"id": manager["id"], "name": manager["name"], "role": manager["role"]}


def owner_approval(ctx: Context, pin) -> dict | None:
    """ownerApproval (lib/approval.js): the owner signed in, or the owner's PIN
    typed by whoever is signed in, a manager included. A manager's own PIN is
    not enough (None); a PIN that is no approver's counts as a wrong try."""
    staff = ctx.staff
    if staff and staff.get("role") == "owner":
        return {"id": staff["id"], "name": staff.get("name"), "role": "owner"}
    typed = str(pin or "").strip()
    if not typed:
        return None
    if not staff or not staff.get("id"):
        raise Refused(401, "Login required")
    key = f"staff:{staff['id']}"
    _assert_not_locked(key)
    matches = []
    if typed.isdigit() and 4 <= len(typed) <= 6:
        matches = [
            s for s in ctx.store.all_staff()
            if s["active"] and s.get("pin_hash") and s["role"] in APPROVER_ROLES and verify_password(typed, s["pin_hash"])
        ]
    owner = next((s for s in matches if s["role"] == "owner"), None)
    if owner:
        _clear(key)
        return {"id": owner["id"], "name": owner["name"], "role": "owner"}
    if any(s["role"] == "manager" for s in matches):
        return None
    _note_wrong(key)
    raise Refused(403, "That PIN is not a manager")


@route("POST", "/api/auth/login")
def login(ctx: Context):
    username = str(ctx.body.get("username") or "").strip()
    password = ctx.body.get("password")
    if not username or not isinstance(password, str) or not password:
        raise Refused(400, "Username and password required")
    key = f"login:{username.lower()}"
    _assert_login_allowed(key)
    row = ctx.store.staff_by_username(username)
    if not row or not verify_password(password, row.get("password_hash")):
        _note_login_fail(key)
        raise Refused(401, "Wrong username or password")
    if row["role"] == "waiter":
        raise Refused(403, "Waiters do not sign in. They are picked when an order is served.")
    if row["role"] == "rider":
        # Riders work from the rider app, against live; nothing at the
        # counter PC is theirs to do (live's riderFence).
        raise Refused(403, "Riders sign in on the rider app, which needs the internet.")
    _login_fails.pop(key, None)
    token = new_token()
    ctx.store.remember_session(token, session_staff(row), "hub")
    out = {"staff": public_staff(row)}
    if ctx.body.get("want_token"):
        out["token"] = token
    return 200, out


@route("GET", "/api/auth/me")
def me(ctx: Context):
    staff = ctx.staff
    if not staff:
        raise Refused(401, "Login required")
    return 200, {"staff": {k: v for k, v in staff.items() if not k.startswith("_")}}


@route("POST", "/api/auth/logout")
def logout(ctx: Context):
    ctx.store.forget_session(ctx.token)
    return 200, {"ok": True}


@route("GET", "/api/auth/pin-staff")
def pin_staff(ctx: Context):
    need(ctx)
    rows = [
        {"id": s["id"], "name": s["name"], "role": s["role"]}
        for s in ctx.store.all_staff()
        if s["active"] and s.get("pin_hash") and s["role"] not in ("rider", "waiter")
    ]
    return 200, {"staff": sorted(rows, key=lambda r: r["name"])}


@route("POST", "/api/auth/pin-login")
def pin_login(ctx: Context):
    previous = need(ctx)
    staff_id = ctx.body.get("staff_id")
    pin = str(ctx.body.get("pin") or "").strip()
    if not isinstance(staff_id, int) or staff_id <= 0 or not (pin.isdigit() and 4 <= len(pin) <= 6):
        raise Refused(400, "Pick your name and type your PIN")
    key = f"login:{staff_id}"
    _assert_not_locked(key)
    row = ctx.store.staff_by_id(staff_id)
    if not row or not row["active"] or not row.get("pin_hash") or not verify_password(pin, row["pin_hash"]):
        _note_wrong(key)
        raise Refused(401, "Wrong PIN")
    _clear(key)
    if row["role"] == "rider":
        raise Refused(403, "Riders sign in on the delivery app")
    if row["role"] == "waiter":
        raise Refused(403, "Waiters do not sign in. They are picked when an order is served.")
    token = new_token()
    ctx.store.remember_session(token, session_staff(row), "hub")
    ctx.store.forget_session(ctx.token)
    _ = previous
    out = {"staff": public_staff(row)}
    if ctx.body.get("want_token"):
        out["token"] = token
    return 200, out


@route("POST", "/api/auth/approve")
def approve(ctx: Context):
    need(ctx)
    return 200, {"approver": approver_for(ctx, ctx.body.get("pin"))}


_ = engine
