"""
Bulk account intake and bulk profile edits.

Intake takes a ZIP, a folder-like tree or a single cookies file and turns
every account inside into a row in the `accounts` table. A ZIP can be
flat (one cookies file = one account, name of the file becomes the label)
or nested (one folder per account, with an optional `meta.json` that
carries proxy, display name and bio). Formats accepted per account:

  cookies.txt            Netscape cookies dump
  cookies.json           Cookie-Editor / EditThisCookie export
  *.txt / *.json         anything that parses with browser.parse_cookies
  meta.json              {"name": "...", "proxy": "...", "nickname": "...",
                          "bio": "...", "avatar": "avatar.jpg"}
  *.jpg | *.png          picture to set as the account's avatar
                         on the platform (optional — needs a bulk edit run)

The bulk edit worker opens each account's browser one at a time (so the
server does not run three Chromiums at once), applies the asked changes
through `tiktok_web.update_profile`, sleeps a few minutes between
accounts and rolls them into the per-account cool-down if the platform
answers "try again later".
"""

from __future__ import annotations

import json
import random
import threading
import time
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from sqlalchemy.orm import Session

from . import browser, core, safety, stealth
from .db import SessionLocal
from .models import Account


# ------------------------------------------------------------------ parsing
@dataclass
class ParsedAccount:
    label: str
    cookies_text: str
    proxy: str = ""
    nickname: str = ""
    bio: str = ""
    avatar_bytes: bytes = b""
    avatar_name: str = ""
    error: str = ""


def _looks_like_cookies(text: str) -> bool:
    text = text.strip()
    if not text:
        return False
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            return False
        if isinstance(data, dict):
            data = data.get("cookies") or []
        return isinstance(data, list) and any(
            isinstance(c, dict) and c.get("name") for c in data)
    # Netscape: tab-separated, 7 columns.
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        if len(line.split("\t")) >= 7:
            return True
    return False


def _nickname_from(name: str) -> str:
    """A file or folder stem, trimmed of common cruft, as a usable label."""
    n = name.strip()
    # Strip any file extension, then the shop's tail noise.
    if "." in n and "/" not in n:
        n = n.rsplit(".", 1)[0]
    for suf in (".cookies", ".cookie", ".session", ".tiktok"):
        if n.lower().endswith(suf):
            n = n[: -len(suf)]
    # Drop the parts a shop appends after a slash or a dash.
    for sep in (" | ", " – ", " - "):
        if sep in n:
            n = n.split(sep, 1)[0]
    return n[:120].strip()


def parse_bulk(data: bytes, filename: str = "") -> list[ParsedAccount]:
    """A ZIP, a cookies text file or a single JSON -> rows ready to insert."""
    name = (filename or "").lower()
    if name.endswith(".zip") or (data[:2] == b"PK"):
        return _parse_zip(data)
    # Single file: treat the whole payload as one account's cookies.
    text = data.decode("utf-8", errors="replace")
    if not _looks_like_cookies(text):
        return [ParsedAccount(label=_nickname_from(name) or "imported",
                              cookies_text="", error="not a cookies file")]
    return [ParsedAccount(label=_nickname_from(name) or "imported",
                          cookies_text=text)]


def _parse_zip(data: bytes) -> list[ParsedAccount]:
    try:
        zf = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile:
        return [ParsedAccount(label="imported", cookies_text="",
                              error="not a zip file")]

    if len(zf.infolist()) > 2000 or sum(i.file_size for i in zf.infolist()) > 64 * 1024 * 1024:
        return [ParsedAccount(label="imported", cookies_text="", error="archive too large")]

    # Group entries by their folder. A flat zip (every file at the root)
    # ends up with one group per file, which is what we want: one cookies
    # file = one account.
    groups: dict[str, list[zipfile.ZipInfo]] = {}
    for info in zf.infolist():
        if info.is_dir() or info.file_size == 0:
            continue
        parts = info.filename.split("/")
        if len(parts) == 1:
            key = f"__flat__/{info.filename}"
        else:
            key = "/".join(parts[:-1])
        groups.setdefault(key, []).append(info)

    out: list[ParsedAccount] = []
    for key, items in groups.items():
        meta: dict = {}
        cookies_text = ""
        avatar_bytes = b""
        avatar_name = ""
        # Walk this account's files once; pick the most informative cookies
        # file and the first picture we see.
        for info in items:
            fname = info.filename.split("/")[-1].lower()
            try:
                raw = zf.read(info)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                continue
            if fname.endswith(("meta.json",)) and not meta:
                try:
                    meta = json.loads(raw.decode("utf-8", errors="replace"))
                    if not isinstance(meta, dict):
                        meta = {}
                except ValueError:
                    meta = {}
                continue
            if fname.endswith((".jpg", ".jpeg", ".png", ".webp")) and not avatar_bytes:
                avatar_bytes, avatar_name = raw, fname
                continue
            if fname.endswith((".txt", ".json", ".cookie", ".cookies")):
                text = raw.decode("utf-8", errors="replace")
                if _looks_like_cookies(text):
                    cookies_text = text
                    continue
        label = _nickname_from(meta.get("name") or key.split("/")[-1] or "imported")
        if not cookies_text:
            out.append(ParsedAccount(label=label, cookies_text="",
                                     error="no cookies file in this folder"))
            continue
        out.append(ParsedAccount(
            label=label, cookies_text=cookies_text,
            proxy=str(meta.get("proxy") or "").strip(),
            nickname=str(meta.get("nickname") or meta.get("display_name") or "").strip(),
            bio=str(meta.get("bio") or "").strip(),
            avatar_bytes=avatar_bytes, avatar_name=avatar_name,
        ))
    return out


# ------------------------------------------------------------------ apply
def import_rows(db: Session, rows: list[ParsedAccount], *, profile_id: int | None,
                platform: str = "tiktok") -> dict:
    """Create accounts for every parsed row that has usable cookies.
    Returns a short report {ok, errors, skipped}. Rows whose cookies
    don't parse end up in `errors` with the reason."""
    ok: list[int] = []
    errors: list[dict] = []
    for row in rows:
        if row.error or not row.cookies_text:
            errors.append({"label": row.label, "error": row.error or "no cookies"})
            continue
        if row.proxy and (len(row.proxy) > 300 or not browser.parse_proxy(row.proxy)):
            errors.append({"label": row.label, "error": "invalid proxy"})
            continue
        a = Account(platform=platform, profile_id=profile_id, method="web",
                    name=row.label, proxy=row.proxy or "",
                    options={"pending_nickname": row.nickname,
                             "pending_bio": row.bio,
                             "has_pending_avatar": bool(row.avatar_bytes)})
        try:
            db.add(a)
            db.flush()
            n = browser.import_cookies(a, row.cookies_text)
            a.status, a.status_note = "new", f"{n} cookies imported — press Check"
            # Stamp the account's fingerprint with its own region at import
            # time, so the first browser open already matches the cookies.
            try:
                saved = json.loads(browser.session_file(a.id).read_text()).get("cookies") or []
                hint = stealth.region_hints_from_cookies(saved)
                if hint:
                    folder = Path(browser.profile_dir(a.id))
                    folder.mkdir(parents=True, exist_ok=True)
                    stealth.load_or_make(folder, a.id,
                                          tz=hint.get("timezone") or "",
                                          locale=hint.get("locale") or "")
            except (OSError, ValueError):
                pass
        except browser.BrowserError as e:
            db.rollback()
            errors.append({"label": row.label, "error": str(e)})
            continue
        # Save the per-account avatar next to its browser profile so a
        # later bulk edit run can pick it up.
        if row.avatar_bytes:
            try:
                folder = Path(browser.profile_dir(a.id))
                folder.mkdir(parents=True, exist_ok=True)
                suffix = Path(row.avatar_name).suffix.lower() or ".jpg"
                (folder / f"pending_avatar{suffix}").write_bytes(row.avatar_bytes)
            except OSError:
                pass
        db.commit()
        ok.append(a.id)
    return {"ok": ok, "errors": errors, "count": len(ok)}


# ------------------------------------------------------------------ bulk edit queue
@dataclass
class _BulkTask:
    id: str
    account_ids: list[int]
    nickname: str = ""
    bio: str = ""
    avatar_path: str = ""
    gap_min: int = 7
    gap_max: int = 20
    # Running totals updated by the worker.
    done: list[int] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    current: int = 0
    finished: bool = False
    started_at: int = 0
    stopped: bool = False


_lock = threading.Lock()
_tasks: dict[str, _BulkTask] = {}


def start_bulk_edit(account_ids: list[int], *, nickname: str = "", bio: str = "",
                    avatar_path: str = "", gap: tuple[int, int] = (7, 20)) -> _BulkTask:
    import secrets
    task = _BulkTask(id=secrets.token_urlsafe(8), account_ids=list(account_ids),
                     nickname=nickname.strip(), bio=bio.strip(),
                     avatar_path=avatar_path, gap_min=max(1, int(gap[0])),
                     gap_max=max(int(gap[0]), int(gap[1])),
                     started_at=int(time.time()))
    with _lock:
        _tasks[task.id] = task
    threading.Thread(target=_run_bulk, args=(task.id,), name=f"farm-{task.id}",
                     daemon=True).start()
    return task


def get_task(task_id: str) -> _BulkTask | None:
    return _tasks.get(task_id)


def list_tasks() -> list[_BulkTask]:
    return [t for t in _tasks.values() if not t.finished
            or time.time() - t.started_at < 24 * 3600]


def stop_task(task_id: str) -> bool:
    t = _tasks.get(task_id)
    if t is None:
        return False
    t.stopped = True
    return True


def _run_bulk(task_id: str) -> None:
    task = _tasks.get(task_id)
    if task is None:
        return
    # Import lazily so the heavy playwright import only fires when the
    # worker actually runs.
    from .uploaders import tiktok_web
    for aid in task.account_ids:
        if task.stopped:
            break
        task.current = aid
        with SessionLocal() as db:
            acc = db.get(Account, aid)
            if acc is None:
                task.failed.append({"id": aid, "error": "not found"})
                continue
            if acc.paused or safety.cooling(acc) or acc.status in ("expired", "error", "checking"):
                task.failed.append({"id": aid, "error": "account on hold or unavailable"})
                continue
            if acc.platform != "tiktok":
                task.failed.append({"id": aid, "error": "only TikTok for now"})
                continue
            avatar = task.avatar_path
            if not avatar:
                # Per-account avatar imported alongside the cookies.
                for suf in (".jpg", ".jpeg", ".png", ".webp"):
                    cand = browser.profile_dir(aid) / f"pending_avatar{suf}"
                    if cand.exists():
                        avatar = str(cand)
                        break
            # Per-account fields from the bulk upload override the batch
            # ones; this is what "edit each from the pack" means.
            opts = dict(acc.options or {})
            nickname = opts.pop("pending_nickname", "") or task.nickname
            bio = opts.pop("pending_bio", "") or task.bio
            opts.pop("has_pending_avatar", None)
            try:
                tiktok_web.update_profile(acc, nickname=nickname, bio=bio,
                                          avatar_path=avatar or None)
                acc.options = opts
                core.event(db, f"{acc.name or f'acc-{acc.id}'}: profile updated", "ok")
                db.commit()
                task.done.append(aid)
            except Exception as e:  # noqa: BLE001
                task.failed.append({"id": aid, "error": str(e).splitlines()[0][:200]})
                core.event(db, f"{acc.name or f'acc-{acc.id}'}: profile edit failed: "
                           f"{str(e)[:160]}", "warn")
                db.commit()
        # Natural gap between accounts: the same IP going through three
        # different TikTok profile edits in a row looks exactly like a
        # bot farm. Minutes, not seconds.
        if not task.stopped and aid != task.account_ids[-1]:
            time.sleep(random.uniform(task.gap_min, task.gap_max) * 60)
    task.current = 0
    task.finished = True


# ------------------------------------------------------------------ bulk proxies
def parse_proxy_list(text: str) -> list[str]:
    """One proxy per line. Accepts `host:port`, `host:port:user:pass` and
    full URLs. Comments (#) and blank lines are ignored."""
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "://" in line:
            out.append(line)
            continue
        parts = line.split(":")
        if len(parts) == 2:
            out.append(f"http://{parts[0]}:{parts[1]}")
        elif len(parts) == 4:
            host, port, user, pwd = parts
            out.append(f"http://{user}:{pwd}@{host}:{port}")
        else:
            # Unknown shape: keep it, let browser.parse_proxy complain if
            # bad — we don't silently drop something the user typed.
            out.append(line)
    # Deduplicate while keeping order.
    seen: set[str] = set()
    dedup: list[str] = []
    for p in out:
        if p not in seen:
            seen.add(p)
            dedup.append(p)
    return dedup


def distribute_proxies(db: Session, account_ids: list[int], proxies: list[str],
                       *, mode: str = "roundrobin") -> dict:
    """Spread `proxies` across `account_ids`.

    one_each    the first account gets the first proxy, and so on; extras
                on either side are left untouched / unused
    roundrobin  cycle through the proxies so every account has one, even
                if there are fewer proxies than accounts (shared IP; the
                per-address throttle already spaces those posts out)
    pool        store the supplied list with the first entry selected

    Returns a short report with the assignments actually made."""
    if mode not in ("one_each", "roundrobin", "pool"):
        raise ValueError("mode must be one_each / roundrobin / pool")
    if not proxies:
        return {"updated": 0, "warn": "empty proxy list"}
    updated = 0
    assignments: list[dict] = []
    for i, aid in enumerate(account_ids):
        acc = db.get(Account, aid)
        if acc is None:
            continue
        opts = dict(acc.options or {})
        if mode == "one_each":
            if i >= len(proxies):
                break
            opts["proxies"] = [proxies[i]]
            acc.proxy = proxies[i]
        elif mode == "roundrobin":
            p = proxies[i % len(proxies)]
            opts["proxies"] = [p]
            acc.proxy = p
        else:  # pool
            opts["proxies"] = list(proxies)
            acc.proxy = proxies[0]
        opts["proxy_index"] = 0
        acc.options = opts
        assignments.append({"id": aid})
        updated += 1
    db.commit()
    return {"updated": updated, "assignments": assignments, "mode": mode,
            "pool_size": len(proxies)}


# ------------------------------------------------------------------ status view
def task_view(t: _BulkTask) -> dict:
    return {"id": t.id, "total": len(t.account_ids),
            "done": list(t.done), "failed": list(t.failed),
            "current": t.current, "finished": t.finished, "stopped": t.stopped,
            "started_at": t.started_at,
            "fields": {"nickname": bool(t.nickname), "bio": bool(t.bio),
                       "avatar": bool(t.avatar_path)}}
