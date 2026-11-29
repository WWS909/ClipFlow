"""
Profiles: separate sets of accounts, channels, presets and files.

One person may run several projects (a VPN bot, a music page, a client's
channels). Each profile keeps its own things and, if wanted, its own
Telegram group with topics. The mini app shows one profile at a time or all
of them together. Team members can be limited to some profiles.
"""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .models import Account, Asset, Channel, Member, Preset, Profile

COLORS = ["#d4ff3a", "#5ad1ff", "#ff9f43", "#ff6b9a", "#b98cff", "#4ce0a3", "#ffd84d"]


def ensure_default(db: Session) -> Profile:
    """At least one profile exists; things made before profiles join the first."""
    first = db.scalar(select(Profile).order_by(Profile.sort, Profile.id).limit(1))
    if first is None:
        first = Profile(name="Основной", color=COLORS[0])
        db.add(first)
        db.commit()
    for model in (Account, Channel, Preset, Asset):
        db.execute(update(model).where(model.profile_id.is_(None)).values(profile_id=first.id))
    db.commit()
    return first


def default_id(db: Session) -> int:
    first = db.scalar(select(Profile.id).order_by(Profile.sort, Profile.id).limit(1))
    return int(first or ensure_default(db).id)


def count(db: Session) -> int:
    return db.scalar(select(func.count(Profile.id))) or 0


def allowed_ids(db: Session, tg_id: int, role: str) -> list[int] | None:
    """Profiles this person may see: None = every one."""
    if role == "owner":
        return None
    m = db.get(Member, int(tg_id))
    ids = [int(x) for x in (m.profiles or [])] if m else []
    return ids or None


def view(db: Session, p: Profile) -> dict:
    channels = db.scalar(select(func.count(Channel.id)).where(Channel.profile_id == p.id)) or 0
    accounts = db.scalar(select(func.count(Account.id)).where(Account.profile_id == p.id)) or 0
    expired = db.scalar(select(func.count(Account.id)).where(
        Account.profile_id == p.id, Account.status == "expired")) or 0
    return {"id": p.id, "name": p.name, "color": p.color, "group_id": p.group_id,
            "hashtags": p.hashtags, "channels": channels, "accounts": accounts, "expired": expired}


def label(db: Session, profile_id: int | None) -> str:
    if not profile_id or count(db) < 2:
        return ""
    p = db.get(Profile, profile_id)
    return p.name if p else ""
