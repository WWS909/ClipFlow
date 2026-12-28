"""
Who is calling.

The mini app sends Telegram's signed initData in the X-Init-Data header with
every request. Only owners (OWNER_IDS in .env) and team members added in the
app get in. Roles, from most to least:

  owner   everything, including the team, the group and updates
  admin   everything except the team and updates
  editor  channels, presets, queue, approvals; not accounts or settings
  viewer  looks only
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException

from .config import settings as env

INIT_DATA_MAX_AGE = 24 * 3600
RANKS = {"viewer": 1, "editor": 2, "admin": 3, "owner": 4}


def verify_init_data(init_data: str, bot_token: str | None = None,
                     max_age: int = INIT_DATA_MAX_AGE) -> dict:
    """
    Check Telegram WebApp initData (core.telegram.org/bots/webapps).
    secret = HMAC_SHA256(key="WebAppData", msg=bot_token)
    hash   = HMAC_SHA256(key=secret, msg=data_check_string)
    """
    token = bot_token if bot_token is not None else env.bot_token
    if not init_data or not token:
        raise HTTPException(401, "open the app from Telegram")
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        raise HTTPException(401, "malformed init data")
    received = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(calc.encode(), received.encode()):
        raise HTTPException(401, "bad signature")
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        auth_date = 0
    if max_age and time.time() - auth_date > max_age:
        raise HTTPException(401, "session expired, reopen the app")
    try:
        user = json.loads(pairs.get("user", "{}") or "{}")
    except ValueError:
        raise HTTPException(401, "malformed user")
    if not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(401, "no user")
    return user


def sign_init_data(user: dict, bot_token: str, auth_date: int | None = None) -> str:
    """The reverse of verify_init_data — for tests and the screenshot script."""
    from urllib.parse import urlencode
    pairs = {"user": json.dumps(user, separators=(",", ":")),
             "auth_date": str(auth_date or int(time.time()))}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def role_of(tg_id: int) -> str:
    """The role of a Telegram user, or "" for strangers."""
    if tg_id in env.owner_ids:
        return "owner"
    from .db import SessionLocal
    from .models import Member
    with SessionLocal() as db:
        m = db.get(Member, int(tg_id))
        return m.role if m and m.role in RANKS else ""


def allowed(role: str, need: str) -> bool:
    return RANKS.get(role, 0) >= RANKS.get(need, 99)


async def tg_user(x_init_data: str = Header(default=""), x_profile: str = Header(default="")) -> dict:
    user = verify_init_data(x_init_data)
    role = role_of(int(user["id"]))
    if not role:
        raise HTTPException(403, f"no access for {user['id']}")
    user["_role"] = role
    # the profile shown in the app (0 = all) and the profiles this person may see
    from . import profiles
    from .db import SessionLocal
    with SessionLocal() as db:
        allowed = profiles.allowed_ids(db, int(user["id"]), role)
    current = int(x_profile) if x_profile.isdigit() else 0
    if current and allowed is not None and current not in allowed:
        raise HTTPException(403, "this profile is not open for you")
    user["_profile"], user["_allowed"] = current, allowed
    return user


def profile_filter(user: dict) -> list[int] | None:
    """Profile ids a list should show: None = no limit."""
    if user.get("_profile"):
        return [user["_profile"]]
    return user.get("_allowed")


def need(role: str):
    """Dependency: the caller must have at least this role."""
    async def dep(user: dict = Depends(tg_user)) -> dict:
        if not allowed(user["_role"], role):
            raise HTTPException(403, "not allowed for your role")
        return user
    return dep


def download_actor(resource: str, uid: int, scope: list[int] | None = None) -> str:
    # Keep Telegram IDs out of download URLs, including the browser history.
    tag = "" if scope is None else ":" + ",".join(map(str, sorted(scope)))
    message = f"{resource}:{uid}{tag}".encode()
    return hmac.new(env.secret_key.encode(), message, hashlib.sha256).hexdigest()[:32]


def download_scope(db, resource: str, actor: str, *, bind_profiles: bool = False) -> list[int] | None:
    "Recheck team access when a signed report or archive is actually opened."
    from sqlalchemy import select
    from .models import Member

    def matches(uid, profiles):
        expected = download_actor(resource, uid, profiles if bind_profiles else None)
        return hmac.compare_digest(expected, actor)

    for uid in env.owner_ids:
        if matches(uid, []):
            return None
    for uid, role, profiles in db.execute(select(Member.tg_id, Member.role, Member.profiles)):
        scope = [int(x) for x in profiles] if profiles else []
        if matches(uid, scope) and allowed(role, "viewer"):
            return scope or None
    raise HTTPException(403, "access changed")
