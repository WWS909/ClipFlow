"""
New versions from GitHub.

Every few hours the service reads VERSION from its repository. When a newer
one is out, the owners get one message and the app shows "Update".

The update runs on the server, outside the container: the app leaves a
request file in data/, a systemd path unit that install.sh sets up notices it
and runs `shortsrelay update --from-app` (backup, new code, rebuild, health
check, roll back if the service does not answer). Progress goes to
data/update.status, shown in the app.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from . import core, tg
from .config import settings as env
from .models import now

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_HEAD = re.compile(r"^##\s+v?(\d{1,4}\.\d{1,4}\.\d{1,4})\b")
CHECK_EVERY = 6 * 3600
STATUS, REQUEST, READY = "update.status", "update.request", "updater.json"


def version() -> str:
    try:
        v = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    return v if SEMVER.match(v) else "0.0.0"


def parse(v: str) -> tuple[int, int, int]:
    if not SEMVER.match(str(v or "")):
        return (0, 0, 0)
    a, b, c = (int(x) for x in str(v).split("."))
    return a, b, c


def newer(a: str, b: str) -> bool:
    return SEMVER.match(str(a or "")) is not None and parse(a) > parse(b)


def notes(changelog: str, after: str, upto: str) -> list[str]:
    """Lines of the changelog for versions in (after, upto]."""
    out, take = [], False
    for line in changelog.splitlines():
        m = _HEAD.match(line.strip())
        if m:
            v = m.group(1)
            take = newer(v, after) and not newer(v, upto)
            continue
        if take and line.strip().startswith(("-", "*")):
            out.append(line.strip()[1:].strip())
    return out[:30]


def _raw(path: str) -> str:
    slug = env.github_repo
    headers = {"Accept": "application/vnd.github.raw", "User-Agent": "shortsrelay",
               "X-GitHub-Api-Version": "2022-11-28"}
    if env.github_token:
        headers["Authorization"] = "Bearer " + env.github_token
    r = httpx.get(f"https://api.github.com/repos/{slug}/contents/{path}",
                  params={"ref": env.github_branch}, headers=headers, timeout=15, follow_redirects=True)
    if r.status_code != 200:
        raise RuntimeError(f"GitHub: HTTP {r.status_code}")
    return r.text[:200_000]


def _file(name: str) -> Path:
    return env.data_dir / name


def info(db: Session) -> dict:
    try:
        d = json.loads(core.get(db, "update_info") or "{}")
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        return {}
    if d.get("repo", env.github_repo) != env.github_repo or d.get("branch", env.github_branch) != env.github_branch:
        return {}
    return d


def read_status() -> dict | None:
    try:
        d = json.loads(_file(STATUS).read_text(encoding="utf-8")[:20000])
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("state") in ("running", "ok", "failed") else None


def updater_ready() -> bool:
    return _file(READY).is_file()


def view(db: Session) -> dict:
    cur = version()
    d = info(db)
    latest = d.get("latest") or ""
    lang = core.lang(db)
    return {"current": cur, "latest": latest, "available": newer(latest, cur),
            "checked_at": int(d.get("checked_at") or 0), "error": d.get("error") or "",
            "repo": env.github_repo, "notes": d.get("notes_" + lang) or d.get("notes_ru") or [],
            "updater": updater_ready(), "status": read_status(),
            "requested": _file(REQUEST).exists()}


def check(db: Session, tell: bool = True) -> dict:
    cur = version()
    d = info(db)
    d.update(checked_at=now(), error="", repo=env.github_repo, branch=env.github_branch)
    try:
        latest = _raw("VERSION").strip()
        if not SEMVER.match(latest):
            raise RuntimeError("bad VERSION on GitHub")
        if latest != d.get("latest") or cur != d.get("current"):
            # A missing translated changelog must not show notes from another release.
            d.pop("notes_ru", None)
            d.pop("notes_en", None)
        d.update(latest=latest, current=cur)
        if newer(latest, cur):
            for code, name in (("ru", "CHANGELOG.md"), ("en", "CHANGELOG.en.md")):
                try:
                    d["notes_" + code] = notes(_raw(name), cur, latest)
                except Exception:  # noqa: BLE001 — no notes is no reason to hide the update
                    pass
    except Exception as e:  # noqa: BLE001
        d["error"] = str(e)[:200]
    core.put(db, "update_info", json.dumps(d, ensure_ascii=False))
    latest = d.get("latest") or ""
    if tell and not d["error"] and newer(latest, cur) and core.get(db, "update_notified") != latest:
        core.put(db, "update_notified", latest)
        core.event(db, f"New version {latest} (now {cur})")
        lang = core.lang(db)
        markup = tg.open_button(core.t(lang, "open"), "tab=updates") if env.https else None
        tg.to_owners(core.t(lang, "update_ready", version=latest), markup)
    return view(db)


def request(db: Session, who: str) -> dict:
    if not updater_ready():
        raise ValueError("the server updater is not installed — update with: shortsrelay update")
    st = read_status()
    if st and st.get("state") == "running" and now() - int(st.get("at") or 0) < 1800:
        raise ValueError("an update is already running")
    v = view(db)
    # Signal systemd only after writing. A second click must not replace an
    # already queued request or race over a shared temporary filename.
    with tempfile.NamedTemporaryFile(dir=env.data_dir, prefix=".update-", mode="w",
                                     encoding="utf-8", delete=False) as temp:
        tmp = Path(temp.name)
        try:
            json.dump({"at": now(), "by": who, "from": v["current"],
                       "to": v["latest"] or v["current"]}, temp)
            temp.flush()
            os.link(tmp, _file(REQUEST))
        except FileExistsError:
            raise ValueError("an update is already queued") from None
        finally:
            tmp.unlink(missing_ok=True)
    core.event(db, f"Update requested by {who}", "warn")
    return view(db)


def tick(db: Session) -> None:
    if now() - int(info(db).get("checked_at") or 0) >= CHECK_EVERY:
        check(db)
