"""
The browser the uploads run in, and signing in to accounts from the phone.

Accounts keep their sign-in as a Playwright storage state (cookies + local
storage) in data/sessions/<id>.json. There are two ways to get it:

  * Remote sign-in: the server opens the site in its own browser, the mini app
    shows the page as a picture refreshed a few times a second, and taps,
    swipes and typed text go back to that browser. The person signs in as
    usual (codes, captcha and all), presses "Done" and the sign-in is saved.
  * Import: cookies exported from a desktop browser (cookies.txt or the JSON
    of Cookie-Editor / EditThisCookie).

Playwright's sync API runs in worker threads, one browser per job.
"""

from __future__ import annotations

import json
import queue
import secrets
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from . import core, safety, stealth
from .config import settings as env

VIEWPORT = {"width": 1280, "height": 860}
# The sign-in window is phone-shaped: sites switch to their narrow layout and
# the picture fills the phone screen without tiny text.
LOGIN_VIEWPORT = {"width": 430, "height": 860}
LOGIN_URLS = {
    "tiktok": "https://www.tiktok.com/login?lang=en",
    "youtube": "https://accounts.google.com/ServiceLogin?service=youtube&hl=en"
               "&continue=https%3A%2F%2Fstudio.youtube.com%2F",
}
SESSION_IDLE = 15 * 60


class BrowserError(Exception):
    pass


# ------------------------------------------------------------------ basics
def session_file(account_id: int) -> Path:
    return core.sessions_dir() / f"{int(account_id)}.json"


def parse_proxy(value: str) -> dict | None:
    value = (value or "").strip()
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    u = urlparse(value)
    if not u.hostname:
        return None
    out = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
    if u.username:
        out["username"] = u.username
        out["password"] = u.password or ""
    return out


def launch_args(fp: dict | None = None) -> dict:
    """Launch kwargs for Playwright.

    Without a fingerprint: the plain-vanilla args kept for the sign-in flow
    and anything that doesn't need stealth. With one: the automation flags
    Chromium ships with by default are dropped and a few features that
    make detection easier are disabled, and the window size matches the
    fingerprint's screen so `window.outerWidth` lines up."""
    stealth_args = []
    ignore_default: list[str] = []
    if fp is not None:
        over = stealth.launch_overrides()
        stealth_args = over.get("args_extra", [])
        ignore_default = list(over.get("ignore_default_args", []))
        stealth_args.append(f"--window-size={int(fp['screen_w'])},{int(fp['screen_h'])}")
    args = {
        "headless": not env.browser_headful,
        "args": ["--no-sandbox", "--disable-dev-shm-usage",
                 f"--lang={(fp or {}).get('locale', 'en-US')}", *stealth_args],
    }
    if ignore_default:
        args["ignore_default_args"] = ignore_default
    if env.browser_path:
        args["executable_path"] = env.browser_path
    return args


class _Profile:
    """Closes the browser and frees the account's profile folder."""

    def __init__(self, ctx, lock: threading.Lock):
        self.ctx, self.lock = ctx, lock

    def close(self) -> None:
        try:
            self.ctx.close()
        except Exception:  # noqa: BLE001 — already closed
            pass
        finally:
            if self.lock.locked():
                self.lock.release()


_profile_locks: dict[int, threading.Lock] = {}


def profile_dir(account_id: int) -> Path:
    path = env.data_dir / "profiles" / str(int(account_id))
    path.mkdir(parents=True, exist_ok=True)
    return path


def open_context(pw, account, *, fresh: bool = False, viewport: dict | None = None):
    """(closer, context) for an account.

    Every account has its own browser profile folder, kept between runs —
    the same "device" signs in and publishes every time, the way a person's
    own browser does, instead of a brand-new browser on every upload. One
    run at a time per account; `fresh` starts the profile over (sign-in)."""
    lock = _profile_locks.setdefault(int(account.id), threading.Lock())
    if not lock.acquire(timeout=600):
        raise BrowserError("the account's browser is busy")
    try:
        folder = profile_dir(account.id)
        if fresh:
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
        # Peek into the saved cookies, if any, to lift the account's region
        # (the `store-country-code` TikTok writes). That way a brand-new
        # fingerprint is already stamped with the right timezone/locale on
        # first open — not the server's generic one.
        hint = None
        state = session_file(account.id)
        if state.exists():
            try:
                saved_cookies = json.loads(state.read_text()).get("cookies") or []
                hint = stealth.region_hints_from_cookies(saved_cookies)
            except (ValueError, OSError):
                pass
        # One fingerprint per account, saved next to its profile; built on
        # first run and then stable, so the same "device" keeps publishing.
        fp = stealth.load_or_make(folder, account.id,
                                   tz=(hint or {}).get("timezone") or core.tz().key,
                                   locale=(hint or {}).get("locale", ""))
        want_view = viewport or {"width": fp["viewport_w"], "height": fp["viewport_h"]}
        # sec-ch-ua headers that match the fingerprint's Chrome. Sites cross-
        # check these against the UA; a mismatch is a bigger giveaway than
        # a plain default Chromium UA.
        major = fp["ua_major"]
        ch_ua = (f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
                 f'"Not=A?Brand";v="99"')
        extra_headers = {
            "Accept-Language": ",".join(
                (v if i == 0 else f"{v};q={max(0.1, 1 - i * 0.2):.1f}")
                for i, v in enumerate(fp["languages"])),
            "sec-ch-ua": ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": f'"{fp["ch_ua_platform"]}"',
        }
        ctx = pw.chromium.launch_persistent_context(
            str(folder), proxy=parse_proxy(safety.active_proxy(account)),
            viewport=want_view, screen={"width": fp["screen_w"], "height": fp["screen_h"]},
            locale=fp["locale"], timezone_id=fp["timezone"],
            user_agent=fp["ua"], extra_http_headers=extra_headers,
            **launch_args(fp))
        # Ran in every frame before any page script.
        ctx.add_init_script(stealth.init_script(fp))
        state = session_file(account.id)
        if state.exists() and not fresh:
            try:
                cookies = json.loads(state.read_text()).get("cookies") or []
                if cookies:
                    ctx.add_cookies(cookies)
            except (ValueError, OSError):
                pass
        ctx.set_default_timeout(30000)
        return _Profile(ctx, lock), ctx
    except Exception as e:  # noqa: BLE001
        lock.release()
        raise BrowserError(f"browser did not start: {str(e)[:200]}") from e


def has_session(account_id: int) -> bool:
    return session_file(account_id).exists()


def signed_in(platform: str, cookies: list[dict]) -> bool:
    names = {c.get("name") for c in cookies if platform_domain(platform) in (c.get("domain") or "")}
    if platform == "tiktok":
        return "sessionid" in names or "sessionid_ss" in names
    if platform == "youtube":
        return bool(names & {"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"})
    return False


def platform_domain(platform: str) -> str:
    return {"tiktok": "tiktok.com", "youtube": "youtube.com"}.get(platform, "")


# ------------------------------------------------------------------ import
def parse_cookies(text: str) -> list[dict]:
    """cookies.txt (Netscape) or a JSON export -> Playwright cookies."""
    text = (text or "").strip()
    if not text:
        raise BrowserError("empty file")
    cookies: list[dict] = []
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise BrowserError("not valid JSON") from e
        if isinstance(data, dict):
            data = data.get("cookies") or []
        for c in data if isinstance(data, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            exp = c.get("expirationDate", c.get("expires", -1))
            try:
                exp = float(exp) if exp not in (None, "", False) else -1
            except (TypeError, ValueError):
                exp = -1
            same = str(c.get("sameSite") or "Lax").lower()
            same = {"no_restriction": "None", "none": "None", "strict": "Strict"}.get(same, "Lax")
            cookies.append({"name": str(c["name"]), "value": str(c.get("value", "")),
                            "domain": str(c.get("domain") or ""), "path": c.get("path") or "/",
                            "expires": exp if exp and exp > 0 else -1,
                            "httpOnly": bool(c.get("httpOnly")), "secure": bool(c.get("secure")),
                            "sameSite": same})
    else:
        for line in text.splitlines():
            http_only = line.startswith("#HttpOnly_")
            if http_only:
                line = line[len("#HttpOnly_"):]
            if not line.strip() or line.startswith("#"):
                continue
            f = line.split("\t")
            if len(f) < 7:
                continue
            domain, _flag, path, secure, expires, name, value = f[:7]
            try:
                exp = float(expires)
            except ValueError:
                exp = -1
            cookies.append({"name": name, "value": value.strip(), "domain": domain,
                            "path": path or "/", "expires": exp if exp > 0 else -1,
                            "httpOnly": http_only, "secure": secure.upper() == "TRUE",
                            "sameSite": "Lax"})
    cookies = [c for c in cookies if c["domain"]]
    if not cookies:
        raise BrowserError("no cookies found in the file")
    for c in cookies:
        if c["sameSite"] == "None":
            c["secure"] = True
    return cookies


def import_cookies(account, text: str) -> int:
    cookies = parse_cookies(text)
    domain = platform_domain(account.platform)
    own = [c for c in cookies if domain in c["domain"] or
           (account.platform == "youtube" and "google." in c["domain"])]
    if not own:
        raise BrowserError(f"the file has no cookies for {domain}")
    if not signed_in(account.platform, own):
        raise BrowserError(f"the cookies are not signed in to {domain}")
    path = session_file(account.id)
    path.write_text(json.dumps({"cookies": own, "origins": []}))
    path.chmod(0o600)
    return len(own)


# ------------------------------------------------------------------ remote sign-in
class RemoteSession:
    """One browser shown in the mini app. Commands run on its own thread."""

    def __init__(self, account_id: int, platform: str, proxy: str):
        self.id = secrets.token_urlsafe(12)
        self.account_id = account_id
        self.platform = platform
        self.proxy = proxy
        self.q: queue.Queue = queue.Queue()
        self.last_seen = time.time()
        self.frame: bytes = b""
        self.url = ""
        self.closed = False
        self.error = ""
        self.ready = threading.Event()
        # Set when the sign-in loop sees signed-in cookies and saves the
        # storage state on its own: the UI reads this through `status` and
        # closes the sign-in window without the person pressing "Done".
        self.auto_saved = False
        self.thread = threading.Thread(target=self._run, name=f"login-{self.id}", daemon=True)

    # called from request handlers --------------------------------------
    def call(self, cmd: str, timeout: float = 20, **kw):
        if self.closed:
            raise BrowserError(self.error or "the browser is closed")
        self.last_seen = time.time()
        box: queue.Queue = queue.Queue()
        self.q.put((cmd, kw, box))
        try:
            ok, value = box.get(timeout=timeout)
        except queue.Empty as e:
            raise BrowserError("the browser is not answering") from e
        if not ok:
            raise BrowserError(value)
        return value

    # the browser thread ----------------------------------------------------
    def _run(self) -> None:
        from types import SimpleNamespace
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.error = "playwright is not installed"
            self.closed = True
            self.ready.set()
            return
        try:
            with sync_playwright() as pw:
                acc = SimpleNamespace(id=self.account_id, proxy=self.proxy)
                browser, ctx = open_context(pw, acc, fresh=True, viewport=LOGIN_VIEWPORT)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    try:
                        page.goto(LOGIN_URLS.get(self.platform, "about:blank"),
                                  wait_until="domcontentloaded", timeout=45000)
                    except Exception as e:  # noqa: BLE001 — the page may still be usable
                        core.log.warning("login page: %s", e)
                    self.ready.set()
                    last_check = 0.0
                    while not self.closed:
                        if time.time() - self.last_seen > SESSION_IDLE:
                            break
                        try:
                            cmd, kw, box = self.q.get(timeout=0.5)
                        except queue.Empty:
                            # Auto-save loop: every ~2 seconds check if the
                            # platform's sign-in cookies have arrived, and
                            # if so save the storage state and mark the
                            # session done. The frontend polls `status`
                            # and closes the window on its own.
                            if not self.auto_saved and time.time() - last_check > 2:
                                last_check = time.time()
                                try:
                                    page = self._pick_page(ctx, page)
                                    if signed_in(self.platform, ctx.cookies()):
                                        path = session_file(self.account_id)
                                        ctx.storage_state(path=str(path))
                                        path.chmod(0o600)
                                        self.auto_saved = True
                                        core.log.info("remote login auto-saved for acc %s",
                                                      self.account_id)
                                except Exception as e:  # noqa: BLE001 — the loop must not die
                                    core.log.debug("auto-save check failed: %s", e)
                            continue
                        try:
                            page = self._pick_page(ctx, page)
                            box.put((True, self._do(ctx, page, cmd, kw)))
                        except Exception as e:  # noqa: BLE001
                            box.put((False, str(e)[:300]))
                        if self.closed:          # finish or cancel went through
                            break
                finally:
                    browser.close()              # also frees the account's profile
        except Exception as e:  # noqa: BLE001
            self.error = str(e)[:300]
            core.log.warning("remote browser: %s", e)
        finally:
            self.closed = True
            self.ready.set()
            _sessions.pop(self.id, None)

    @staticmethod
    def _pick_page(ctx, page):
        """Sign-in popups (Google, Apple) open new tabs: show the newest one."""
        pages = [p for p in ctx.pages if not p.is_closed()]
        return pages[-1] if pages else page

    def _do(self, ctx, page, cmd: str, kw: dict):
        if cmd == "frame":
            self.frame = page.screenshot(type="jpeg", quality=int(kw.get("quality", 60)))
            self.url = page.url
            return self.frame
        if cmd == "tap":
            page.mouse.click(float(kw["x"]) * LOGIN_VIEWPORT["width"], float(kw["y"]) * LOGIN_VIEWPORT["height"])
            return True
        if cmd == "drag":
            w, h = LOGIN_VIEWPORT["width"], LOGIN_VIEWPORT["height"]
            x1, y1, x2, y2 = (float(kw[k]) for k in ("x1", "y1", "x2", "y2"))
            page.mouse.move(x1 * w, y1 * h)
            page.mouse.down()
            steps = 25
            for i in range(1, steps + 1):
                page.mouse.move((x1 + (x2 - x1) * i / steps) * w, (y1 + (y2 - y1) * i / steps) * h)
                page.wait_for_timeout(12)
            page.mouse.up()
            return True
        if cmd == "scroll":
            page.mouse.wheel(0, float(kw.get("dy", 300)))
            return True
        if cmd == "type":
            page.keyboard.type(str(kw.get("text", ""))[:500], delay=35)
            return True
        if cmd == "key":
            key = str(kw.get("key", ""))
            if key not in ("Enter", "Backspace", "Tab", "Escape", "ArrowDown", "ArrowUp",
                           "ArrowLeft", "ArrowRight", "Delete"):
                raise BrowserError("unsupported key")
            page.keyboard.press(key)
            return True
        if cmd == "goto":
            url = str(kw.get("url", ""))
            if platform_domain(self.platform) not in url and "google.com" not in url:
                raise BrowserError("only the site of this account")
            page.goto(url, wait_until="domcontentloaded")
            return True
        if cmd == "back":
            page.go_back()
            return True
        if cmd == "status":
            return {"url": page.url,
                    "signed_in": signed_in(self.platform, ctx.cookies()),
                    "auto_saved": self.auto_saved}
        if cmd == "finish":
            if not self.auto_saved:
                cookies = ctx.cookies()
                if not signed_in(self.platform, cookies):
                    raise BrowserError("not signed in yet")
                path = session_file(self.account_id)
                ctx.storage_state(path=str(path))
                path.chmod(0o600)
            self.closed = True
            return True
        if cmd == "cancel":
            self.closed = True
            return True
        raise BrowserError("unknown command")


_sessions: dict[str, RemoteSession] = {}
_lock = threading.Lock()


def start_login(account) -> RemoteSession:
    with _lock:
        for s in list(_sessions.values()):     # one browser at a time: memory
            s.closed = True
        s = RemoteSession(account.id, account.platform, account.proxy)
        _sessions[s.id] = s
    s.thread.start()
    s.ready.wait(60)
    if s.closed and s.error:
        raise BrowserError(s.error)
    return s


def get_login(sid: str) -> RemoteSession:
    s = _sessions.get(sid)
    if s is None or s.closed:
        raise BrowserError("the sign-in window is closed — start again")
    return s
